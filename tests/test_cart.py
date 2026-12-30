from decimal import Decimal
from unittest.mock import patch

import pytest
from allianceauth.authentication.models import CharacterOwnership
from allianceauth.notifications.models import Notification
from django.test import Client

from aamazon import cart
from aamazon.models import CartLine, Listing, Order, OrderEvent

from .helpers import add_character, path, pilot
from .test_fulfillment import offer
from .test_market import checkout

pytestmark = pytest.mark.django_db


def post_data(review, action="place"):
    result = {"snapshot": review["snapshot"], "action": action}
    for line in review["lines"]:
        result.update(
            {
                f"{line.pk}-recipient": line.recipient_id,
                f"{line.pk}-quantity": line.quantity,
                f"{line.pk}-note": line.note,
            }
        )
    return result


def test_cart_two_listings_and_characters(client, buyer, team, listing):
    client.force_login(buyer)
    alt = add_character(buyer, "Second Toon", 987001)
    ship = offer(team)
    assert b"Your cart is empty" in client.get(path("cart")).content
    assert client.get(path("add_to_cart", ship.pk)).status_code == 405
    assert (
        client.post(path("add_to_cart", ship.pk) + "?q=DPS").url
        == path("market") + f"?q=DPS#listing-{ship.pk}"
    )
    fields = checkout(
        client, listing, buyer, recipient=alt.character_id, quantity=2, note="Alt delivery"
    )
    assert client.post(path("checkout", listing.pk), fields | {"action": "cart"}).url == path(
        "cart"
    )
    assert not Order.objects.exists()
    page = client.get(path("cart"))
    assert b"345,000,000.02 ISK" in page.content
    review = page.context["cart"]
    assert review["units"] == 3 and len(review["by_character"]) == 2
    data = post_data(review)
    data[f"{review['lines'][0].pk}-quantity"] = 3
    data[f"{review['lines'][0].pk}-note"] = "Actual purchase"
    assert client.post(path("cart"), data).url == path("orders")
    assert not CartLine.objects.exists()
    assert Order.objects.get(listing=listing).recipient_name == "Second Toon"
    assert Order.objects.get(listing=listing).note == "Alt delivery"
    order = Order.objects.get(listing=ship)
    assert (
        order.needs_seeder
        and order.total == Decimal("285000000.06")
        and order.note == "Actual purchase"
    )
    assert order.recipient_name == "Buyer Pilot"
    assert client.post(path("cart"), data).status_code == 200
    assert Order.objects.count() == 2 and OrderEvent.objects.count() == 2


def test_split_listing_aggregates_stock_before_reserving(client, shared, buyer):
    client.force_login(buyer)
    alt = add_character(buyer, "Delivery Alt", 987011)
    cart.add(buyer, shared, quantity=3)
    line = cart.add(buyer, shared, recipient=alt, quantity=3)
    data = post_data(cart.review(buyer))
    assert b"5 available across" in client.post(path("cart"), data).content
    assert not Order.objects.exists() and Listing.objects.get().stock == 5
    assert CartLine.objects.count() == 2
    data[f"{line.pk}-quantity"] = 2
    assert client.post(path("cart"), data).url == path("orders")
    assert Listing.objects.get().stock == 0
    assert set(Order.objects.values_list("quantity", "recipient_name")) == {
        (2, "Delivery Alt"),
        (3, "Buyer Pilot"),
    }


