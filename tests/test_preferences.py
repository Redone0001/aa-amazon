from unittest.mock import patch

import pytest
from allianceauth.notifications.models import Notification
from django.test import Client

from aamazon import orders, preferences
from aamazon.embeds import Notice
from aamazon.models import (
    ImporterRegistration,
    NotificationPreference,
    Order,
    StockWatch,
)

from .helpers import path, pilot
from .test_market import request_import
from .test_stock import buy

pytestmark = pytest.mark.django_db


def data(page, *enabled):
    return {"scope": page.context["scope"], "action": "save", "enabled": list(enabled)}


def checked(page):
    return {
        column["key"]
        for group in page.context["groups"]
        for row in group["rows"]
        for column in row["columns"]
        if column["on"] and not column["disabled"]
    }


def test_defaults_cover_all_notifications_and_roles():
    for channel in ("aa", "discord"):
        for notice in Notice:
            for role in ("buyer", "seller"):
                key = f"{channel}_{role}_{notice.name}"
                if role == "buyer" and notice in (Notice.CLAIMED, Notice.RETURNED):
                    assert key not in preferences.DEFAULTS
                    assert not preferences.enabled({key: True}, channel, notice.name, buyer=True)
                    continue
                assert key in preferences.DEFAULTS
                if channel == "discord":
                    assert preferences.DEFAULTS[key]
        assert preferences.DEFAULTS[channel + "_buyer_RESTOCK"]
    assert len(preferences.DEFAULTS) == 66
    assert {
        key for key, on in preferences.DEFAULTS.items() if on and key.startswith("aa_buyer")
    } == {
        "aa_buyer_DECLINED",
        "aa_buyer_ADJUSTED",
        "aa_buyer_QUOTED",
        "aa_buyer_RETRACTED",
        "aa_buyer_CONTRACT",
        "aa_buyer_COMPLETED",
        "aa_buyer_REOPENED",
        "aa_buyer_CONFIRMATION",
        "aa_buyer_RESTOCK",
    }
    assert {
        key for key, on in preferences.DEFAULTS.items() if on and key.startswith("aa_seller")
    } == {
        "aa_seller_PLACED",
        "aa_seller_TEAM_ORDER",
        "aa_seller_RETURNED",
        "aa_seller_REQUESTED",
        "aa_seller_ACCEPTED",
        "aa_seller_ADJUSTED",
        "aa_seller_QUOTE_DECLINED",
        "aa_seller_CONTRACT",
        "aa_seller_COMPLETED",
        "aa_seller_REOPENED",
        "aa_seller_CONFIRMED",
        "aa_seller_WITHDRAWN",
    }


def test_access_and_forged_settings(client, buyer, seller):
    url = path("notifications")
    assert client.get(url).status_code == 302
    client.force_login(pilot("Visitor", 710))
    assert client.get(url).status_code == 403
    client.force_login(buyer)
    page = client.get(url)
    assert b"Notification preferences" in page.content
    assert b"Discord DMs are off" in page.content
    assert b"buyer_PLACED" in page.content and b"seller_PLACED" not in page.content
    assert not NotificationPreference.objects.exists()
    assert client.put(url).status_code == 405
    for value in ("aa_seller_PLACED", "aa_buyer_invalid", "discord_buyer_PLACED"):
        assert client.post(url, data(page, value)).status_code == 403
    protected = Client(enforce_csrf_checks=True)
    protected.force_login(buyer)
    assert protected.post(url, data(page)).status_code == 403
    with patch("allianceauth.impersonate.decorators.is_impersonating", return_value=True):
        assert client.post(url, data(page)).url != url
    assert not NotificationPreference.objects.exists()
    assert client.post(url, data(page, "aa_buyer_PLACED") | {"user": seller.pk}).url == url
    assert NotificationPreference.objects.get().user == buyer
    assert checked(client.get(url)) == {"aa_buyer_PLACED"}
    assert b"Settings changed" in client.post(url, data(page), follow=True).content
    assert checked(client.get(url)) == {"aa_buyer_PLACED"}
    client.force_login(seller)
    assert "aa_seller_PLACED" in checked(client.get(url))
    assert client.post(url, data(page)).url == url
    assert not NotificationPreference.objects.filter(user=seller).exists()


