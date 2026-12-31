from decimal import Decimal
from unittest.mock import patch

import pytest
from django.apps import apps
from django.urls import reverse

from aamazon import orders
from aamazon.embeds import Notice, message_payload
from aamazon.models import DiscordDelivery, MarketSettings

from .helpers import path


def test_discord_off_by_default(order, buyer, django_capture_on_commit_callbacks):
    assert not DiscordDelivery.objects.exists()
    with (
        patch("aamazon.tasks.deliver_discord.delay") as publish,
        django_capture_on_commit_callbacks(execute=True),
    ):
        orders.change_order(buyer, order.pk, order.revision, "confirm")
    publish.assert_not_called()
    assert not DiscordDelivery.objects.exists()


def test_no_multiverse_no_select_or_worker(admin_client, order, buyer):
    if apps.is_installed("aadiscordmultiverse"):
        pytest.skip("Only applies when Multiverse is absent")
    response = admin_client.get(reverse("admin:aamazon_marketsettings_change"))
    assert b"discord_guild_id" not in response.content
    MarketSettings.objects.update(discord_guild_id=1234)
    orders.change_order(buyer, order.pk, order.revision, "confirm")
    assert not DiscordDelivery.objects.exists()


def test_embed_plain_values_and_button(order, settings):
    settings.SITE_URL = "https://auth.example.test/"
    event = order.events.get()
    event.order.title = "[fake](https://example.test/) **text** @everyone <@123>\n\u202e"
    event.order.location = "Jita | \u0060**\u0060"
    event.order.note = "SENSITIVE"
    payload = message_payload(event, Notice.PLACED, buyer=False)
    assert payload["allowed_mentions"] == {"parse": []}
    embed = payload["embeds"][0]
    assert embed["url"] == "https://auth.example.test" + path("order", order.pk)
    assert payload["components"][0]["components"] == [
        {"label": "View order", "style": 5, "type": 2, "url": embed["url"]}
    ]
    assert "https://example" not in embed["description"]
    assert "**text**" not in embed["description"]
    assert "<@123>" not in embed["description"]
    assert "\u202e" not in embed["description"]
    assert "SENSITIVE" not in str(payload)
    assert "Fitted for logistics" not in str(payload)
    assert "× 2" in embed["description"]
    assert "250 M ISK" in str(embed)
    assert embed["fields"][1]["value"] == "```\n250000000\n```"
    assert "250,000,000 ISK" in str(message_payload(event, Notice.PLACED, buyer=True))
    assert order.reference in str(embed)
    assert f"<t:{int(order.due_at.timestamp())}:R>" in str(embed)


@pytest.mark.parametrize("kind", [Notice.PLACED, Notice.QUOTED, Notice.ACCEPTED, Notice.REOPENED])
def test_seller_receives_three_independent_contract_values(order, kind):
    event = order.events.get()
    event.order.recipient_name = "Iris O'Vale"
    event.order.unit_price = Decimal("125000000.05")
    if kind in (Notice.QUOTED, Notice.ACCEPTED):
        event.order.category = "import"
    if kind == Notice.QUOTED:
        event.order.status = "quoted"
    seller = message_payload(event, kind, buyer=False)["embeds"][0]
    fields = seller["fields"]
    assert [f["value"] for f in fields if f["value"].startswith("```")] == [
        "```\nIris O'Vale\n```",
        "```\n250000000.10\n```",
        f"```\n{order.reference}\n```",
    ]
    assert all(not f["inline"] for f in fields[:3])
    assert "```" not in str(message_payload(event, kind, buyer=True))


def test_code_block_does_not_allow_markdown_injection(order):
    event = order.events.get()
    event.order.recipient_name = "Eve\n``` @everyone"
    payload = message_payload(event, Notice.PLACED, buyer=False)
    assert "```" not in payload["embeds"][0]["fields"][0]["value"]
    assert payload["allowed_mentions"] == {"parse": []}


@pytest.mark.parametrize(
    "base", [None, "", "javascript:alert(1)", "https://me:secret@example.test"]
)
def test_missing_or_invalid_site_url_omits_links(order, settings, base):
    settings.SITE_URL = base
    payload = message_payload(order.events.get(), Notice.PLACED, buyer=True)
    assert "components" not in payload
    assert "url" not in payload["embeds"][0]
