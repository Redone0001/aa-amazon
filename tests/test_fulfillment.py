from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client
from django.utils import timezone

from aamazon import contracts, fulfillment, orders
from aamazon.embeds import Notice, message_payload
from aamazon.models import MAX_ISK, CombinedContract, Listing, Order, Status, order_reference

from .helpers import add_character, contract_for, path, pilot, token_for
from .test_market import transition
from .test_stock import buy

pytestmark = pytest.mark.django_db


def offer(team, title="DPS Svipul", location="Jita", price=Decimal("95000000.02"), category="ship"):
    return Listing.objects.create(
        team=team, title=title, category=category, location=location, price=price, delivery_hours=2
    )


def sale(seller, buyer, item, recipient=None, qty=1):
    row = orders.place_order(
        buyer,
        dict(
            recipient=recipient or buyer.profile.main_character,
            quantity=qty,
            ticket=order_reference(),
            note="Private handover",
        ),
        item,
    )
    return orders.claim_order(seller, item.team_id, row.pk, row.revision)


@pytest.fixture
def pair(shared, seller, buyer, team):
    return [sale(seller, buyer, shared, qty=2), sale(seller, buyer, offer(team), qty=3)]


@pytest.fixture
def prepared(seller, team, pair):
    group = fulfillment.prepare(seller, team, {row.pk: row.revision for row in pair})
    for row in pair:
        row.refresh_from_db()
    return group


@pytest.fixture
def source(seller):
    return contracts.register_source(seller, token_for(seller), False)


def combined_for(source, row, **changes):
    return contract_for(
        source,
        row,
        **({"price": float(row.combined.total), "title": row.combined.reference} | changes),
    )


def test_per_character_totals_use_recipient_id_with_filters(client, seller, buyer, team):
    alt = add_character(buyer, "Other toon", 99200555)
    ship = offer(team)
    first = sale(seller, buyer, ship, alt, 2)
    second = sale(seller, buyer, ship, alt)
    third = sale(seller, buyer, ship)
    client.force_login(buyer)
    page = client.get(path("orders"), {"recipient": alt.character_id})
    assert set(page.context["items"]) == {first, second}
    assert third.reference.encode() not in page.content
    assert b"Showing orders for Other toon." in page.content
    assert page.context["payment"]["total"] == Decimal("380000000.08")
    assert b'data-copy="285000000.06"' in page.content
    assert b'data-copy="95000000.02"' in page.content
    transition(client, first, "confirm")
    page = client.get(path("orders"), {"q": "nothing here"})
    assert [row["orders"] for row in page.context["characters"]] == [1, 1]
    assert page.context["payment"]["total"] == Decimal("190000000.04")


def test_claim_by_listing_across_pages_uses_only_reviewed_orders(
    client, seller, buyer, team, shared
):
    item = offer(team)
    rows = [buy(buyer, item) for _ in range(21)]
    buy(buyer, shared)
    buy(buyer, offer(team, location="Amarr"))
    client.force_login(seller)
    page = client.get(path("team", team.pk), {"q": "svipul", "per_page": 20})
    assert len(page.context["items"]) == 20
    claims = page.context["claims"]
    assert claims["count"] == 22 and len(page.context["breakdown"]) == 2
    assert claims["units"] == 22 and claims["total"] == Decimal("2090000000.44")
    scoped = next(offer for offer in page.context["breakdown"] if offer["pk"] == item.pk)
    assert scoped["units"] == 21 and scoped["total"] == Decimal("1995000000.42")
    buy(buyer, item)
    response = client.post(
        path("bulk_claim", team.pk),
        {
            "action": "all",
            "snapshot": claims["snapshot"],
            "scope": item.pk,
        },
    )
    assert response.url == path("deliveries", team.pk)
    assert set(Order.objects.filter(seller=seller)) == set(rows)
    assert Order.objects.filter(seller=None).count() == 3
    assert Order.objects.filter(seller=seller, revision=2, claimed_at__isnull=False).count() == 21


