import pytest
from django.contrib.auth.models import Group
from django.core.cache import cache

from aamazon import orders
from aamazon.models import Listing, SeedingTeam, order_reference

from .helpers import pilot


@pytest.fixture(autouse=True)
def clear_cache():
    cache.clear()


@pytest.fixture
def seller(db):
    return pilot("Sale Pilot", 99000001, "basic_access", "sell")


@pytest.fixture
def buyer(db):
    return pilot("Buyer Pilot", 99000002, "basic_access")


@pytest.fixture
def importer(db):
    return pilot("Import Pilot", 99000003, "basic_access", "import_goods")


@pytest.fixture
def listing(seller):
    return Listing.objects.create(
        seller=seller,
        title="Scimitar",
        category="ship",
        location="Jita",
        description="Fitted for logistics",
        price=125000000,
        delivery_hours=6,
    )


@pytest.fixture
def seeder(db):
    return pilot("Relay Pilot", 99000004, "basic_access", "sell")


@pytest.fixture
def team(seller, seeder):
    group = Group.objects.create(name="Private group")
    group.user_set.add(seller, seeder)
    return SeedingTeam.objects.create(name="Aurora Logistics", group=group)


@pytest.fixture
def shared(team, listing):
    listing.team = team
    listing.seller = None
    listing.stock = 5
    listing.save()
    return listing


@pytest.fixture
def order(listing, buyer):
    return orders.place_order(
        buyer,
        {
            "recipient": buyer.profile.main_character,
            "ticket": order_reference(),
            "quantity": 2,
            "note": "",
        },
        listing,
    )
