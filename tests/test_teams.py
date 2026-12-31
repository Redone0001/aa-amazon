from datetime import timedelta
from unittest.mock import patch

import pytest
from allianceauth.notifications.models import Notification
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from aamazon import contracts, orders
from aamazon.models import Listing, Order, SeedingTeam, Status, StockWatch

from .helpers import add_character, contract_for, path, pilot, token_for
from .test_market import LISTING, checkout, transition
from .test_stock import buy

pytestmark = pytest.mark.django_db


def test_admin_team_and_listing_ownership(admin_client, listing):
    group = Group.objects.create(name="Logistics")
    url = reverse("admin:aamazon_seedingteam_add")
    assert admin_client.post(url, {"name": "Logistics", "group": group.pk}).status_code == 302
    assert SeedingTeam.objects.get().group == group
    assert not group.permissions.exists()
    for fields in ({"seller": None}, {"team": SeedingTeam.objects.get()}):
        with pytest.raises(IntegrityError), transaction.atomic():
            Listing.objects.update(**fields)


def test_one_offer_and_shared_control(client, team, seller, seeder, buyer, listing):
    client.force_login(seller)
    assert client.post(path("new"), LISTING | {"team": team.pk, "stock": 5}).url == path(
        "team_listings", team.pk
    )
    item = Listing.objects.get(team=team)
    assert item.seller_id is None and item.seller_name == team.name
    client.force_login(seeder)
    duplicate = client.post(path("new"), LISTING | {"team": team.pk, "stock": 33})
    assert (
        b"same offer" in duplicate.content and path("edit", item.pk).encode() in duplicate.content
    )
    assert Listing.objects.get(team=team).stock == 5
    assert not client.get(path("listings")).context["items"]
    assert list(client.get(path("team_listings", team.pk)).context["items"]) == [item]
    assert client.get(path("edit", listing.pk)).status_code == 404
    assert client.get(path("checkout", item.pk)).status_code == 200
    assert path("edit", item.pk).encode() in client.get(path("market")).content
    form = LISTING | {"revision": 1, "previous_stock": 5, "stock": 7, "amount": 2}
    assert client.post(path("edit", item.pk), form).url == path("team_listings", team.pk)
    client.force_login(seller)
    page = client.post(path("edit", item.pk), form, follow=True)
    assert b"out of date" in page.content
    item.refresh_from_db()
    assert item.stock == 7 and item.price == 2000000000 and item.team == team
    client.force_login(buyer)
    page = client.get(path("market"), {"q": team.name})
    assert list(page.context["items"]) == [item]
    assert team.name.encode() in page.content and team.group.name.encode() not in page.content
    assert path("checkout", item.pk).encode() in page.content
    client.force_login(seeder)
    assert client.post(path("toggle", item.pk), {"revision": 2}).url == path(
        "team_listings", team.pk
    )
    assert not client.get(path("market"), {"q": team.name}).context["items"]
    assert client.post(
        path("delete", item.pk), {"revision": 3, "open_orders": 0, "confirm": "delete"}
    ).url == path("team_listings", team.pk)
    assert Listing.objects.get() == listing


