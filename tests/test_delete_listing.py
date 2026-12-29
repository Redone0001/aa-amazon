from unittest.mock import patch

import pytest
from allianceauth.notifications.models import Notification
from django.http import Http404
from django.test import Client
from django.utils import timezone

from aamazon import contracts, orders
from aamazon.models import Listing, Order, Status, StockWatch

from .helpers import contract_for, path, pilot, token_for
from .test_market import checkout
from .test_stock import buy, stock

pytestmark = pytest.mark.django_db


def confirmation(item, open_orders=0):
    return {"revision": item.revision, "open_orders": open_orders, "confirm": "delete"}


def test_delete_only_owner_with_confirmation(client, buyer, seller, listing, importer):
    url = path("delete", listing.pk)
    data = confirmation(listing)
    assert client.get(url).status_code == 302
    for user in (buyer, importer, pilot("No access", 812, "sell")):
        client.force_login(user)
        assert client.get(url).status_code == 403
        assert client.post(url, data).status_code == 403
    client.force_login(pilot("Other", 813, "basic_access", "sell"))
    assert client.get(url).status_code == client.post(url, data).status_code == 404
    client.force_login(seller)
    assert url.encode() in client.get(path("listings")).content
    assert url.encode() in client.get(path("edit", listing.pk)).content
    assert url.encode() not in client.get(path("market")).content
    page = client.get(url)
    assert b"Delete listing?" in page.content and listing.title.encode() in page.content
    assert b"125,000,000 ISK" in page.content and b"Jita" in page.content
    assert client.delete(url).status_code == 405
    assert client.post(url, {"revision": 1}).status_code == 403
    protected = Client(enforce_csrf_checks=True)
    protected.force_login(seller)
    assert protected.post(url, data).status_code == 403
    with patch("allianceauth.impersonate.decorators.is_impersonating", return_value=True):
        assert client.post(url, data).url != path("listings")
    assert Listing.objects.get() == listing


@pytest.mark.parametrize("active", [True, False])
def test_unused_listing_removed_with_watches(client, buyer, seller, listing, active):
    listing.active = active
    listing.stock = 0
    listing.save()
    StockWatch.objects.create(user=buyer, listing=listing)
    client.force_login(seller)
    url = path("delete", listing.pk)
    assert client.get(url).status_code == 200
    assert client.post(url, confirmation(listing)).url == path("listings")
    assert not Listing.with_deleted.exists()
    assert not StockWatch.objects.exists()
    assert client.post(url, confirmation(listing)).status_code == 404


def test_stale_confirmation_must_be_reviewed(client, seller, buyer, listing):
    client.force_login(seller)
    url = path("delete", listing.pk)
    data = confirmation(listing)
    buy(buyer, listing)
    page = client.post(url, data, follow=True)
    assert b"open orders changed" in page.content and b"1 open order" in page.content
    client.post(path("toggle", listing.pk), {"revision": listing.revision})
    page = client.post(url, confirmation(listing, 1), follow=True)
    assert b"out of date" in page.content and b"Paused" in page.content
    assert Listing.objects.get() == listing


@pytest.mark.parametrize("action", ["decline", "withdraw", "confirm"])
def test_live_orders_survive_without_restocking(
    client, buyer, seller, listing, importer, action, django_capture_on_commit_callbacks
):
    stock(listing, 2)
    client.force_login(buyer)
    pending = checkout(client, listing, buyer)
    order = buy(buyer, listing, 2)
    StockWatch.objects.create(listing=listing, user=importer)
    client.force_login(seller)
    with django_capture_on_commit_callbacks(execute=True):
        assert client.post(path("delete", listing.pk), confirmation(listing, 1)).url == path(
            "listings"
        )
    assert not Notification.objects.exists()
    assert not StockWatch.objects.exists()
    assert not Listing.objects.exists()
    assert not client.get(path("listings")).context["items"]
    for name in ("toggle", "edit", "delete"):
        assert client.post(path(name, listing.pk), {"revision": 2}).status_code == 404
    client.force_login(buyer)
    assert not client.get(path("market")).context["items"]
    assert client.post(path("checkout", listing.pk), pending).status_code == 404
    assert client.post(path("watch_stock", listing.pk), {"action": "watch"}).status_code == 404
    with pytest.raises(Http404):
        buy(buyer, listing)
    original = Order.objects.get()
    assert original.listing.deleted_at and not original.listing.active
    assert original.status == Status.OPEN and original.total == 250000000
    assert original.description == listing.description and original.events.count() == 1
    assert original.reference.encode() in client.get(path("order", original.pk)).content
    if action == "withdraw":
        Order.objects.filter(pk=order.pk).update(withdraw_at=timezone.now())
    actor = seller if action == "decline" else buyer
    changed = orders.change_order(actor, order.pk, order.revision, action)
    assert changed.status in (Status.DECLINED, Status.WITHDRAWN, Status.COMPLETED)
    assert changed.events.count() == 2
    assert Listing.with_deleted.get().stock == 0


def test_contract_and_summary_survive_same_title_deletions(client, seller, buyer, listing):
    client.force_login(seller)
    source = contracts.register_source(seller, token_for(seller), False)
    first = buy(buyer, listing, 3)
    contract = contract_for(source, first)
    assert contracts.apply_contract(source, first.pk, contract)
    second = Listing.objects.get()
    second.pk = None
    second.save()
    other = buy(buyer, second)
    orders.change_order(buyer, other.pk, other.revision, "confirm")
    for item, count in [(listing, 1), (second, 0)]:
        assert client.post(path("delete", item.pk), confirmation(item, count)).url == path(
            "listings"
        )
    contract.status = "finished"
    contract.acceptor_id = first.recipient_id
    assert contracts.apply_contract(source, first.pk, contract)
    page = client.get(path("summary"))
    assert page.content.count(b"Deleted") == 2
    rows = page.context["items"]
    assert [row["listing_id"] for row in rows] == [listing.pk, second.pk]
    for row, expected in zip(rows, [first, other], strict=True):
        done = next(cell for cell in row["cells"] if cell["key"] == Status.COMPLETED)
        assert done["orders"] == 1 and done["units"] == expected.quantity
        assert list(client.get(done["url"]).context["items"]) == [expected]
