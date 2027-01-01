"""Run with --ds=tests.settings_race. Overlap independent checkouts for the last units."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import connections
from django.http import Http404
from django.test import Client

from aamazon import orders
from aamazon.models import Listing, Order, SeedingTeam, order_reference

from .helpers import path, pilot


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("bulk", [False, True])
def test_two_seeders_cannot_both_claim_the_same_orders(bulk):
    buyer = pilot("Buyer", 98101, "basic_access")
    members = [pilot(f"Seeder {i}", 98102 + i, "basic_access", "sell") for i in range(2)]
    group = Group.objects.create(name="Logistics")
    group.user_set.add(*members)
    team = SeedingTeam.objects.create(name="Fleet", group=group)
    item = Listing.objects.create(
        team=team,
        title="Hull",
        category="ship",
        location="Jita",
        price=100,
        delivery_hours=2,
        stock=5,
    )
    order = orders.place_order(
        buyer,
        dict(recipient=buyer.profile.main_character, ticket=order_reference(), quantity=3, note=""),
        item,
    )
    if bulk:
        extra = orders.place_order(
            buyer,
            dict(
                recipient=buyer.profile.main_character,
                ticket=order_reference(),
                quantity=1,
                note="",
            ),
            item,
        )
    ready = Barrier(2, timeout=10)

    def claim(member):
        try:
            ready.wait()
            if bulk:
                return orders.claim_orders(member, team.pk, {order.pk: 1, extra.pk: 1})[0].seller_id
            return orders.claim_order(member, team.pk, order.pk, 1).seller_id
        except ValidationError:
            return None
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, members, timeout=30))
    order.refresh_from_db()
    item.refresh_from_db()
    assert results.count(None) == 1 and order.seller_id in results
    assert order.seller_id in [user.pk for user in members]
    assert order.revision == order.events.count() == 2 and item.stock == (1 if bulk else 2)
    if bulk:
        extra.refresh_from_db()
        assert extra.seller_id == order.seller_id and extra.events.count() == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("retry", [False, True])
def test_last_five_units(retry):
    seller = pilot("Store", 99901, "basic_access", "sell")
    buyer = pilot("First", 99902, "basic_access")
    other = buyer if retry else pilot("Second", 99903, "basic_access")
    item = Listing.objects.create(
        seller=seller,
        title="Hull",
        category="ship",
        location="Jita",
        price=100,
        delivery_hours=2,
        stock=5,
    )
    ticket = order_reference()
    ready = Barrier(2, timeout=10)

    def checkout(user, reference):
        try:
            snapshot = Listing.objects.get(pk=item.pk)
            assert snapshot.stock == 5
            data = dict(
                recipient=user.profile.main_character, ticket=reference, quantity=5, note=""
            )
            ready.wait()
            return orders.place_order(user, data, snapshot).pk
        except ValidationError as error:
            assert "sold out" in error.message
            return None
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(checkout, buyer, ticket)
        second = pool.submit(checkout, other, ticket if retry else order_reference())
        results = [first.result(timeout=30), second.result(timeout=30)]
    order = Order.objects.get()
    item.refresh_from_db()
    assert item.stock == 0 and order.quantity == 5 and order.events.count() == 1
    assert results.count(order.pk) == (2 if retry else 1)
    assert results.count(None) == (0 if retry else 1)


@pytest.mark.django_db(transaction=True)
def test_delete_and_checkout_are_serialized():
    seller = pilot("Store", 99901, "basic_access", "sell")
    buyer = pilot("First", 99902, "basic_access")
    item = Listing.objects.create(
        seller=seller, title="Hull", category="ship", location="Jita", price=100, delivery_hours=2
    )
    client = Client()
    client.force_login(seller)
    url = path("delete", item.pk)
    data = dict(
        recipient=buyer.profile.main_character, ticket=order_reference(), quantity=1, note=""
    )
    ready = Barrier(2, timeout=10)

    def delete():
        try:
            ready.wait()
            return client.post(url, {"revision": 1, "open_orders": 0, "confirm": "delete"}).url
        finally:
            connections.close_all()

    def checkout():
        try:
            ready.wait()
            return orders.place_order(buyer, data, item)
        except Http404:
            return None
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        removal = pool.submit(delete)
        purchase = pool.submit(checkout)
        redirect = removal.result(timeout=30)
        order = purchase.result(timeout=30)
    if order:
        assert redirect == url  # The seller must review the new open order first.
        assert Listing.objects.get() == item and Order.objects.get() == order
    else:
        assert redirect == path("listings")
        assert not Listing.with_deleted.exists() and not Order.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("retry", [True, False])
def test_overlapping_cart_checkouts(retry):
    from aamazon import cart
    from aamazon.models import CartLine

    from .test_cart import post_data

    seller = pilot("Ship Store", 99401, "basic_access", "sell")
    buyer = pilot("Cart Buyer", 99402, "basic_access")
    other = buyer if retry else pilot("Other Buyer", 99403, "basic_access")
    ships = [
        Listing.objects.create(
            seller=seller,
            title=title,
            category="ship",
            location="X-7",
            price=100,
            delivery_hours=120,
            stock=2,
        )
        for title in ("Scimitar", "Basilisk")
    ]
    for item in ships:
        cart.add(buyer, item, quantity=2)
    if not retry:
        for item in reversed(ships):
            cart.add(other, item, quantity=2)
    ready = Barrier(2, timeout=10)

    def place(user):
        try:
            data = post_data(cart.review(user))
            ready.wait()
            cart.submit(user, data)
            return user.pk
        except ValidationError:
            return None
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(place, [buyer, other], timeout=30))
    assert results.count(None) == 1
    assert Order.objects.count() == 2
    assert set(Order.objects.values_list("buyer_id", flat=True)) == set(results) - {None}
    assert not Listing.objects.filter(stock__gt=0).exists()
    assert CartLine.objects.count() == (0 if retry else 2)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("other", ["sync", "release", "withdraw"])
def test_quote_completion_races_have_one_winner(other, buyer, importer):
    from aamazon import contracts
    from aamazon.models import Status

    from .helpers import contract_for, token_for

    request = orders.place_order(
        buyer,
        dict(
            recipient=buyer.profile.main_character,
            ticket=order_reference(),
            note="",
            title="Import",
            items="EMP S 1000",
            location="Jita",
        ),
    )
    order = orders.change_order(
        importer, request.pk, request.revision, "quote", {"price": 100, "delivery_hours": 24}
    )
    source = contracts.register_source(importer, token_for(importer), False)
    contract = contract_for(source, order, status="finished", acceptor_id=order.recipient_id)
    ready = Barrier(2, timeout=10)

    def submit(action):
        try:
            ready.wait()
            if action == "sync":
                return contracts.apply_contract(source, order.pk, contract)
            orders.change_order(buyer, order.pk, order.revision, action)
            return True
        except ValidationError:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ["sync", other], timeout=30))
    assert results.count(True) == 1
    order.refresh_from_db()
    assert order.events.count() == 3
    if results[0] or other == "sync":
        assert order.status == Status.COMPLETED and order.contract_id == contract.contract_id
    else:
        assert order.status == (Status.REQUESTED if other == "release" else Status.WITHDRAWN)
        assert not order.contract_id and not order.committed_at


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("op", ["review", "claim"])
def test_competing_team_order_updates(team, seller, buyer, seeder, op):
    from aamazon import adjustments

    from .test_adjustments import grant, revise, tokens
    from .test_fulfillment import offer
    from .test_stock import buy

    manager = grant(seller)
    other = grant(seeder)
    item = offer(team)
    row = buy(buyer, item)
    revise(item, price=210)
    reviews = [tokens(person, team) for person in (manager, other)]
    ready = Barrier(2, timeout=10)

    def submit(number):
        try:
            ready.wait()
            if op == "claim" and number:
                orders.claim_order(other, team.pk, row.pk, row.revision)
            else:
                adjustments.apply(other if number else manager, team, reviews[number])
            return True
        except ValidationError:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, [0, 1], timeout=30))
    row.refresh_from_db()
    assert sum(results) == 1 and row.events.count() == row.revision == 2
    assert (row.unit_price == 210) != (row.seller_id == other.pk)