def test_buyer_view_and_return_to_seeding(client, seller, buyer, team, shared):
    switch = path("switch_view")
    client.force_login(buyer)
    assert b"Buyer view" not in client.get(path("market")).content
    assert client.post(switch, {"view": "buyer"}).status_code == 403
    client.force_login(seller)
    assert client.get(switch).status_code == 405
    assert client.post(switch, {"view": "bogus"}).status_code == 403
    protected = Client(enforce_csrf_checks=True)
    protected.force_login(seller)
    assert protected.post(switch, {"view": "buyer"}).status_code == 403
    for url in (path("market"), path("team", team.pk), path("team_listings", team.pk)):
        assert b"Buyer view" in client.get(url).content
    filters = "?q=Scimitar&category=ship&sort=price"
    response = client.post(switch + filters, {"view": "buyer"}, follow=True)
    assert response.redirect_chain == [(path("market") + filters, 302)]
    assert b"Seeder view" in response.content
    assert path("checkout", shared.pk).encode() in response.content
    for control in (b"Team seeding", b"My listings", b"Contract sync", b">Edit<", b"New listing"):
        assert control not in response.content
    for url in (path("market"), path("checkout", shared.pk), path("orders"), path("notifications")):
        page = client.get(url)
        assert b"Seeder view" in page.content and b"My role" not in page.content
    # A queue link from Discord works even while shopping.
    assert b"Shared listings" in client.get(path("team", team.pk)).content
    page = client.post(switch, {"view": "seeder"}, follow=True)
    assert path("edit", shared.pk).encode() in page.content and b"Team seeding" in page.content
    client.post(switch, {"view": "buyer"})
    team.group.user_set.remove(seller)
    assert b"Seeder view" not in client.get(path("market")).content
    assert client.post(switch, {"view": "buyer"}).status_code == 403


def test_buy_from_teammate_and_prevent_self_claim(
    client, seller, seeder, team, shared, django_capture_on_commit_callbacks
):
    client.force_login(seeder)
    client.post(path("switch_view"), {"view": "buyer"})
    data = checkout(client, shared, seeder, quantity=3)
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(path("checkout", shared.pk), data, follow=True)
        retry = client.post(path("checkout", shared.pk), data)
    order = Order.objects.get()
    assert retry.url == path("order", order.pk) and b"Seeder view" in response.content
    assert order.buyer == seeder and order.needs_seeder and order.total == 375000000
    assert Listing.objects.get().stock == 2
    assert Notification.objects.get().user == seller
    purchases = client.get(path("orders"))
    assert purchases.context["payment"]["total"] == order.total
    assert list(purchases.context["items"]) == [order]
    client.post(path("switch_view"), {"view": "seeder"})
    queue = client.get(path("team", team.pk))
    assert queue.context["claims"] is None and queue.context["team_waiting"] == 0
    claim = path("claim", team.pk, order.pk)
    assert client.post(claim, {"revision": 1}).status_code == 403
    with pytest.raises(PermissionDenied):
        orders.claim_orders(seeder, team.pk, {order.pk: 1})
    client.force_login(seller)
    assert client.post(claim, {"revision": 1}).url == path("order", order.pk)
    order.refresh_from_db()
    assert order.seller == seller


def test_personal_self_orders_stay_blocked(client, seller, team, listing):
    client.force_login(seller)
    client.post(path("switch_view"), {"view": "buyer"})
    assert not client.get(path("market")).context["items"]
    assert client.get(path("checkout", listing.pk)).status_code == 403
    assert client.post(path("watch_stock", listing.pk), {"action": "watch"}).status_code == 403
    with pytest.raises(PermissionDenied):
        buy(seller, listing)


def test_last_other_seeder_leaves_during_checkout(client, seller, seeder, team, shared, buyer):
    client.force_login(seeder)
    client.post(path("switch_view"), {"view": "buyer"})
    url = path("checkout", shared.pk)
    data = checkout(client, shared, seeder)
    team.group.user_set.add(buyer)  # Membership without seller permission is insufficient.
    team.group.user_set.remove(seller)
    market = client.get(path("market"))
    assert b"Needs another seeder" in market.content and url.encode() not in market.content
    assert b"Place order</button>" not in client.get(url).content
    assert b"Another eligible seeder" in client.post(url, data).content
    with pytest.raises(ValidationError, match="Another eligible seeder"):
        buy(seeder, shared)
    assert not Order.objects.exists() and Listing.objects.get().stock == 5
    client.force_login(buyer)
    assert url.encode() in client.get(path("market")).content
    assert buy(buyer, shared).needs_seeder


