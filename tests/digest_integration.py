"""Use --ds=tests.settings_discord. Exercise the real queue and Multiverse with mocked HTTP."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from aadiscordmultiverse.models import MultiDiscordUser
from django.utils import timezone

from aamazon import digests, discord, orders, tasks
from aamazon.models import (
    DiscordDelivery,
    ImporterRegistration,
    MarketSettings,
    NotificationPreference,
)

from . import multiverse_integration as integration
from .helpers import path
from .multiverse_integration import BUYER, SELLER, checkout, reply
from .test_preferences import checked, data

guild = integration.guild
State = DiscordDelivery.State


@pytest.fixture(autouse=True)
def offline():
    with (
        patch("requests.post", return_value=reply(id="444")) as post,
        patch.object(tasks.deliver_discord, "delay") as delay,
    ):
        yield post, delay


@pytest.fixture
def clock(guild):
    now = (timezone.now() + timedelta(days=2)).replace(hour=8, minute=5, second=0, microsecond=0)
    with patch("django.utils.timezone.now", return_value=now) as frozen:
        yield frozen


def update(client, user, **fields):
    client.force_login(user)
    page = client.get(path("notifications"))
    form = data(page, *checked(page))
    return client.post(
        path("notifications"), form | {"discord-" + key: v for key, v in fields.items()}
    )


def pending(user):
    return DiscordDelivery.objects.filter(user=user, state=State.PENDING).order_by("pk")


def test_shopping_seeder_gets_purchase_and_teammate_gets_invite(
    clock, offline, shared, seller, seeder, guild
):
    integration.link(guild, seeder, 500000000000000005)
    orders.place_order(seller, checkout(seller), shared)
    buyer_update = pending(seller).get()
    invitation = pending(seeder).get()
    clock.return_value += timedelta(minutes=30)
    tasks.deliver_discord(buyer_update.pk)
    tasks.deliver_discord(invitation.pk)
    post, _ = offline
    buyer_message, team_message = [c.kwargs["json"] for c in post.call_args_list[1::2]]
    assert "Purchases" in str(buyer_message) and "Team queue" not in str(buyer_message)
    assert "Team queue" in str(team_message) and "Purchases" not in str(team_message)


def test_summary_filters_old_buyer_handoffs_but_keeps_teammate_invites(
    clock, offline, shared, team, seller, seeder, buyer, guild
):
    integration.link(guild, seeder, 500000000000000005)
    NotificationPreference.objects.create(
        user=buyer, overrides={"discord_buyer_CLAIMED": True, "discord_buyer_RETURNED": True}
    )
    order = orders.place_order(buyer, checkout(buyer), shared)
    placed = pending(buyer).get()
    assigned = orders.claim_order(seller, team.pk, order.pk, order.revision)
    claim = assigned.events.first()
    released = orders.change_order(seller, order.pk, assigned.revision, "return_to_team")
    assert pending(buyer).get() == placed
    for event, kind in [(claim, "CLAIMED"), (released.events.first(), "RETURNED")]:
        DiscordDelivery.objects.create(
            user=buyer,
            event=event,
            guild_id=placed.guild_id,
            kind=kind,
            payload={},
            digest_at=placed.digest_at,
            next_attempt_at=placed.next_attempt_at,
        )
    invitation = pending(seeder).get()
    assert invitation.kind == "RETURNED"
    clock.return_value += timedelta(minutes=30)
    tasks.deliver_discord(placed.pk)
    tasks.deliver_discord(invitation.pk)
    post, _ = offline
    purchase, handoff = [c.kwargs["json"] for c in post.call_args_list[1::2]]
    assert "Team order placed" in str(purchase)
    assert "Team order claimed" not in str(purchase) and "returned" not in str(purchase).lower()
    assert DiscordDelivery.objects.filter(user=buyer, state=State.SKIPPED).count() == 2
    assert "Team queue" in str(handoff) and "To claim" in str(handoff)


def test_default_summary_per_user_and_order(
    client, buyer, seller, listing, clock, offline, django_capture_on_commit_callbacks
):
    post, delay = offline
    with (
        patch("aamazon.orders.notify.info") as native,
        django_capture_on_commit_callbacks(execute=True),
    ):
        sale = orders.place_order(buyer, checkout(buyer), listing)
        orders.change_order(seller, sale.pk, 1, "request_confirmation")
        orders.place_order(buyer, checkout(buyer), listing)
    assert native.called
    delay.assert_not_called()
    assert pending(buyer).count() == pending(seller).count() == 3
    assert pending(buyer).first().digest_at == clock.return_value.replace(minute=30)
    assert not discord.ready_deliveries().exists()
    tasks.dispatch_pending_discord()
    delay.assert_not_called()
    tasks.deliver_discord(pending(buyer).first().pk)
    post.assert_not_called()
    clock.return_value = clock.return_value.replace(minute=30)
    tasks.dispatch_pending_discord()
    assert delay.call_count == 2
    for job in delay.call_args_list:
        tasks.deliver_discord(*job.args)
        tasks.deliver_discord(*job.args)
    assert post.call_count == 4
    contacts = {c.kwargs["json"]["recipient_id"] for c in post.call_args_list[::2]}
    assert contacts == {str(BUYER), str(SELLER)}
    for c in post.call_args_list[1::2]:
        body = c.kwargs["json"]
        assert body["allowed_mentions"] == {"parse": []} and body["enforce_nonce"]
        assert body["nonce"].startswith("aams-")
        embed = body["embeds"][0]
        assert "3 updates" in embed["description"] and len(embed["fields"]) == 1
        assert embed["fields"][0]["name"] in ("Purchases · 2", "Sales · 2")
        assert "Scimitar" in str(body) and "secret" not in str(body)
        assert "/aamazon/orders/" in str(body)
    assert DiscordDelivery.objects.filter(state=State.SENT, payload={}).count() == 6
    tasks.dispatch_pending_discord()
    assert delay.call_count == 2


def test_schedule_edit_regroups_and_immediate_is_personal(
    client, buyer, seller, listing, clock, offline, django_capture_on_commit_callbacks
):
    post, delay = offline
    assert update(client, seller, mode="immediate").status_code == 302
    with django_capture_on_commit_callbacks(execute=True):
        orders.place_order(buyer, checkout(buyer), listing)
    dm = pending(seller).get()
    delay.assert_called_once_with(dm.pk)
    tasks.deliver_discord(dm.pk)
    assert post.call_args.kwargs["json"]["nonce"] == f"aam-{dm.pk}"
    assert update(client, buyer, mode="daily", times="19:30, 07:15, 19:30").status_code == 302
    assert NotificationPreference.objects.get(user=buyer).discord_schedule == {
        "mode": "daily",
        "times": ["07:15", "19:30"],
    }
    assert pending(buyer).get().digest_at == clock.return_value.replace(hour=19, minute=30)
    assert (
        update(client, buyer, mode="window", minutes=20, start="21:00", end="03:00").status_code
        == 302
    )
    assert pending(buyer).get().digest_at == clock.return_value.replace(hour=21, minute=0)
    invalid = update(client, buyer, mode="interval", minutes=-5)
    assert invalid.status_code == 200 and invalid.context["timing"].errors
    assert NotificationPreference.objects.get(user=buyer).discord_schedule["mode"] == "window"
    assert update(client, buyer, mode="immediate").status_code == 302
    tasks.deliver_discord(pending(buyer).get().pk)
    assert "Discord summary" in str(post.call_args.kwargs["json"])


def test_quiet_hours_and_missed_slots_merge(client, buyer, seller, listing, clock, offline):
    post, _ = offline
    update(client, buyer, mode="window", minutes=20, start="08:00", end="09:00")
    orders.place_order(buyer, checkout(buyer), listing)
    clock.return_value = clock.return_value.replace(minute=25)
    orders.place_order(buyer, checkout(buyer), listing)
    clock.return_value = clock.return_value.replace(hour=9)
    first = pending(buyer).first()
    tasks.deliver_discord(first.pk)
    post.assert_not_called()
    first.refresh_from_db()
    assert first.attempts == 0 and first.next_attempt_at == clock.return_value.replace(
        hour=8, minute=0
    ) + timedelta(days=1)
    orders.place_order(buyer, checkout(buyer), listing)
    clock.return_value = first.next_attempt_at
    tasks.deliver_discord(first.pk)
    assert post.call_count == 2 and "3 updates" in str(post.call_args.kwargs["json"])
    assert not pending(buyer).exists()


def test_stale_mute_and_activation_skip_without_empty_dm(
    client, buyer, seller, listing, clock, offline
):
    sale = orders.place_order(buyer, checkout(buyer), listing)
    ids = list(DiscordDelivery.objects.values_list("pk", flat=True))
    client.force_login(buyer)
    page = client.get(path("notifications"))
    client.post(path("notifications"), data(page, *(checked(page) - {"discord_buyer_PLACED"})))
    clock.return_value += timedelta(hours=1)
    MultiDiscordUser.objects.filter(user=seller).update(activated=clock.return_value)
    for pk in ids:
        tasks.deliver_discord(pk)
    offline[0].assert_not_called()
    assert DiscordDelivery.objects.filter(event__order=sale, state=State.SKIPPED).count() == 2


def test_live_team_and_import_invitation_checks(
    clock, buyer, seller, seeder, importer, shared, team, offline
):
    ImporterRegistration.objects.create(user=importer)
    orders.place_order(buyer, checkout(buyer), shared)
    orders.place_order(buyer, checkout(buyer))
    missing = pending(importer).get()
    team.group.user_set.remove(seller)
    ImporterRegistration.objects.filter(user=importer).delete()
    clock.return_value += timedelta(hours=1)
    for pk in [missing.pk, pending(seller).get().pk]:
        tasks.deliver_discord(pk)
        assert DiscordDelivery.objects.get(pk=pk).state == State.SKIPPED
    offline[0].assert_not_called()


def test_rate_limit_retries_one_batch_with_stable_nonce(clock, buyer, listing, offline):
    post, _ = offline
    orders.place_order(buyer, checkout(buyer), listing)
    orders.place_order(buyer, checkout(buyer), listing)
    clock.return_value += timedelta(minutes=25)
    first, second = pending(buyer)
    post.side_effect = [reply(id="444"), reply(429, retry_after=80), reply(id="444"), reply()]
    tasks.deliver_discord(first.pk)
    original = post.call_args.kwargs["json"]
    assert (
        pending(buyer)
        .filter(next_attempt_at=clock.return_value + timedelta(seconds=80), attempts=1)
        .count()
        == 2
    )
    orders.place_order(buyer, checkout(buyer), listing)
    tasks.deliver_discord(second.pk)
    assert post.call_count == 2
    clock.return_value += timedelta(seconds=81)
    tasks.deliver_discord(second.pk)
    retried = post.call_args.kwargs["json"]
    assert original["nonce"] == retried["nonce"]
    assert original["embeds"][0]["fields"] == retried["embeds"][0]["fields"]
    assert pending(buyer).get().attempts == 0


def test_lease_recovery_and_revocation(clock, buyer, listing, offline):
    for _ in range(3):
        orders.place_order(buyer, checkout(buyer), listing)
    clock.return_value += timedelta(hours=1)
    first, second, third = pending(buyer)
    assert digests.claim(first.pk) == (first.pk, 1)
    assert digests.claim(second.pk) is None
    clock.return_value += timedelta(minutes=4)
    cfg = MarketSettings.get_solo()
    cfg.discord_guild_id = None
    cfg.save()
    tasks.deliver_discord(third.pk)
    assert DiscordDelivery.objects.filter(user=buyer, state=State.SKIPPED, attempts=2).count() == 3
    offline[0].assert_not_called()


def test_large_team_batch_bounded_private_and_only_one_dm(
    clock, seller, buyer, team, shared, offline
):
    post, delay = offline
    shared.stock = None
    shared.save()
    for index in range(105):
        shared.title = f"@everyone [x](https://example.test) {index} " + "🚀" * 50
        shared.save()
        orders.place_order(buyer, checkout(buyer), shared)
    clock.return_value += timedelta(minutes=30)
    tasks.dispatch_pending_discord()
    assert delay.call_count == 3  # One job per recipient, the buyer and two team members.
    tasks.deliver_discord(pending(seller).first().pk)
    assert post.call_count == 2
    body = post.call_args.kwargs["json"]
    assert body["allowed_mentions"] == {"parse": []}
    assert "secret" not in str(body) and "Buyer Pilot" not in str(body)
    field = body["embeds"][0]["fields"][0]
    assert field["name"] == "Team seeding · 105"
    assert len(field["value"].encode("utf-16-le")) <= 2048 and "more" in field["value"]
    assert "https://example.test" not in field["value"]
    assert body["components"][0]["components"][0]["url"].endswith(path("team", team.pk))
    assert not pending(seller).exists()


def test_summary_includes_restock_and_order_but_drops_unavailable(clock, buyer, listing, offline):
    post, _ = offline
    orders.place_order(buyer, checkout(buyer), listing)
    discord.queue_restock(listing, [buyer])
    assert pending(buyer).count() == 2
    clock.return_value += timedelta(minutes=30)
    tasks.deliver_discord(pending(buyer).first().pk)
    body = post.call_args.kwargs["json"]
    assert len(body["embeds"][0]["fields"]) == len(body["components"][0]["components"]) == 2
    assert "Back in stock" in str(body) and "View listing" in str(body)
    discord.queue_restock(listing, [buyer])
    listing.active = False
    listing.save()
    clock.return_value += timedelta(minutes=30)
    tasks.deliver_discord(pending(buyer).get().pk)
    assert post.call_count == 2


def test_rescheduled_retry_waits_for_window(client, buyer, listing, clock, offline):
    post, _ = offline
    update(client, buyer, mode="immediate")
    orders.place_order(buyer, checkout(buyer), listing)
    dm = pending(buyer).get()
    post.side_effect = [reply(id="444"), reply(429, retry_after=60)]
    tasks.deliver_discord(dm.pk)
    update(client, buyer, mode="window", minutes=15, start="17:00", end="20:00")
    clock.return_value += timedelta(minutes=5)
    tasks.deliver_discord(dm.pk)
    dm.refresh_from_db()
    assert post.call_count == 2
    assert dm.attempts == 1 and dm.next_attempt_at == clock.return_value.replace(hour=17, minute=0)


def test_empty_summary_and_failed_access_stay_private(clock, buyer, listing, offline):
    post, delay = offline
    tasks.dispatch_pending_discord()
    delay.assert_not_called()
    orders.place_order(buyer, checkout(buyer), listing)
    buyer.user_permissions.clear()
    clock.return_value += timedelta(minutes=30)
    tasks.deliver_discord(pending(buyer).get().pk)
    assert not pending(buyer).exists()
    post.assert_not_called()


def test_fallback_cart_summary_and_revocation(guild, buyer, seller, clock, offline, listing):
    from aamazon import cart
    from aamazon.models import DiscordRecipient

    from .test_cart import post_data

    MultiDiscordUser.objects.filter(user=seller).delete()
    recipient = DiscordRecipient.objects.create(user=seller, guild_id=integration.GUILD, uid=SELLER)
    cart.add(buyer, listing)
    cart.add(buyer, listing, quantity=2)
    cart.submit(buyer, post_data(cart.review(buyer)))
    assert pending(seller).count() == 2
    clock.return_value += timedelta(minutes=30)
    tasks.deliver_discord(pending(seller).first().pk)
    post, _ = offline
    assert post.call_count == 2 and post.call_args_list[0].kwargs["json"]["recipient_id"] == str(
        SELLER
    )
    assert "Sales · 2" in str(post.call_args.kwargs["json"])
    orders.place_order(buyer, checkout(buyer), listing)
    recipient.delete()
    clock.return_value += timedelta(minutes=30)
    tasks.deliver_discord(pending(seller).first().pk)
    assert post.call_count == 2