@pytest.mark.parametrize(
    "reason",
    ["price", "revision", "stock", "paused", "deleted", "cart", "recipient", "forged", "lost"],
)
def test_stale_cart_does_not_buy_anything(client, buyer, shared, team, seller, reason):
    client.force_login(buyer)
    alt = add_character(buyer, "Alt", 987021)
    cart.add(buyer, shared, quantity=2)
    other = offer(team)
    line = cart.add(buyer, other, recipient=alt)
    data = post_data(cart.review(buyer))
    if reason == "price":
        Listing.objects.filter(pk=other.pk).update(price=99)
    elif reason == "revision":
        Listing.objects.filter(pk=other.pk).update(revision=2)
    elif reason == "stock":
        Listing.objects.filter(pk=other.pk).update(stock=0)
    elif reason == "paused":
        Listing.objects.filter(pk=other.pk).update(active=False)
    elif reason == "deleted":
        other.delete()
    elif reason == "cart":
        CartLine.objects.filter(pk=line.pk).update(quantity=3)
    elif reason == "recipient":
        data[f"{line.pk}-recipient"] = seller.profile.main_character.character_id
    elif reason == "lost":
        CharacterOwnership.objects.filter(character=alt).delete()
    else:
        data["snapshot"] = "bogus"
    page = client.post(path("cart"), data)
    assert page.status_code == 200
    assert not Order.objects.exists() and Listing.objects.get(pk=shared.pk).stock == 5
    assert CartLine.objects.filter(buyer=buyer, listing=shared).count() == 1


def test_late_error_rolls_back_orders_stock_and_alerts(
    client, buyer, shared, django_capture_on_commit_callbacks
):
    client.force_login(buyer)
    cart.add(buyer, shared, quantity=5)
    seller = pilot("Another seller", 987022, "basic_access", "sell")
    other = Listing.objects.create(
        seller=seller,
        title="Different offer",
        price=1,
        delivery_hours=24,
        category="ship",
        location="X-7",
    )
    cart.add(buyer, other)
    data = post_data(cart.review(buyer))
    seller.user_permissions.clear()
    with (
        django_capture_on_commit_callbacks(execute=True),
        patch("aamazon.orders.notify.info") as notify,
    ):
        assert b"seller is no longer available" in client.post(path("cart"), data).content
    notify.assert_not_called()
    assert not Notification.objects.exists() and not OrderEvent.objects.exists()
    assert Listing.objects.get(pk=shared.pk).stock == 5 and CartLine.objects.count() == 2


def test_private_cart_update_remove_and_csrf(client, buyer, listing, seller, team):
    client.force_login(buyer)
    one = cart.add(buyer, listing)
    two = cart.add(buyer, offer(team))
    data = post_data(cart.review(buyer), "save")
    data[f"{one.pk}-quantity"] = 4
    protected = Client(enforce_csrf_checks=True)
    protected.force_login(buyer)
    for url in (path("cart"), path("add_to_cart", listing.pk)):
        assert protected.post(url, data).status_code == 403
    client.force_login(seller)
    assert client.post(path("add_to_cart", listing.pk)).status_code == 403
    assert not client.get(path("cart")).context["cart"]["lines"]
    client.post(path("cart"), data | {"remove": one.pk})
    assert CartLine.objects.count() == 2
    client.force_login(buyer)
    assert client.post(path("cart"), data).url == path("cart")
    assert CartLine.objects.get(pk=one.pk).quantity == 4
    remove = post_data(cart.review(buyer), "save") | {"remove": two.pk}
    assert client.post(path("cart"), remove).url == path("cart")
    assert CartLine.objects.get() == one
    no_access = pilot("No access", 987025)
    client.force_login(no_access)
    assert client.get(path("cart")).status_code == 403
    assert client.post(path("add_to_cart", listing.pk)).status_code == 403


def test_self_claim_and_sold_out_not_available_to_cart(client, shared, seller, team, seeder):
    client.force_login(seller)
    assert client.post(path("add_to_cart", shared.pk)).status_code == 302
    team.group.user_set.remove(seeder)
    data = post_data(cart.review(seller))
    assert b"Another eligible seeder" in client.post(path("cart"), data).content
    assert not Order.objects.exists()
    team.group.user_set.add(seeder)
    Listing.objects.update(stock=0)
    client.post(path("add_to_cart", shared.pk))
    assert CartLine.objects.count() == 1