def test_select_claim_all_and_stale_claim_are_atomic(client, seller, buyer, team, shared, seeder):
    one, two, three = [buy(buyer, shared) for _ in range(3)]
    client.force_login(seller)

    def queue():
        return client.get(path("team", team.pk)).context["claims"]["snapshot"]

    url = path("bulk_claim", team.pk)
    selection = {"action": "all", "scope": "all", "snapshot": queue()}
    assert client.get(url).status_code == 405
    assert (
        client.post(url, selection | {"action": "selected", "chosen": [one.pk, 999999]}).status_code
        == 403
    )
    client.post(url, selection | {"action": "selected", "chosen": [two.pk]})
    assert list(Order.objects.filter(seller=seller)) == [two]
    orders.claim_order(seeder, team.pk, three.pk, three.revision)
    assert client.post(url, selection).url == path("team", team.pk)
    assert list(Order.objects.filter(seller=None)) == [one]
    assert one.events.count() == 1
    assert client.post(url, selection | {"snapshot": queue()}).url == path("deliveries", team.pk)
    assert set(Order.objects.filter(seller=seller)) == {one, two}


def test_team_authorization_and_signed_snapshots(client, buyer, team, seller, seeder, shared):
    order = buy(buyer, shared)
    client.force_login(seller)
    data = {
        "action": "all",
        "scope": "all",
        "snapshot": client.get(path("team", team.pk)).context["claims"]["snapshot"],
    }
    url = path("bulk_claim", team.pk)
    protected = Client(enforce_csrf_checks=True)
    protected.force_login(seller)
    assert protected.post(url, data).status_code == 403
    client.force_login(seeder)
    assert client.post(url, data).url == path("team", team.pk)
    client.force_login(seller)
    assert client.post(url, data | {"snapshot": "tampered"}).url == path("team", team.pk)
    team.group.user_set.remove(seller)
    assert client.post(url, data).status_code == 404
    assert client.get(path("deliveries", team.pk)).status_code == 404
    client.force_login(buyer)
    assert client.get(path("deliveries", team.pk)).status_code == 403
    order.refresh_from_db()
    assert not order.seller_id
    team.group.user_set.add(buyer)
    Order.objects.filter(pk=order.pk).update(buyer=seeder)
    with pytest.raises(PermissionDenied):
        orders.claim_orders(seeder, team.pk, {order.pk: 1})


def test_seeder_can_prepare_exact_price_then_split(client, seller, buyer, pair, team, seeder):
    client.force_login(seller)
    url = path("deliveries", team.pk)
    prepare_url = path("prepare_contract", team.pk)
    response = client.get(url)
    assert len(response.context["cards"]) == 1
    card = response.context["cards"][0]
    assert set(card["orders"]) == set(pair) and card["units"] == 5
    assert b"Private handover" in response.content
    form = {"action": "prepare", "snapshot": card["snapshot"], "chosen": [o.pk for o in pair]}
    assert client.get(prepare_url).status_code == 405
    assert client.post(prepare_url, form).status_code == 302
    assert client.post(prepare_url, form).url == url
    group = CombinedContract.objects.get()
    assert group.total == Decimal("535000000.06") and group.reference.startswith("AG-")
    assert set(group.orders.all()) == set(pair)
    order = group.orders.first()
    for where in [url, path("order", order.pk)]:
        page = client.get(where)
        assert (
            group.reference.encode() in page.content and b'data-copy="535000000.06"' in page.content
        )
        assert b'data-copy="Buyer Pilot"' in page.content
        assert all(o.reference.encode() in page.content for o in pair)
        assert b"Send separately" not in page.content
    for action in ("decline", "request_confirmation", "return_to_team"):
        assert transition(client, order, action).status_code == 403
    client.force_login(seeder)
    assert not client.get(url).context["cards"]
    assert client.get(path("order", order.pk)).status_code == 404
    assert transition(client, order, "split").status_code == 404
    client.force_login(buyer)
    assert transition(client, order, "split").status_code == 403
    assert transition(client, order, "confirm").status_code == 403
    client.force_login(seller)
    assert transition(client, order, "split").url == url
    assert not CombinedContract.objects.exists()
    assert Order.objects.filter(combined=None, status=Status.OPEN).count() == 2
    assert order.reference.encode() in client.get(path("order", order.pk)).content