def test_assignment_alerts_cannot_be_enabled_by_buyers(client, buyer):
    retired = {
        f"{channel}_buyer_{event}": True
        for channel in ("aa", "discord")
        for event in ("CLAIMED", "RETURNED")
    }
    NotificationPreference.objects.create(user=buyer, overrides=retired)
    client.force_login(buyer)
    url = path("notifications")
    page = client.get(url)
    assert b"buyer_CLAIMED" not in page.content
    assert b"buyer_RETURNED" not in page.content
    assert b"buyer_CONTRACT" in page.content and b"buyer_ADJUSTED" in page.content
    for key in retired:
        assert client.post(url, data(page, *checked(page), key)).status_code == 403


def test_team_member_buying_receives_no_assignment_alerts(
    seller, seeder, shared, team, django_capture_on_commit_callbacks
):
    other = pilot("Other seeder", 827712, "basic_access", "sell")
    team.group.user_set.add(other)
    NotificationPreference.objects.create(
        user=seller, overrides={"aa_buyer_CLAIMED": True, "aa_buyer_RETURNED": True}
    )
    row = buy(seller, shared)
    with django_capture_on_commit_callbacks(execute=True):
        (assigned,) = orders.claim_orders(seeder, team.pk, {row.pk: row.revision})
        returned = orders.change_order(seeder, row.pk, assigned.revision, "return_to_team")
    assert not Notification.objects.filter(user=seller).exists()
    assert path("team", team.pk) in Notification.objects.get(user=other).message
    assert returned.needs_seeder
    assert list(row.events.values_list("message", flat=True)[:2]) == [
        "Order returned to the team for another seeder to claim.",
        "Order claimed for delivery.",
    ]


def test_restore_and_hidden_fields_preserved(client, buyer):
    url = path("notifications")
    hidden = {"discord_buyer_PLACED": False, "aa_seller_PLACED": False}
    NotificationPreference.objects.create(user=buyer, overrides=hidden)
    client.force_login(buyer)
    initial = client.get(url)
    client.post(url, data(initial))
    muted = client.get(url)
    assert not checked(muted)
    client.post(url, data(muted, *checked(initial)))
    assert NotificationPreference.objects.get().overrides == hidden


def test_native_channels_and_order_history(
    client, listing, seller, buyer, django_capture_on_commit_callbacks
):
    url = path("notifications")
    client.force_login(seller)
    page = client.get(url)
    client.post(url, data(page, "aa_seller_DECLINED"))
    client.force_login(buyer)
    page = client.get(url)
    client.post(url, data(page, "aa_buyer_PLACED"))
    with django_capture_on_commit_callbacks(execute=True):
        order = buy(buyer, listing)
        assert not Notification.objects.exists()
    assert Notification.objects.get().user == buyer
    with django_capture_on_commit_callbacks(execute=True):
        orders.change_order(seller, order.pk, order.revision, "decline")
    assert Notification.objects.get(user=seller).message.startswith("Seller declined")
    assert Notification.objects.filter(user=buyer).count() == 1
    assert order.events.count() == 2


def test_import_and_stock_muting_keeps_subscriptions_separate(
    client, listing, importer, buyer, django_capture_on_commit_callbacks
):
    url = path("notifications")
    client.force_login(importer)
    page = client.get(url)
    assert "aa_seller_REQUESTED" in checked(page)
    client.post(url, data(page, *checked(page)))
    assert not ImporterRegistration.objects.exists()
    ImporterRegistration.objects.create(user=importer)
    StockWatch.objects.create(user=importer, listing=listing)
    page = client.get(url)
    client.post(url, data(page))
    assert ImporterRegistration.objects.exists() and StockWatch.objects.exists()
    with django_capture_on_commit_callbacks(execute=True):
        request_import(client, buyer, "Tritanium 5")
        orders.stock_changed(listing)
    assert not Notification.objects.filter(user=importer).exists()
    assert not StockWatch.objects.exists()
    assert Order.objects.get().seller_id is None


def test_manage_only_own_watches(client, buyer, listing, importer):
    listing.stock = 0
    listing.save()
    for user in [buyer, importer]:
        StockWatch.objects.create(listing=listing, user=user)
    client.force_login(buyer)
    page = client.get(path("notifications"))
    assert b"Watched listings (1)" in page.content and listing.title.encode() in page.content
    assert client.post(
        path("watch_stock", listing.pk), {"action": "unwatch", "source": "notifications"}
    ).url == path("notifications")
    assert StockWatch.objects.get().user == importer