def test_teammate_can_watch_shared_stock(
    client, seller, seeder, team, shared, django_capture_on_commit_callbacks
):
    client.force_login(seeder)
    client.post(path("switch_view"), {"view": "buyer"})
    shared.stock = 0
    shared.save()
    assert b"Notify me" in client.get(path("market")).content
    watch = path("watch_stock", shared.pk)
    client.post(watch, {"action": "watch"})
    assert StockWatch.objects.get().user == seeder
    team.group.user_set.remove(seller)
    client.post(watch, {"action": "unwatch"})
    client.post(watch, {"action": "watch"})
    assert not StockWatch.objects.exists()
    team.group.user_set.add(seller)
    client.post(watch, {"action": "watch"})
    shared.stock = 1
    shared.save()
    with django_capture_on_commit_callbacks(execute=True):
        orders.stock_changed(shared)
    assert Notification.objects.get().user == seeder and not StockWatch.objects.exists()


def test_team_membership_and_permissions_required(client, team, seller, shared, buyer):
    stranger = pilot("Outsider", 818, "sell", "basic_access")
    order = buy(buyer, shared)
    for user in (stranger, seller):
        if user == seller:
            team.group.user_set.remove(user)
        client.force_login(user)
        for route in ["team", "team_summary", "team_new", "team_listings"]:
            assert client.get(path(route, team.pk)).status_code == 404
        assert client.get(path("edit", shared.pk)).status_code == 404
        assert client.post(path("toggle", shared.pk), {"revision": 1}).status_code == 404
        assert client.get(path("delete", shared.pk)).status_code == 404
        assert client.post(path("new"), LISTING | {"team": team.pk}).status_code == 200
        assert Listing.objects.count() == 1
        assert client.post(path("claim", team.pk, order.pk), {"revision": 1}).status_code == 403
    team.group.user_set.add(buyer)
    client.force_login(buyer)
    assert client.get(path("team", team.pk)).status_code == 403
    assert client.post(path("claim", team.pk, order.pk), {"revision": 1}).status_code == 403
    buyer.user_permissions.add(seller.user_permissions.get(codename="sell"))
    assert client.post(path("claim", team.pk, order.pk), {"revision": 1}).status_code == 403
    order.refresh_from_db()
    assert order.seller_id is None