@pytest.mark.parametrize("receipt", ["esi", "manual"])
def test_prepare_four_of_five_leaves_fifth_claimed_for_later(
    client, seller, buyer, team, shared, source, receipt
):
    ship = offer(team)
    delayed = sale(seller, buyer, shared, qty=2)
    ready = [sale(seller, buyer, ship, qty=n) for n in (1, 2, 1, 3)]
    before = Order.objects.filter(pk=delayed.pk).values().get()
    events = delayed.events.count()
    client.force_login(seller)
    url = path("deliveries", team.pk)
    (card,) = client.get(url).context["cards"]
    assert len(card["orders"]) == 5
    response = client.post(
        path("prepare_contract", team.pk),
        {"action": "prepare", "snapshot": card["snapshot"], "chosen": [o.pk for o in ready]},
    )
    group = CombinedContract.objects.get()
    assert response.url == url + "#" + group.reference
    assert group.size == 4 and group.total == Decimal("665000000.14")
    assert set(group.orders.all()) == set(ready)
    cards = {c["title"]: c for c in client.get(url).context["cards"]}
    assert cards[delayed.reference]["orders"] == [delayed]
    assert cards[group.reference]["units"] == 7
    assert delayed.reference not in cards[group.reference]["references"]
    first = ready[0]
    first.refresh_from_db()
    if receipt == "esi":
        contract = combined_for(source, first, status="finished", acceptor_id=first.recipient_id)
        assert contracts.apply_contract(source, first.pk, contract)
    else:
        orders.change_order(buyer, first.pk, first.revision, "confirm_group")
    assert Order.objects.filter(combined=group, status=Status.COMPLETED).count() == 4
    assert Order.objects.filter(pk=delayed.pk).values().get() == before
    assert delayed.events.count() == events
    shared.refresh_from_db()
    assert shared.stock == 3
    assert client.get(url).context["cards"][0]["title"] == delayed.reference
    client.force_login(buyer)
    assert client.get(path("orders")).context["payment"]["total"] == delayed.total
    assert contracts.apply_contract(
        source, delayed.pk, contract_for(source, delayed, contract_id=990001)
    )


def test_prepare_requires_explicit_selection_from_one_signed_card(
    client, seller, buyer, team, pair, seeder
):
    client.force_login(seller)
    url = path("deliveries", team.pk)
    prepare = path("prepare_contract", team.pk)
    data = {"action": "prepare", "snapshot": client.get(url).context["cards"][0]["snapshot"]}
    one, two = pair
    new = sale(seller, buyer, offer(team))
    for chosen in ([], [one.pk], [one.pk, one.pk]):
        response = client.post(prepare, data | {"chosen": chosen}, follow=True)
        assert b"Choose at least two orders" in response.content
    assert client.post(prepare, data | {"chosen": [one.pk, new.pk]}).status_code == 403
    assert client.post(prepare, data | {"action": "all"}).status_code == 403
    client.force_login(seeder)
    assert client.post(prepare, data | {"chosen": [one.pk, two.pk]}).url == url
    assert not CombinedContract.objects.exists()


