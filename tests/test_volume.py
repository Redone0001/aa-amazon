"""Packaged freight for the exact contents purchased by each buyer."""

from decimal import Decimal
from unittest.mock import patch

import pytest

from aamazon import volume
from aamazon.models import Category
from aamazon.templatetags.aamazon import m3

from .helpers import path
from .test_fulfillment import offer
from .test_queue import DEMO_TYPES, key
from .test_stock import buy


@pytest.mark.parametrize(
    "text",
    [
        "[Svipul, [Fleet] DPS]\r\nDamage Control II\r\n[Empty Rig slot]\n\nEMP S x1000",
        "Item\tQuantity\nSvipul\t1\nDamage Control II\t1\nEMP S\t1,000",
        "1 Svipul\n1x Damage Control II\n1,000 EMP S",
        "Svipul 1\nDamage Control II /offline\nEMP S × 500\nEMP S x500",
    ],
)
def test_eft_and_buy_all_give_the_same_shipment(text):
    amount = volume.estimate(volume.contents(text), DEMO_TYPES, Category.SHIP)
    assert amount == Decimal("5007.5")
    assert m3(amount) == "5,007.5 m³"
    assert volume.cubic_cm(amount) == "5007500000"


def test_charge_counts_and_numeric_item_names():
    types = DEMO_TYPES | {
        "navy cap booster 400": (Decimal(12), False),
        "navy cap booster": (Decimal(999), False),
        "small capacitor booster ii": (Decimal(5), False),
    }
    text = "Small Capacitor Booster II, Navy Cap Booster 400\nNavy Cap Booster 400 x3\nEMP S"
    value = volume.estimate(volume.contents(text), types, Category.MODULE)
    assert m3(value) == "53.0025 m³"
    assert volume.cubic_cm(value) == "53002500"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Ask about the fleet fit",
        "Damage Control II\nEMP S x10",
        "[Svipul, DPS]\nUnidentified cargo x5",
        "[Svipul, DPS]\nEMP S x0",
        "Svipul\nEMP S x-1",
        "Svipul\nEMP S x" + "1" * 8000,
    ],
)
def test_incomplete_or_invalid_ship_never_reports_partial_volume(text):
    value = volume.estimate(volume.contents(text), DEMO_TYPES, Category.SHIP)
    assert value is None
    assert m3(value) == "Unknown"
    assert volume.cubic_cm(value) is None


def test_aa_without_sde_still_supports_claims_and_services():
    with patch.object(volume.apps, "is_installed", return_value=False):
        assert volume.lookup({"Svipul"}) == {}
    assert volume.estimate([], {}, Category.SERVICE) == 0
    assert m3(0) == "0 m³"


def test_local_catalogue_uses_packaged_hulls_only_and_batches_names():
    with patch("aamazon.volume.apps") as apps:
        objects = apps.get_model.return_value.objects
        objects.filter.return_value.values_list.return_value = [
            ("Svipul", 5000.0, 47000.0, 6),
            ("Scimitar", None, 89000.0, 6),
            ("Damage Control II", None, 5.0, 7),
            ("EMP S", 0.0025, 0.0025, 8),
        ]
        result = volume.lookup({"Svipul", "Damage Control II", "EMP S", "Scimitar"})
        apps.get_model.assert_called_once_with("eve_sde", "ItemType")
        objects.filter.assert_called_once()
    assert result == {k: DEMO_TYPES[k] for k in ("svipul", "damage control ii", "emp s")}


@pytest.mark.django_db
def test_review_uses_order_snapshots_and_exposes_only_row_totals(client, team, seller, buyer):
    listing = offer(team)
    listing.description = "[Svipul, Original fit]\nEMP S x1"
    listing.save()
    first = buy(buyer, listing, 3)
    second = buy(buyer, listing)
    listing.description = "Scimitar\t1\nDamage Control II\t1"
    listing.save()
    third = buy(buyer, listing, 2)
    unknown = buy(buyer, offer(team, "Manual fitting"))
    client.force_login(seller)
    with patch("aamazon.volume.lookup", return_value=DEMO_TYPES) as lookup:
        client.get(path("team", team.pk))
        lookup.assert_not_called()
        response = client.post(
            path("review_claim", team.pk),
            {"chosen": [key(first), key(unknown)], "off_page": f"{key(second)} {key(third)}"},
        )
        lookup.assert_called_once()
    ctx = response.context
    assert ctx["unknown_volume"]
    assert [row.packed_volume for row in ctx["items"]] == [
        Decimal("15000.0075"),
        Decimal("5000.0025"),
        Decimal(20010),
        None,
    ]
    assert ctx["claim_index"][key(first)][2] == "15000007500"
    assert ctx["claim_index"][key(unknown)][2] is None
    pickups = {group["title"]: group for group in ctx["pickups"]}
    assert pickups["DPS Svipul"]["units"] == 6
    assert [v["units"] for v in pickups["DPS Svipul"]["variants"]] == [4, 2]
    assert pickups["Manual fitting"]["units"] == 1
    assert b"Version 1" in response.content and b"Version 2" in response.content
    assert "15,000.0075 m³" in response.content.decode()
    assert b"Unknown" in response.content
    assert b"Original fit" not in response.content and b"Damage Control II" not in response.content
