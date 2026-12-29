from datetime import timedelta
from unittest.mock import patch

import pytest
from allianceauth.notifications.models import Notification
from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import Client
from django.utils import timezone

from aamazon import orders
from aamazon.models import Listing, Order, Status, StockWatch, order_reference

from .helpers import path, pilot
from .test_market import LISTING, TERMS, checkout, request_import, transition

pytestmark = pytest.mark.django_db


def stock(listing, quantity):
    listing.stock = quantity
    listing.save(update_fields=["stock"])


def buy(buyer, listing, quantity=1, ticket=None):
    return orders.place_order(
        buyer,
        dict(
            recipient=buyer.profile.main_character,
            ticket=ticket or order_reference(),
            note="",
            quantity=quantity,
        ),
        listing,
    )


def test_five_units_last_purchase_retry_and_stale_checkout(client, seller, buyer, listing):
    stock(listing, 5)
    client.force_login(buyer)
    assert b"5 available" in client.get(path("market")).content
    url = path("checkout", listing.pk)
    assert b'max="5"' in client.get(url).content
    first = checkout(client, listing, buyer, quantity=5)
    second = checkout(client, listing, buyer, quantity=1)
    response = client.post(url, first)
    assert response.status_code == 302
    assert client.post(url, first).url == response.url
    for page in [client.get(url), client.post(url, second)]:
        assert b"Notify me when back in stock" in page.content
        assert b'name="quantity"' not in page.content and b"Place order" not in page.content
    assert b"Sold out" in client.get(path("market")).content
    assert b"Notify me" in client.get(path("market")).content
    order = Order.objects.get()
    assert order.from_stock and order.quantity == 5 and order.total == 625000000
    listing.refresh_from_db()
    assert listing.stock == 0
    transition(client, order, "confirm")
    listing.refresh_from_db()
    assert listing.stock == 0 and order.status == Status.COMPLETED
    client.force_login(seller)
    assert b"Notify me" not in client.get(path("market")).content


def test_locked_stock_and_rollback(listing, buyer):
    stock(listing, 6)
    other = pilot("Other", 100, "basic_access")
    stale_listing = Listing.objects.get(pk=listing.pk)
    with transaction.atomic():
        buy(buyer, listing, 6)
        transaction.set_rollback(True)
    assert Listing.objects.get().stock == 6 and not Order.objects.exists()
    buy(buyer, listing, 5)
    with pytest.raises(ValidationError, match="Only 1 available"):
        buy(other, stale_listing, 2)
    for quantity in (0, -1, 10001, 1.5):
        with pytest.raises(ValidationError):
            buy(other, stale_listing, quantity)
    buy(other, stale_listing)
    with pytest.raises(ValidationError, match="sold out"):
        buy(other, stale_listing)
    assert Listing.objects.get().stock == 0 and Order.objects.count() == 2


def test_stale_seller_edit_does_not_replace_reservations(client, seller, buyer, listing):
    client.force_login(seller)
    url = path("edit", listing.pk)
    for wrong in ("-1", "0.5", str(2**64)):
        response = client.post(url, LISTING | dict(stock=wrong, revision=1))
        assert "stock" in response.context["form"].errors
    assert client.post(url, LISTING | dict(stock=6, revision=1)).status_code == 302
    listing.refresh_from_db()
    assert listing.stock == 6
    assert b'name="previous_stock" value="6"' in client.get(url).content
    buy(buyer, listing, 5)
    assert client.post(url, LISTING | dict(stock=8, previous_stock=6, revision=2)).url == url
    listing.refresh_from_db()
    assert listing.stock == 1 and listing.revision == 2
    assert (
        client.post(url, LISTING | dict(stock="", previous_stock=1, revision=2)).status_code == 302
    )
    assert Listing.objects.get().stock is None


@pytest.mark.parametrize("action", ["decline", "withdraw"])
def test_return_reserved_units_once(
    client, seller, buyer, listing, action, django_capture_on_commit_callbacks
):
    stock(listing, 5)
    order = buy(buyer, listing, 5)
    watcher = pilot("Watcher", 109, "basic_access")
    StockWatch.objects.create(user=watcher, listing=listing)
    client.force_login(seller if action == "decline" else buyer)
    if action == "withdraw":
        transition(client, order, action)
        assert Listing.objects.get().stock == 0 and StockWatch.objects.exists()
        Order.objects.update(withdraw_at=timezone.now() - timedelta(hours=1))
    with django_capture_on_commit_callbacks(execute=True):
        transition(client, order, action)
        revision = order.revision
        transition(client, order, action)
        assert order.revision == revision and order.status in (Status.WITHDRAWN, Status.DECLINED)
        assert not Notification.objects.filter(user=watcher).exists()
    listing.refresh_from_db()
    assert listing.stock == 5
    assert not StockWatch.objects.exists()
    notice = Notification.objects.get(user=watcher)
    assert "Back in stock" in notice.title and path("checkout", listing.pk) in notice.message


def test_unlimited_orders_do_not_inflate_new_stock(seller, buyer, listing):
    order = buy(buyer, listing, 10)
    assert not order.from_stock and Listing.objects.get().stock is None
    stock(listing, 2)
    orders.change_order(seller, order.pk, order.revision, "decline")
    assert Listing.objects.get().stock == 2