def test_checkout_and_claim_privacy(
    client, seller, seeder, buyer, shared, team, django_capture_on_commit_callbacks
):
    client.force_login(buyer)
    alt = add_character(buyer, "Private Alt", 99002001)
    alt.corporation_name = "Hidden Freight"
    alt.save()
    main = buyer.profile.main_character
    main.corporation_name = "Vale Industries"
    main.save()
    assert b"your AA main and corporation" in client.get(path("checkout", shared.pk)).content
    data = checkout(client, shared, buyer, recipient=alt.character_id, note="private delivery")
    with django_capture_on_commit_callbacks(execute=True):
        url = client.post(path("checkout", shared.pk), data).url
        assert client.post(path("checkout", shared.pk), data).url == url
    order = Order.objects.get()
    assert order.team == team and order.seller is None and order.needs_seeder
    assert order.total == 250000000 and order.is_live and not order.can_withdraw
    assert b"Waiting for a seeder" in client.get(url).content
    assert transition(client, order, "confirm").status_code == 403
    notices = Notification.objects.all()
    assert {n.user for n in notices} == {seller, seeder} and notices.count() == 2
    assert all(
        path("team", team.pk) in n.message and "Buyer Pilot" not in n.message for n in notices
    )
    for member in [seller, seeder]:
        client.force_login(member)
        queue = client.get(path("team", team.pk))
        assert order.reference.encode() in queue.content and b"Unclaimed" in queue.content
        assert b'data-copy="Buyer Pilot"' in queue.content and b"Vale Industries" in queue.content
        for secret in (b"Private Alt", b"private delivery", b"Hidden Freight", b"99002001"):
            assert secret not in queue.content
            assert not client.get(path("team", team.pk), {"q": secret.decode()}).context["items"]
        for term in ("buyer pil", "vale ind"):
            assert list(client.get(path("team", team.pk), {"q": term}).context["items"]) == [order]
        assert client.get(url).status_code == 404
        assert (
            client.post(path("update", order.pk), {"action": "decline", "revision": 1}).status_code
            == 404
        )
    claim = path("claim", team.pk, order.pk)
    assert client.get(claim).status_code == 405
    protected = Client(enforce_csrf_checks=True)
    protected.force_login(seeder)
    assert protected.post(claim, {"revision": 1}).status_code == 403
    with patch("allianceauth.impersonate.decorators.is_impersonating", return_value=True):
        assert client.post(claim, {"revision": 1}).url != url
    with django_capture_on_commit_callbacks(execute=True):
        assert client.post(claim, {"revision": 1}).url == url
    assert Notification.objects.get(user=buyer).message.startswith("Order claimed")
    page = client.get(url)
    assert b'data-copy="Private Alt"' in page.content
    assert b"private delivery" in page.content and b"Send an item exchange" in page.content
    client.force_login(seller)
    assert client.post(claim, {"revision": 1}).url == path("team", team.pk)
    assert client.get(url).status_code == 404
    available = client.get(path("team", team.pk))
    assert b"Relay Pilot" not in available.content and b"Buyer Pilot" not in available.content
    queue = client.get(path("team", team.pk), {"status": "pipeline"})
    assert b"Relay Pilot" in queue.content and b"Buyer Pilot" in queue.content
    assert b"Private Alt" not in queue.content and b"private delivery" not in queue.content
    assert not client.get(path("summary")).context["items"]
    summary = client.get(path("team_summary", team.pk))
    pipeline = summary.context["totals"][0]
    assert pipeline["orders"] == 1 and pipeline["units"] == 2
    assert list(client.get(pipeline["url"]).context["items"]) == [order]
    assert list(client.get(summary.context["items"][0]["cells"][0]["url"]).context["items"]) == [
        order
    ]
    order.refresh_from_db()
    shared.refresh_from_db()
    assert shared.stock == 3 and order.seller == seeder and order.events.count() == 2


def test_queue_uses_current_main_with_no_recipient_fallback(client, team, shared, seller, buyer):
    order = buy(buyer, shared)
    client.force_login(seller)
    buyer.profile.main_character = add_character(buyer, "New main", 99002002)
    buyer.profile.save()
    url = path("team", team.pk)
    queue = client.get(url)
    assert b"New main" in queue.content and b"Buyer Pilot" not in queue.content
    assert not client.get(url, {"q": "Buyer Pilot"}).context["items"]
    buyer.profile.main_character = None
    buyer.profile.save()
    for missing in ("main", "account"):
        if missing == "account":
            buyer.delete()
        queue = client.get(url)
        assert order.reference.encode() in queue.content and b"Main unavailable" in queue.content
        assert b"Buyer Pilot" not in queue.content and b"New main" not in queue.content


def test_handoff_preserves_deadlines_and_restricts_contracts(team, shared, seller, seeder, buyer):
    order = buy(buyer, shared, 5)
    deadlines = (order.committed_at, order.due_at, order.withdraw_at)
    first = orders.claim_order(seller, team.pk, order.pk, 1)
    source = contracts.register_source(seller, token_for(seller), False)
    other = contracts.register_source(seeder, token_for(seeder), False)
    assert not contracts.apply_contract(other, order.pk, contract_for(other, order))
    released = orders.change_order(seller, first.pk, first.revision, "return_to_team")
    assert released.needs_seeder and not released.claimed_at
    assert not orders.visible_orders(seller).exists()
    with pytest.raises(ValidationError):
        orders.claim_order(seeder, team.pk, order.pk, 1)
    final = orders.claim_order(seeder, team.pk, order.pk, released.revision)
    assert (final.committed_at, final.due_at, final.withdraw_at) == deadlines
    assert not contracts.apply_contract(source, order.pk, contract_for(source, order))
    assert not contracts.apply_contract(
        other,
        order.pk,
        contract_for(other, order, date_issued=final.claimed_at - timedelta(seconds=3)),
    )
    contract = contract_for(other, order)
    assert contracts.apply_contract(other, order.pk, contract)
    final.refresh_from_db()
    with pytest.raises(PermissionDenied):
        orders.change_order(seeder, final.pk, final.revision, "return_to_team")
    contract.status = "finished"
    contract.acceptor_id = order.recipient_id
    assert contracts.apply_contract(other, order.pk, contract)
    assert Order.objects.get().status == Status.COMPLETED
    assert Listing.objects.get().stock == 0


