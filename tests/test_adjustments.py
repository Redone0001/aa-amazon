"""Existing orders change only through an authorized, current team review."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from allianceauth.notifications.models import Notification
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client

from aamazon import adjustments, fulfillment, orders, teams
from aamazon.models import MAX_ISK, Listing, Order, OrderEvent, SeedingTeam, Status

from .helpers import add_character, path, pilot
from .test_fulfillment import offer, sale
from .test_stock import buy


def grant(user):
    user.user_permissions.add(
        Permission.objects.get(content_type__app_label="aamazon", codename="adjust_team_orders")
    )
    return type(user).objects.get(pk=user.pk)


@pytest.fixture
def manager(seller):
    return grant(seller)


def revise(item, price=None, fit=None):
    item.refresh_from_db()
    if price is not None:
        item.price = Decimal(price)
    if fit is not None:
        item.description = fit
    item.revision += 1
    item.save()


def tokens(user, team):
    return [c.token for c in adjustments.preview(user, team)["changes"]]


def test_requires_both_permission_and_eligible_membership(client, team, seeder, seller, buyer):
    url = path("adjust_orders", team.pk)
    client.force_login(seeder)
    assert b"Update orders" not in client.get(path("team", team.pk)).content
    assert client.get(url).status_code == client.post(url).status_code == 404
    team.group.user_set.add(buyer)
    assert not teams.managed_teams(grant(buyer)).exists()
    outsider = pilot("Other", 995501, "basic_access", "sell", "adjust_team_orders")
    assert not teams.managed_teams(outsider).exists()
    client.force_login(outsider)
    assert client.get(url).status_code == 404
    another = Group.objects.create(name="Second group")
    another.user_set.add(seller)
    second = SeedingTeam.objects.create(group=another, name="Second")
    role = Group.objects.create(name="Team managers")
    role.permissions.add(
        Permission.objects.get(content_type__app_label="aamazon", codename="adjust_team_orders")
    )
    role.user_set.add(seller)
    client.force_login(seller)
    assert b"Update orders" in client.get(path("team", team.pk)).content
    assert (
        client.get(url).status_code
        == client.get(path("adjust_orders", second.pk)).status_code
        == 200
    )
    team.group.user_set.remove(seller)
    assert client.post(url).status_code == 404
    assert client.get(path("adjust_orders", second.pk)).status_code == 200
    role.user_set.remove(seller)
    assert client.get(path("adjust_orders", second.pk)).status_code == 404


def test_applies_claimed_and_unclaimed_preserving_other_terms(
    manager, client, team, seeder, shared, buyer, django_capture_on_commit_callbacks
):
    alt = add_character(buyer, "Private delivery pilot", 995502)
    claimed = sale(seeder, buyer, shared, alt, qty=2)
    waiting = buy(buyer, shared)
    original = claimed.description
    other = offer(team, title=shared.title, location="X-7")
    unrelated = buy(buyer, other)
    revise(other, price="89000000")
    revise(shared, price="125000001.25", fit="[Scimitar, Shield]\nNew module <script>\nEMP S x1000")
    shared.delivery_hours = 120
    shared.active = False
    shared.save()
    assert shared.stock == 2
    url = path("adjust_orders", team.pk)
    client.force_login(manager)
    page = client.get(url)
    assert b"Private delivery pilot" not in page.content and b"Private handover" not in page.content
    assert b"New module &lt;script&gt;" in page.content and b"375,000,003.75 ISK" in page.content
    change = next(c for c in page.context["changes"] if c.listing == shared)
    assert change.assigned == 1 and change.units == 3 and change.price_changed
    assert change.fits == {original: [claimed.reference, waiting.reference]}
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(url, {"listing": [change.token]}, follow=True)
    assert b"Updated 2 open orders" in response.content
    assert len(response.context["changes"]) == 1
    for row in [claimed, waiting]:
        saved = Order.objects.get(pk=row.pk)
        assert saved.unit_price == shared.price and saved.description == shared.description
        assert saved.revision == row.revision + 1
        for field in (
            "committed_at",
            "due_at",
            "withdraw_at",
            "delivery_hours",
            "claimed_at",
            "status",
            "seller_id",
            "recipient_id",
            "recipient_name",
            "quantity",
            "from_stock",
            "note",
            "title",
            "location",
        ):
            assert getattr(saved, field) == getattr(row, field)
        event = saved.events.first()
        assert (
            event.actor == "Sale Pilot"
            and event.previous_fit == original
            and event.previous_unit_price == row.unit_price
        )
        assert "125,000,000 ISK to 125,000,001.25 ISK" in event.message
    assert Notification.objects.filter(user=buyer).count() == 2
    assert Notification.objects.get(user=seeder).user == seeder
    assert not Notification.objects.filter(user=manager).exists()
    assert Listing.objects.get(pk=shared.pk).stock == 2
    assert Order.objects.get(pk=unrelated.pk).revision == unrelated.revision
    with pytest.raises(ValidationError):
        orders.claim_order(seeder, team.pk, waiting.pk, waiting.revision)
    client.force_login(buyer)
    detail = client.get(path("order", claimed.pk))
    assert b"Previous fit" in detail.content and original.encode() in detail.content
    assert b"250,000,002.50 ISK" in detail.content


def test_protected_orders_and_scope(manager, team, seeder, buyer):
    ship = offer(team)
    first, second, trade, sent, closed = [sale(seeder, buyer, ship) for _ in range(5)]
    fulfillment.prepare(seeder, team, {o.pk: o.revision for o in (first, second)})
    orders.change_order(seeder, trade.pk, trade.revision, "request_confirmation")
    orders.change_order(buyer, closed.pk, closed.revision, "confirm")
    Order.objects.filter(pk=sent.pk).update(status=Status.SENT, contract_id=54102)
    revise(ship, price="125000000")
    missing = offer(team, "Gone")
    buy(buyer, missing)
    orders.remove_listing(missing)
    expensive = offer(team, "Expensive")
    buy(buyer, expensive, 2)
    revise(expensive, price=MAX_ISK)
    other = offer(team, "Module", category="module")
    buy(buyer, other)
    revise(other, price=111)
    personal = Listing.objects.create(
        seller=seeder,
        title="DPS Svipul",
        location="Jita",
        price=123,
        category="ship",
        delivery_hours=12,
    )
    buy(buyer, personal)
    revise(personal, price=191)
    group = Group.objects.create(name="Separate")
    group.user_set.add(seeder)
    outside = offer(SeedingTeam.objects.create(group=group, name="Other"))
    buy(buyer, outside)
    revise(outside, price=456)
    preview = adjustments.preview(manager, team)
    assert preview["changes"] == []
    assert preview["skipped"] == {
        "Prepared contract": 2,
        "Direct trade pending": 1,
        "Contract sent": 1,
        "Unavailable listing": 1,
        "Above the ISK limit": 1,
    }


def test_multiple_revisions_fit_only_and_bulk(manager, team, buyer):
    ship = offer(team)
    a = buy(buyer, ship)
    revise(ship, fit="EFT\nOld")
    b = buy(buyer, ship)
    revise(ship, fit="EFT\nNew")
    fresh = buy(buyer, ship)
    price_only = offer(team, "Kitsune")
    c = buy(buyer, price_only, 3)
    revise(price_only, price=100)
    newline = offer(team, "Unchanged")
    revise(newline, fit="A\nB")
    buy(buyer, newline)
    revise(newline, fit="A\r\nB\r\n")
    changes = adjustments.preview(manager, team)["changes"]
    assert len(changes) == 2 and len(changes[0].fits) == 2 and not changes[0].price_changed
    assert adjustments.apply(manager, team, [change.token for change in changes]) == 3
    assert not tokens(manager, team)
    for row, previous in [(a, ""), (b, "EFT\nOld"), (c, None)]:
        row.refresh_from_db()
        assert row.events.first().previous_fit == previous
    assert c.total == 300 and fresh.events.count() == 1


@pytest.mark.parametrize(
    "conflict", ["claim", "listing", "price", "fit", "prepare", "trade", "removed", "revoked"]
)
def test_stale_review_fails_as_one_unit(conflict, manager, team, buyer, seeder):
    one, two = offer(team, "A"), offer(team, "B")
    a = buy(buyer, one)
    b = sale(seeder, buyer, two) if conflict in ("prepare", "trade") else buy(buyer, two)
    revise(one, price=72)
    revise(two, price=88)
    checked = tokens(manager, team)
    if conflict == "claim":
        orders.claim_order(seeder, team.pk, b.pk, b.revision)
    elif conflict == "listing":
        revise(two, price=89)
    elif conflict == "price":
        Listing.objects.filter(pk=two.pk).update(price=99)
    elif conflict == "fit":
        Order.objects.filter(pk=b.pk).update(description="edited")
    elif conflict == "prepare":
        c = sale(seeder, buyer, two)
        fulfillment.prepare(seeder, team, {b.pk: b.revision, c.pk: c.revision})
    elif conflict == "trade":
        orders.change_order(seeder, b.pk, b.revision, "request_confirmation")
    elif conflict == "removed":
        team.group.user_set.remove(manager)
    elif conflict == "revoked":
        manager.user_permissions.remove(
            Permission.objects.get(content_type__app_label="aamazon", codename="adjust_team_orders")
        )
    with pytest.raises(PermissionDenied if conflict in ("removed", "revoked") else ValidationError):
        adjustments.apply(manager, team, checked)
    assert Order.objects.get(pk=a.pk).unit_price == a.unit_price
    assert not OrderEvent.objects.filter(previous_unit_price__isnull=False).exists()


def test_selection_integrity_and_replay(manager, team, buyer, seeder):
    item = offer(team)
    row = buy(buyer, item)
    revise(item, price=98)
    token = tokens(manager, team)[0]
    for values in ([], ["1"], [token + "X"], [token, token]):
        with pytest.raises(ValidationError):
            adjustments.apply(manager, team, values)
    with pytest.raises(ValidationError):
        adjustments.apply(grant(seeder), team, [token])
    with (
        patch("django.core.signing.time.time", return_value=9_000_000_000),
        pytest.raises(ValidationError),
    ):
        adjustments.apply(manager, team, [token])
    csrf = Client(enforce_csrf_checks=True)
    csrf.force_login(manager)
    assert csrf.post(path("adjust_orders", team.pk), {"listing": [token]}).status_code == 403
    assert adjustments.apply(manager, team, [token]) == 1
    with pytest.raises(ValidationError):
        adjustments.apply(manager, team, [token])
    assert row.events.count() == 2


def test_prior_contract_for_same_price_cannot_deliver_a_revised_fit(
    manager, team, seeder, shared, buyer
):
    from aamazon import contracts

    from .helpers import contract_for, token_for

    source = contracts.register_source(seeder, token_for(seeder), False)
    sold = sale(seeder, buyer, shared)
    original = contract_for(source, sold)
    revise(shared, fit="Revised fit without price change")
    adjustments.apply(manager, team, tokens(manager, team))
    assert not contracts.apply_contract(source, sold.pk, original)
    current = contract_for(source, sold, contract_id=990407)
    assert contracts.apply_contract(source, sold.pk, current)
    sold.refresh_from_db()
    assert sold.status == Status.SENT and sold.contract_id == 990407