def test_only_selected_orders_must_still_be_current(client, seller, buyer, team, pair):
    third = sale(seller, buyer, offer(team))
    client.force_login(seller)
    url = path("deliveries", team.pk)
    prepare = path("prepare_contract", team.pk)
    data = {"action": "prepare", "snapshot": client.get(url).context["cards"][0]["snapshot"]}
    orders.change_order(seller, third.pk, third.revision, "return_to_team")
    assert client.post(prepare, data | {"chosen": [pair[0].pk, third.pk]}).url == url
    assert not CombinedContract.objects.exists()
    client.post(prepare, data | {"chosen": [o.pk for o in pair]})
    assert set(CombinedContract.objects.get().orders.all()) == set(pair)


def test_compatible_groups_are_automatic_and_prepared_group_is_fixed(
    pair, seller, buyer, team, seeder, prepared
):
    other = pilot("Other", 99222010, "basic_access")
    alt = add_character(buyer, "Alt", 99222011)
    item = offer(team)
    extra = sale(seller, buyer, item)
    separate = [
        sale(seller, buyer, item, alt),
        sale(seller, other, item),
        sale(seller, buyer, offer(team, location="Amarr")),
    ]
    excluded = [
        sale(seeder, buyer, item),
        sale(seller, buyer, offer(team, category="service")),
        sale(seller, buyer, item),
    ]
    orders.change_order(seller, excluded[-1].pk, excluded[-1].revision, "request_confirmation")
    cards = fulfillment.deliveries(seller, team)
    assert len(cards) == 5
    assert set(next(c["orders"] for c in cards if c["title"] == prepared.reference)) == set(pair)
    assert {row for c in cards for row in c["orders"]} == {*pair, extra, *separate}
    for other_order in [*separate, *excluded, *pair]:
        with pytest.raises(ValidationError):
            fulfillment.prepare(
                seller, team, {extra.pk: extra.revision, other_order.pk: other_order.revision}
            )


def test_dont_combine_above_order_limit(seller, buyer, team):
    item = offer(team, price=MAX_ISK)
    rows = [sale(seller, buyer, item) for _ in range(2)]
    assert len(fulfillment.deliveries(seller, team)) == 2
    with pytest.raises(ValidationError):
        fulfillment.prepare(seller, team, {row.pk: row.revision for row in rows})


def test_esi_combined_lifecycle_and_deduplication(
    client, seller, buyer, source, pair, prepared, team
):
    row = pair[0]
    contract = combined_for(source, row)
    contract.title = " " + contract.title.lower() + " "
    with patch.object(contracts, "fetch_contracts", return_value=[contract, contract]):
        assert contracts.sync_source(source.pk) == 1
        assert contracts.sync_source(source.pk) == 0
        assert not fulfillment.deliveries(seller, team)
        for o in pair:
            o.refresh_from_db()
            assert o.status == Status.SENT and o.eve_contract_id == contract.contract_id
            assert not o.can_withdraw
            assert o.events.filter(message__contains="issued").count() == 1
            payload = message_payload(o.events.first(), Notice.CONTRACT, buyer=True)
            assert prepared.reference in str(payload)
            assert "535,000,000.06 ISK" in str(payload)
        client.force_login(seller)
        assert transition(client, row, "split").status_code == 403
        client.force_login(buyer)
        page = client.get(path("orders"))
        assert page.context["payment"]["contracts"] == prepared.total
        assert page.context["characters"][0]["total"] == prepared.total
        assert prepared.reference.encode() in page.content
        assert str(contract.contract_id).encode() in client.get(path("order", row.pk)).content
        contract.status = "finished"
        contract.acceptor_id = row.recipient_id
        assert contracts.sync_source(source.pk) == 1
        assert contracts.sync_source(source.pk) == 0
    assert Order.objects.filter(status=Status.COMPLETED, combined=prepared).count() == 2
    assert client.get(path("orders")).context["payment"]["total"] == 0
    assert set(
        client.get(path("orders"), {"status": "history", "q": prepared.reference}).context["items"]
    ) == set(pair)


