"""Seeder queue visibility, totals, filtering and cross-page claims."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Group
from django.test import Client
from django.utils import timezone

from aamazon import orders
from aamazon.models import Order, SeedingTeam, Status

from .helpers import path, pilot
from .test_fulfillment import offer, sale
from .test_stock import buy

pytestmark = pytest.mark.django_db


def key(order):
    return f"{order.pk}:{order.revision}"


def test_queue_totals_distinguish_eligible_filtered_and_team_pipeline(
    client, seller, buyer, team, seeder, shared
):
    ship = offer(team)
    first, second = buy(buyer, ship, 3), buy(buyer, ship, 2)
    extra = buy(buyer, shared)
    own = buy(seller, shared)
    assigned = sale(seeder, buyer, ship)
    sent = sale(seller, buyer, ship)
    Order.objects.filter(pk=sent.pk).update(status=Status.SENT)
    done = sale(seeder, buyer, ship)
    orders.change_order(buyer, done.pk, done.revision, "confirm")
    client.force_login(seller)
    url = path("team", team.pk)
    page = client.get(url)
    assert list(page.context["items"]) == [first, second, extra]
    assert set(page.context["claim_index"]) == {key(first), key(second), key(extra)}
    assert (
        page.context["waiting"]
        == page.context["matched"]
        == {"orders": 3, "units": 6, "total": Decimal("600000000.10")}
    )
    assert page.context["pipeline"] == {"orders": 6, "units": 9, "total": Decimal("915000000.14")}
    assert page.context["breakdown"][0] == {
        "pk": ship.pk,
        "title": ship.title,
        "orders": 2,
        "units": 5,
        "total": Decimal("475000000.10"),
    }
    pipeline = client.get(url, {"status": "pipeline"})
    assert set(pipeline.context["items"]) == {first, second, extra, own, assigned, sent}
    assert pipeline.context["matched"] == page.context["pipeline"]
    assert pipeline.context["claims"]["count"] == 3
    assert pipeline.context["claims"]["total"] == Decimal("600000000.10")
    filtered = client.get(url, {"listing": ship.pk})
    assert filtered.context["waiting"] == page.context["waiting"]
    assert filtered.context["matched"]["units"] == 5
    assert filtered.context["claims"]["total"] == Decimal("475000000.10")
    assert set(client.get(url, {"status": "completed"}).context["items"]) == {done}
    for field in ("buyer", "corp", "seeder"):
        assert f'name="{field}"' not in page.content.decode()
    search = client.get(url, {"status": "pipeline", "q": assigned.seller_name})
    assert list(search.context["items"]) == [assigned]
    assert search.context["claims"] is None


def test_filters_deadline_boundaries_sort_and_filtered_claim_all(client, seller, buyer, team):
    other = pilot("Other Main", 99120003, "basic_access")
    other.profile.main_character.corporation_name = "Different Corp"
    other.profile.main_character.save()
    item = offer(team)
    early = buy(buyer, item)
    now = timezone.now()
    next_day = buy(buyer, item, 4)
    third_day = buy(other, item, 3)
    late = buy(buyer, offer(team, location="X-7", price=Decimal("950000000.01")), 2)
    for row, hours in [(early, -1), (next_day, 0), (third_day, 24), (late, 72)]:
        Order.objects.filter(pk=row.pk).update(due_at=now + timedelta(hours=hours))
    client.force_login(seller)
    url = path("team", team.pk)

    def results(**params):
        return list(client.get(url, params).context["items"])

    with patch("aamazon.queue.timezone.now", return_value=now):
        assert results(deadline="overdue") == [early]
        assert results(deadline="24") == [next_day]
        assert results(deadline="72") == [next_day, third_day]
        assert results(deadline="later") == [late]
    assert results(sort="-quantity") == [next_day, third_day, late, early]
    assert results(sort="amount") == [early, third_day, next_day, late]
    assert results(sort="-amount") == [late, next_day, third_day, early]
    assert results(sort="-due") == [late, third_day, next_day, early]
    assert results(location="X-7") == [late]
    assert results(q="Other Main") == [third_day]
    assert results(q="Different Corp") == [third_day]
    assert results(unknown=True, sort="buyer__email", status="invalid") == [
        early,
        next_day,
        third_day,
        late,
    ]
    assert not results(q="Other Main", location="X-7")
    filters = {"location": "Jita", "listing": item.pk, "q": "Different Corp"}
    filtered = client.get(url, filters).context
    assert filtered["matched"] == {"orders": 1, "units": 3, "total": third_day.total}
    assert filtered["claims"]["count"] == 1
    assert filtered["claims"]["units"] == 3
    client.post(
        path("bulk_claim", team.pk),
        {"action": "all", "snapshot": filtered["claims"]["snapshot"], "scope": "all"},
    )
    assert list(Order.objects.filter(seller=seller)) == [third_day]


def test_across_pages_review_rechecks_scope_and_terms(client, seller, buyer, team, seeder):
    ship = offer(team)
    other = SeedingTeam.objects.create(
        name="Elsewhere", group=Group.objects.create(name="Elsewhere")
    )
    other.group.user_set.add(seller)
    elsewhere = buy(buyer, offer(other, "Different team"))
    ready = buy(buyer, ship, 3)
    other_page = buy(buyer, ship)
    stale = buy(buyer, ship)
    lost = buy(buyer, ship)
    own = buy(seller, ship)
    omitted = buy(buyer, ship)
    Order.objects.filter(pk=ready.pk).update(
        recipient_name="Private character", note="Silent delivery"
    )
    orders.claim_order(seeder, team.pk, lost.pk, lost.revision)
    Order.objects.filter(pk=stale.pk).update(revision=2)
    client.force_login(seller)
    url = path("review_claim", team.pk)
    data = {
        "chosen": [key(ready), key(stale), key(lost), key(elsewhere)],
        "off_page": f"{key(other_page)} {key(own)} {key(ready)} invalid",
    }
    assert client.get(url).status_code == 405
    page = client.post(url, data)
    assert page.context["removed"] == 5
    assert list(page.context["items"]) == [ready, other_page]
    assert [g["units"] for g in page.context["pickups"]] == [4]
    for secret in (
        b"Silent delivery",
        b"Private character",
        b"Different team",
        lost.reference.encode(),
        own.reference.encode(),
    ):
        assert secret not in page.content
    assert not Order.objects.filter(seller=seller).exists()
    claims = path("bulk_claim", team.pk)
    submit = {"snapshot": page.context["snapshot"], "action": "selected"}
    assert client.post(claims, submit | {"chosen": [ready.pk, omitted.pk]}).status_code == 403
    response = client.post(claims, submit | {"chosen": [ready.pk, other_page.pk]})
    assert response.url == path("deliveries", team.pk)
    assert set(Order.objects.filter(seller=seller)) == {ready, other_page}


def test_review_pickups_count_units_and_distinguish_same_name_offers(client, seller, buyer, team):
    ship = offer(team)
    other = offer(team, ship.title, "X-7OMU")
    first = buy(buyer, ship, 2)
    second = buy(pilot("Another buyer", 90880888, "basic_access"), ship, 3)
    third = buy(buyer, other, 10)
    ship.title = "Renamed after purchase"
    ship.save()
    client.force_login(seller)
    page = client.post(
        path("review_claim", team.pk),
        {"chosen": [key(first), key(third)], "off_page": key(second)},
    )
    groups = page.context["pickups"]
    assert {g["title"]: g["units"] for g in groups} == {
        f"DPS Svipul · #{ship.pk}": 5,
        f"DPS Svipul · #{other.pk}": 10,
    }
    assert "5 ×" in page.content.decode() and "10 ×" in page.content.decode()
    assert b"Renamed after purchase" not in page.content
    amounts = page.context["claim_index"]
    assert amounts[key(first)][3] == amounts[key(second)][3] != amounts[key(third)][3]
    assert not Order.objects.filter(seller=seller).exists()


def test_review_pickups_keep_unlinked_orders_separate_and_handle_empty(client, seller, buyer, team):
    ship = offer(team)
    rows = [buy(buyer, ship, qty) for qty in [5, 10]]
    Order.objects.filter(pk__in=[o.pk for o in rows]).update(listing=None)
    client.force_login(seller)
    url = path("review_claim", team.pk)
    page = client.post(url, {"chosen": [key(o) for o in rows]})
    assert sorted(group["units"] for group in page.context["pickups"]) == [5, 10]
    empty = client.post(url, {"chosen": ["invalid"]})
    assert not empty.context["pickups"]
    assert b"Pickup list" not in empty.content
    assert b"No selected orders available" in empty.content


def test_pickup_versions_follow_goods_and_destination_not_price(client, seller, buyer, team):
    ship = offer(team)
    ship.description = "Private fit\nEMP S x1000"
    ship.save()
    first = buy(buyer, ship, 2)
    ship.description = "Private fit\r\nEMP S x1000"
    ship.price = Decimal("100000000")
    ship.save()
    second = buy(buyer, ship, 3)
    ship.title = "DPS Svipul <reserve>"
    ship.location = "X-7OMU"
    ship.save()
    third = buy(buyer, ship, 10)
    client.force_login(seller)
    page = client.post(
        path("review_claim", team.pk), {"chosen": list(map(key, [first, second, third]))}
    )
    (group,) = page.context["pickups"]
    assert group["title"] == f"Listing #{ship.pk}" and group["units"] == 15
    assert [(v["label"], v["units"]) for v in group["variants"]] == [
        ("DPS Svipul · Jita", 5),
        ("DPS Svipul <reserve> · X-7OMU", 10),
    ]
    assert b"&lt;reserve&gt;" in page.content
    assert b"Private fit" not in page.content


def test_review_stale_after_review_claims_nothing(client, seller, seeder, team, buyer, shared):
    rows = [buy(buyer, shared) for _ in range(2)]
    client.force_login(seller)
    review = client.post(path("review_claim", team.pk), {"chosen": [key(r) for r in rows]})
    orders.claim_order(seeder, team.pk, rows[1].pk, rows[1].revision)
    result = client.post(
        path("bulk_claim", team.pk),
        {
            "action": "selected",
            "snapshot": review.context["snapshot"],
            "chosen": [o.pk for o in rows],
        },
    )
    assert result.url == path("team", team.pk)
    assert not Order.objects.filter(seller=seller).exists()


def test_review_restricted_to_active_members(client, seller, team, buyer, shared):
    item = buy(buyer, shared)
    url = path("review_claim", team.pk)
    data = {"chosen": [key(item)]}
    client.force_login(buyer)
    assert client.post(url, data).status_code == 403
    protected = Client(enforce_csrf_checks=True)
    protected.force_login(seller)
    assert protected.post(url, data).status_code == 403
    client.force_login(seller)
    team.group.user_set.remove(seller)
    assert client.post(url, data).status_code == 404
    assert client.get(path("team", team.pk)).status_code == 404


DEMO_TYPES = {
    "svipul": (Decimal(5000), True),
    "scimitar": (Decimal(10000), True),
    "kitsune": (Decimal(2500), True),
    "devoter": (Decimal(10000), True),
    "legion": (Decimal(5000), True),
    "damage control ii": (Decimal(5), False),
    "emp s": (Decimal("0.0025"), False),
    "combat scanner probe i": (Decimal(1), False),
}


def busy_queue(team, seller):
    """Fictional orders for pagination, cross-filter selection and long-name checks."""
    buyers = []
    for i, (name, corp) in enumerate(
        [
            ("Iris Vale", "Vale Industries"),
            ("Orin Kale", "Aurora Logistics"),
            ("Vela Nox", "Vale Industries"),
            ("Mara Voss", "Northstar Expeditionary Fleet"),
            ("Long Distance Courier Pilot", "Aurora Logistics"),
        ]
    ):
        user = pilot(name, 90880000 + i, "basic_access")
        user.profile.main_character.corporation_name = corp
        user.profile.main_character.save()
        buyers.append(user)
    listings = [
        offer(team, name, location, Decimal(price))
        for name, location, price in [
            ("Svipul · DPS", "X-7OMU", "95000000.02"),
            ("Scimitar · Logistics", "X-7OMU", "235000000"),
            ("Kitsune · ECM", "X-7OMU", "45000000"),
            ("Devoter · Heavy tackle", "X-7OMU", "315000000"),
            ("Legion · Fleet tackle", "X-7OMU", "530000000"),
            ("Basilisk · Fleet logistics", "Jita IV – Moon 4", "248000000"),
            (
                "Svipul · Fleet reserve with extended cargo, refits and ammunition",
                "Jita IV – Moon 4",
                "97000000",
            ),
        ]
    ]
    descriptions = [
        "[Svipul, DPS]\nDamage Control II\nEMP S x1000",
        "Scimitar\t1\nDamage Control II\t1",
        "[Kitsune, ECM]\nDamage Control II",
        "[Devoter, Heavy tackle]\nDamage Control II\nEMP S x1000",
        "1 Legion\n16 Combat Scanner Probe I",
        "Contact the seeding team for available variants.",
        "[Svipul, Fleet reserve]\nDamage Control II\nEMP S x2000",
    ]
    for item, text in zip(listings, descriptions, strict=True):
        item.description = text
        item.save(update_fields=["description"])
    now = timezone.now()
    rows = []
    for i in range(66):
        item = listings[i % len(listings)]
        buyer = buyers[i % len(buyers)]
        rows.append(
            Order(
                team=team,
                listing=item,
                buyer=buyer,
                title=item.title,
                description=item.description,
                category=item.category,
                location=item.location,
                status=Status.OPEN,
                seller=seller if i == 65 else None,
                seller_name=seller.profile.main_character.character_name if i == 65 else "",
                recipient_id=buyer.profile.main_character.character_id,
                recipient_name="Hidden recipient",
                note="Private buyer note",
                quantity=(3, 1, 2, 1)[i % 4],
                unit_price=item.price,
                delivery_hours=120,
                due_at=now + timedelta(hours=i * 2 - 1),
                committed_at=now - timedelta(hours=121 - i * 2),
                withdraw_at=now + timedelta(hours=i * 2 + 47),
            )
        )
    return Order.objects.bulk_create(rows)


def test_team_page_sizes_and_totals_on_every_page(client, seller, team):
    rows = busy_queue(team, seller)
    client.force_login(seller)
    for params, count, start in [
        ({}, 50, 0),
        ({"page": 2}, 15, 50),
        ({"per_page": "20", "page": "3"}, 20, 40),
        ({"per_page": 100}, 65, 0),
        ({"per_page": "100000"}, 50, 0),
    ]:
        context = client.get(path("team", team.pk), params).context
        assert list(context["items"]) == rows[start : start + count]
        assert context["matched"]["total"] == sum(o.total for o in rows[:-1])
        assert context["claims"]["count"] == 65
        assert sum(b["units"] for b in context["breakdown"]) == context["matched"]["units"]


def test_multiple_listings_keep_filters_and_claim_all_matches_across_pages(client, seller, team):
    import re
    from html import unescape
    from urllib.parse import parse_qs, urlsplit

    rows = busy_queue(team, seller)
    a, b, c = (row.listing_id for row in rows[:3])
    ids = [a, b, c]
    client.force_login(seller)
    params = {"listing": ids, "per_page": 20, "location": "X-7OMU", "sort": "-amount"}
    response = client.get(path("team", team.pk), params)
    expected = {o for o in rows[:-1] if o.listing_id in ids}
    ctx = response.context
    assert len(ctx["items"]) == 20 and ctx["items"].has_next()
    assert {row["pk"] for row in ctx["breakdown"]} == set(ids)
    assert ctx["matched"]["total"] == ctx["claims"]["total"] == sum(o.total for o in expected)
    assert ctx["waiting"]["orders"] == 65
    assert ctx["claims"]["count"] == len(expected)
    assert ctx["filters"]["listings"] == set(ids)
    next_link = unescape(
        re.search(r'<a href="([^"]+)">Next</a>', response.content.decode()).group(1)
    )
    assert parse_qs(urlsplit(next_link).query)["listing"] == list(map(str, ids))
    second = client.get(path("team", team.pk) + next_link)
    assert set(ctx["items"]) | set(second.context["items"]) == expected
    client.post(
        path("bulk_claim", team.pk),
        {"action": "all", "scope": "all", "snapshot": ctx["claims"]["snapshot"]},
    )
    assert set(Order.objects.filter(seller=seller)) == expected | {rows[-1]}


def test_review_packed_order_ids_are_limited_to_reviewed_selection(
    client, seller, buyer, team, shared
):
    included = buy(buyer, shared)
    excluded = buy(buyer, shared)
    client.force_login(seller)
    snapshot = client.post(path("review_claim", team.pk), {"chosen": [key(included)]}).context[
        "snapshot"
    ]
    url = path("bulk_claim", team.pk)
    data = {"action": "selected", "snapshot": snapshot}
    assert (
        client.post(url, data | {"chosen_ids": f"{included.pk} {excluded.pk}"}).status_code == 403
    )
    assert client.post(url, data | {"chosen_ids": str(included.pk)}).url == path(
        "deliveries", team.pk
    )
    assert list(Order.objects.filter(seller=seller)) == [included]