@pytest.mark.parametrize("action", ["withdraw", "decline"])
def test_team_restock_once(
    team, buyer, shared, seller, importer, action, django_capture_on_commit_callbacks
):
    order = buy(buyer, shared, 5)
    StockWatch.objects.create(listing=shared, user=importer)
    if action == "decline":
        order = orders.claim_order(seller, team.pk, order.pk, 1)
    else:
        Order.objects.update(withdraw_at=timezone.now() - timedelta(hours=1))
    with django_capture_on_commit_callbacks(execute=True):
        orders.change_order(
            seller if action == "decline" else buyer, order.pk, order.revision, action
        )
    assert Notification.objects.filter(user=importer).count() == 1
    assert not StockWatch.objects.exists()
    assert Listing.objects.get().stock == 5
    with pytest.raises(ValidationError):
        orders.claim_order(seller, team.pk, order.pk, 1)


def test_no_eligible_seeder_and_team_group_removed(client, buyer, shared, team, seller, seeder):
    team.group.user_set.remove(seller, seeder)
    client.force_login(buyer)
    assert not client.get(path("market")).context["items"]
    with pytest.raises(ValidationError):
        buy(buyer, shared)
    assert not Order.objects.exists() and Listing.objects.get().stock == 5
    team.group.delete()
    client.force_login(buyer)
    assert not client.get(path("market")).context["items"]


def test_direct_trade_and_team_listing_deletion(client, shared, team, seeder, buyer, seller):
    order = buy(buyer, shared)
    assigned = orders.claim_order(seeder, team.pk, order.pk, 1)
    client.force_login(seller)
    assert client.post(
        path("delete", shared.pk), {"confirm": "delete", "revision": 1, "open_orders": 1}
    ).url == path("team_listings", team.pk)
    pending = orders.change_order(seeder, order.pk, assigned.revision, "request_confirmation")
    with pytest.raises(PermissionDenied):
        orders.change_order(seeder, order.pk, pending.revision, "return_to_team")
    done = orders.change_order(buyer, order.pk, pending.revision, "confirm")
    assert done.status == Status.COMPLETED and done.seller == seeder
    assert b"Deleted" in client.get(path("team_summary", team.pk)).content


def test_multiple_teams_keep_orders_and_summaries_separate(client, seller, buyer, shared, team):
    second = SeedingTeam.objects.create(name="Alpha", group=Group.objects.create(name="Other"))
    second.group.user_set.add(seller)
    order = buy(buyer, shared, 2)
    client.force_login(seller)
    page = client.get(path("team", second.pk))
    assert page.context["team_waiting"] == 1 and page.context["team_inbox"] == team
    assert b"1 to claim" in page.content
    assert order.reference.encode() not in page.content
    assert not client.get(path("team_summary", second.pk)).context["items"]
    assert not client.get(path("team_listings", second.pk)).context["items"]
    assert client.post(path("claim", second.pk, order.pk), {"revision": 1}).status_code == 404
    # A member cannot move the whole offer to another group by editing its form.
    client.post(
        path("edit", shared.pk), LISTING | {"revision": 1, "previous_stock": 3, "team": second.pk}
    )
    assert Listing.objects.get().team_id == team.pk