def test_stock_alert_permissions_idempotency_and_cancel(client, seller, buyer, listing):
    url = path("watch_stock", listing.pk)
    client.force_login(buyer)
    assert client.get(url).status_code == 405
    assert client.post(url, {"action": "watch"}).url == path("checkout", listing.pk)
    assert not StockWatch.objects.exists()
    stock(listing, 0)
    protected = Client(enforce_csrf_checks=True)
    protected.force_login(buyer)
    assert protected.post(url, {"action": "watch"}).status_code == 403
    client.force_login(seller)
    assert client.post(url, {"action": "watch"}).status_code == 403
    client.force_login(pilot("Visitor", 70))
    assert client.post(url, {"action": "watch"}).status_code == 403
    client.force_login(buyer)
    with patch("allianceauth.impersonate.decorators.is_impersonating", return_value=True):
        client.post(url, {"action": "watch"})
    assert not StockWatch.objects.exists()
    for _ in range(2):
        client.post(url, {"action": "watch", "user": seller.pk})
    assert StockWatch.objects.get().user == buyer
    assert b"Cancel alert" in client.get(path("market")).content
    for _ in range(2):
        client.post(url, {"action": "unwatch"})
    assert not StockWatch.objects.exists() and not Order.objects.exists()


@pytest.mark.parametrize("quantity", [3, ""])
def test_stock_alert_only_on_available_republish(
    client, seller, buyer, listing, quantity, django_capture_on_commit_callbacks
):
    stock(listing, 0)
    client.force_login(buyer)
    client.post(path("watch_stock", listing.pk), {"action": "watch"})
    StockWatch.objects.create(user=pilot("Lost access", 107), listing=listing)
    client.force_login(seller)
    with django_capture_on_commit_callbacks(execute=True):
        client.post(path("toggle", listing.pk), {"revision": 1})
        client.post(
            path("edit", listing.pk), LISTING | dict(revision=2, previous_stock=0, stock=quantity)
        )
    assert not Notification.objects.exists() and StockWatch.objects.count() == 2
    with django_capture_on_commit_callbacks(execute=True):
        for revision in (3, 4, 5):
            client.post(path("toggle", listing.pk), {"revision": revision})
    assert Notification.objects.get().user == buyer and not StockWatch.objects.exists()


def test_summary_private_grouped_and_clickable(client, seller, buyer, importer, listing):
    for user in (buyer, importer, pilot("No access", 103, "sell")):
        client.force_login(user)
        assert client.get(path("summary")).status_code == 403
    client.force_login(buyer)
    assert b"Summary" not in client.get(path("market")).content
    client.force_login(seller)
    assert b"No sales yet" in client.get(path("summary")).content
    same_title = Listing.objects.get()
    same_title.pk = None
    same_title.save()
    unrelated = Listing.objects.get(pk=listing.pk)
    unrelated.pk = None
    unrelated.seller = pilot("Another seller", 102, "sell", "basic_access")
    unrelated.title = "Private"
    unrelated.save()
    buy(seller, unrelated, 77)
    buy(buyer, same_title, 2)
    buy(buyer, listing, 5)
    listing.title = "Renamed"
    listing.save()
    buy(buyer, listing, 1)
    for state, quantity in [
        (Status.SENT, 3),
        (Status.COMPLETED, 10),
        (Status.WITHDRAWN, 7),
        (Status.DECLINED, 4),
    ]:
        order = buy(buyer, listing, quantity)
        Order.objects.filter(pk=order.pk).update(status=state)
    page = client.get(path("summary"))
    assert b"Private" not in page.content
    assert [(t["orders"], t["units"]) for t in page.context["totals"]] == [
        (4, 11),
        (1, 10),
        (2, 11),
    ]
    assert len(page.context["items"]) == 2
    row = page.context["items"][0]
    assert row["name"] == "Renamed"
    assert [(c["orders"], c["units"]) for c in row["cells"]] == [
        (3, 9),
        (0, 0),
        (2, 6),
        (1, 3),
        (1, 10),
        (1, 7),
        (1, 4),
    ]
    for cell in row["cells"]:
        matches = client.get(cell["url"]).context["items"]
        assert len(matches) == cell["orders"] and sum(o.quantity for o in matches) == cell["units"]
        assert all(o.listing_id == listing.pk and o.seller == seller for o in matches)
    client.force_login(unrelated.seller)
    assert b"Renamed" not in client.get(path("summary")).content


def test_assigned_imports_and_pagination(client, seller, buyer, importer, listing):
    seller.user_permissions.add(importer.user_permissions.get(codename="import_goods"))
    request_import(client, buyer, "Tritanium 5")
    order = Order.objects.get()
    client.force_login(seller)
    assert not client.get(path("summary")).context["items"]
    transition(client, order, "quote", **TERMS)
    page = client.get(path("summary"))
    row = page.context["items"][0]
    assert row["kind"] == "import" and row["cells"][1]["orders"] == 1
    assert list(client.get(row["cells"][1]["url"]).context["items"]) == [order]
    for i in range(20):
        listing.pk = None
        listing.title = f"Offer {i}"
        listing.save()
        buy(buyer, listing, 2)
    page = client.get(path("summary"), {"page": 2})
    assert page.context["items"].paginator.count == 21
    assert page.context["totals"][0]["units"] == 41
