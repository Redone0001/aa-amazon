from decimal import Decimal

import pytest

from aamazon import contracts, orders
from aamazon.models import Listing, Order, Status

from .helpers import contract_for, path, token_for
from .test_market import TERMS, request_import, transition
from .test_stock import buy

pytestmark = pytest.mark.django_db


def test_purchases_default_separates_sales_and_other_users(client, seller, buyer, seeder, listing):
    sale = buy(buyer, listing)
    other = Listing.objects.create(
        seller=seeder,
        title="Osprey",
        category="ship",
        location="Jita",
        price=Decimal("123456789.02"),
        delivery_hours=24,
    )
    purchase = buy(seller, other, 3)
    unrelated = buy(buyer, other)
    other.price = 100
    other.save()
    client.force_login(seller)
    url = path("orders")
    for params in ({}, {"role": "bad", "status": "invalid"}):
        page = client.get(url, params)
        assert page.context["has_sales"]
        assert list(page.context["items"]) == [purchase]
        assert page.context["payment"] == {
            "orders": 1,
            "units": 3,
            "in_progress": Decimal("370370367.06"),
            "contracts": 0,
            "total": Decimal("370370367.06"),
        }
        assert b"370,370,367.06 ISK" in page.content
        assert b'data-copy="370370367.06"' in page.content
        assert "× 3" in page.content.decode()
    for role, expected in (("seller", {sale}), ("all", {purchase, sale})):
        page = client.get(url, {"role": role})
        assert set(page.context["items"]) == expected
        assert unrelated.reference.encode() not in page.content
        assert b"Total to pay" not in page.content


def test_total_across_pages_filters_and_contracts(client, seller, buyer, listing):
    committed = [buy(buyer, listing, 2) for _ in range(20)]
    sent = buy(buyer, listing)
    source = contracts.register_source(seller, token_for(seller), False)
    assert contracts.apply_contract(source, sent.pk, contract_for(source, sent))
    client.force_login(buyer)
    url = path("orders")
    for params, count in [
        ({}, 20),
        ({"page": 2}, 1),
        ({"status": "sent"}, 1),
        ({"q": committed[0].reference}, 1),
        ({"q": "no such order"}, 0),
    ]:
        page = client.get(url, params)
        assert len(page.context["items"]) == count
        assert page.context["payment"] == {
            "orders": 21,
            "units": 41,
            "in_progress": 5000000000,
            "contracts": 125000000,
            "total": 5125000000,
        }
        assert not page.context["has_sales"]
        assert b"21 orders" in page.content and b"41 units" in page.content
        assert b'data-copy="5125000000"' in page.content


def test_only_accepted_import_counts_until_receipt(client, buyer, importer):
    request_import(client, buyer, "Tritanium 300")
    order = Order.objects.get()
    url = path("orders")
    page = client.get(url)
    assert list(page.context["items"]) == [order] and page.context["payment"]["total"] == 0
    client.force_login(importer)
    assert b"Total to pay" not in client.get(path("desk")).content
    transition(client, order, "quote", **TERMS)
    client.force_login(buyer)
    quote = client.get(url)
    assert b"Quote only" in quote.content and quote.context["payment"]["total"] == 0
    transition(client, order, "accept")
    assert client.get(url).context["payment"]["total"] == 1250000000
    client.force_login(importer)
    transition(client, order, "request_confirmation")
    client.force_login(buyer)
    assert client.get(url).context["payment"]["total"] == 1250000000
    transition(client, order, "confirm")
    page = client.get(url)
    assert page.context["payment"]["total"] == 0 and b"No active purchases" in page.content
    assert list(client.get(url, {"status": "history"}).context["items"]) == [order]


def test_buyer_history_is_opt_in_and_closed_sales_remain_accessible(client, buyer, seller, listing):
    done = buy(buyer, listing)
    orders.change_order(buyer, done.pk, done.revision, "confirm")
    declined = buy(buyer, listing)
    orders.change_order(seller, declined.pk, declined.revision, "decline")
    request_import(client, buyer, "Tritanium 500")
    withdrawn = Order.objects.get(status=Status.REQUESTED)
    transition(client, withdrawn, "withdraw")
    active = buy(buyer, listing)
    url = path("orders")
    assert list(client.get(url).context["items"]) == [active]
    for status, expected in [
        ("history", {done, declined, withdrawn}),
        ("closed", {declined, withdrawn}),
        ("completed", {done}),
        ("withdrawn", {withdrawn}),
        ("declined", {declined}),
    ]:
        history = client.get(url, {"status": status})
        assert set(history.context["items"]) == expected
        assert b"Closed (UTC)" in history.content and b"Total to pay" not in history.content
    seller.user_permissions.remove(seller.user_permissions.get(codename="sell"))
    client.force_login(seller)
    assert client.get(url).context["has_sales"]
    history = client.get(url, {"role": "seller", "status": "history"})
    assert set(history.context["items"]) == {done, declined}


def test_team_claim_does_not_duplicate_or_hide_purchase(client, buyer, seller, shared, team):
    order = buy(buyer, shared, 5)
    client.force_login(buyer)
    url = path("orders")
    for claimed in (False, True):
        if claimed:
            orders.claim_order(seller, team.pk, order.pk, order.revision)
        page = client.get(url)
        assert list(page.context["items"]) == [order]
        assert page.context["payment"]["total"] == 625000000
        assert team.name.encode() in page.content