@pytest.mark.parametrize(
    "changes",
    [
        dict(title="AA-WRONG"),
        dict(assignee_id=7),
        dict(issuer_id=0),
        dict(price=535000000.05),
        dict(reward=1),
        dict(availability="public"),
        dict(type="courier"),
        dict(for_corporation=True),
        dict(date_issued=timezone.now() - timedelta(days=1)),
        dict(status="finished", acceptor_id=1),
    ],
)
def test_unrelated_contract_does_not_change_any_member(source, pair, prepared, changes):
    first = pair[0]
    assert not contracts.apply_contract(source, first.pk, combined_for(source, first, **changes))
    assert not contracts.apply_contract(source, first.pk, contract_for(source, first))
    assert Order.objects.filter(status=Status.OPEN, combined=prepared).count() == 2


def test_corporate_combined_finished_before_first_sync(seller, pair, prepared, seeder):
    source = contracts.register_source(seller, token_for(seller, corporate=True), True)
    other = contracts.register_source(seeder, token_for(seeder, corporate=True), True)
    first = pair[0]
    contract = combined_for(source, first, status="finished", acceptor_id=first.recipient_id)
    assert not contracts.apply_contract(other, first.pk, contract)
    assert contracts.apply_contract(source, first.pk, contract)
    assert Order.objects.filter(status=Status.COMPLETED, combined=prepared).count() == 2


@pytest.mark.parametrize("state", ["cancelled", "rejected", "expired"])
def test_failed_combined_contract_reopens_every_member(source, pair, prepared, state, shared):
    first = pair[0]
    contract = combined_for(source, first)
    assert contracts.apply_contract(source, first.pk, contract)
    if state == "expired":
        contract.date_expired = timezone.now() - timedelta(minutes=1)
    else:
        contract.status = state
    assert contracts.apply_contract(source, first.pk, contract)
    assert not CombinedContract.objects.exists()
    for row in pair:
        before = (row.withdraw_at, row.due_at)
        row.refresh_from_db()
        assert (row.withdraw_at, row.due_at) == before
        assert row.status == Status.OPEN and not row.eve_contract_id and not row.combined_id
        assert not row.contract_expiry and row.can_return_to_team
    shared.refresh_from_db()
    assert shared.stock == 3
    assert not contracts.apply_contract(source, first.pk, contract)
    assert contracts.apply_contract(
        source, first.pk, contract_for(source, first, contract_id=990001)
    )
    assert Order.objects.get(pk=pair[1].pk).status == Status.OPEN


def test_confirm_all_is_explicit_and_wins_over_sync(source, pair, prepared, buyer):
    first = pair[0]
    contract = combined_for(source, first)
    orders.change_order(buyer, first.pk, first.revision, "confirm_group")
    assert not contracts.apply_contract(source, first.pk, contract)
    assert Order.objects.filter(combined=prepared, status=Status.COMPLETED).count() == 2


@pytest.mark.parametrize("sent", [True, False])
def test_group_cannot_lock_overdue_order_or_restore_sibling_stock(
    source, pair, prepared, buyer, shared, sent
):
    first = pair[0]
    with pytest.raises(ValidationError):
        orders.change_order(buyer, first.pk, first.revision, "withdraw")
    contract = combined_for(source, first)
    if sent:
        assert contracts.apply_contract(source, first.pk, contract)
        first.refresh_from_db()
        with pytest.raises(ValidationError):
            orders.change_order(buyer, first.pk, first.revision, "withdraw")
        Order.objects.update(contract_expiry=timezone.now() - timedelta(hours=1))
    Order.objects.update(withdraw_at=timezone.now() - timedelta(hours=1))
    orders.change_order(buyer, first.pk, first.revision, "withdraw")
    assert not CombinedContract.objects.exists()
    assert Order.objects.get(pk=first.pk).status == Status.WITHDRAWN
    assert Order.objects.get(pk=pair[1].pk).status == Status.OPEN
    assert not contracts.apply_contract(source, first.pk, contract)
    assert not contracts.apply_contract(source, pair[1].pk, contract)
    shared.refresh_from_db()
    assert shared.stock == 5
