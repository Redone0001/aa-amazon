"""Private order updates via the site's Discord Multiverse bot."""

import logging
from datetime import timedelta
from math import ceil

from allianceauth import __url__ as auth_url
from django.apps import apps
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from . import __version__, preferences, schedules, teams
from .embeds import Notice, message_payload, restock_payload
from .models import (
    DiscordDelivery,
    DiscordRecipient,
    ImporterRegistration,
    MarketSettings,
    NotificationPreference,
    Status,
)

logger = logging.getLogger(__name__)
State = DiscordDelivery.State
MAX_ATTEMPTS = 5


def delivery_times(user_ids):
    now = timezone.now()
    custom = dict(
        NotificationPreference.objects.filter(user_id__in=user_ids).values_list(
            "user_id", "discord_schedule"
        )
    )
    return {
        user_id: schedules.next_slot(custom.get(user_id) or schedules.DEFAULT, now)
        for user_id in user_ids
    }


def queue_event(event, kind, *, recipient_ids=None, choices=None):
    """Snapshot each participant's view inside the order transaction. Publish only IDs."""
    if not apps.is_installed("aadiscordmultiverse"):
        return
    try:
        # A local notification error must not roll back a purchase or an ESI update.
        with transaction.atomic():
            _enqueue(event, kind, recipient_ids, choices)
    except Exception as exc:
        logger.error("Could not queue Discord for event %s (%s)", event.pk, type(exc).__name__)


def _enqueue(event, kind, recipient_ids, choices):
    guild_id = MarketSettings.get_solo().discord_guild_id
    if not guild_id:
        return

    from .tasks import deliver_discord

    order = event.order
    if recipient_ids is None:
        recipient_ids = (order.buyer_id, order.seller_id)
    if choices is None:
        choices = preferences.choices_for(recipient_ids)
    due = delivery_times(recipient_ids)
    payloads = {}
    for user_id in recipient_ids:
        if user_id is None or not preferences.discord_enabled(
            choices.get(user_id, {}), kind.name, user_id, order.buyer_id
        ):
            continue
        buyer = user_id == order.buyer_id
        slot = due[user_id]
        if slot is None and buyer not in payloads:
            payloads[buyer] = message_payload(event, kind, buyer=buyer)
        delivery, created = DiscordDelivery.objects.get_or_create(
            event=event,
            user_id=user_id,
            defaults={
                "guild_id": guild_id,
                "kind": kind.name,
                "payload": {} if slot else payloads[buyer],
                "digest_at": slot,
                "next_attempt_at": slot or timezone.now(),
            },
        )
        if created and slot is None:
            transaction.on_commit(lambda pk=delivery.pk: deliver_discord.delay(pk), robust=True)


def supersede_terms(event):
    """Keep waiting team invitations, but retire obsolete amounts and instructions."""
    order = event.order
    pending = DiscordDelivery.objects.filter(event__order=order, state=State.PENDING)
    if order.needs_seeder:
        # Digests read the live amount. Immediate retries have a frozen embed.
        invites = pending.filter(
            kind__in=[Notice.TEAM_ORDER.name, Notice.RETURNED.name], digest_at=None
        ).exclude(user_id=order.buyer_id)
        for invite in invites.select_related("event"):
            invite.event.order = order
            invites.filter(pk=invite.pk).update(
                payload=message_payload(invite.event, Notice[invite.kind], buyer=False)
            )
    pending.filter(
        Q(kind__in=[Notice.CLAIMED.name, Notice.REOPENED.name, Notice.ADJUSTED.name])
        | Q(user_id=order.buyer_id, kind__in=[Notice.TEAM_ORDER.name, Notice.RETURNED.name])
    ).update(state=State.SKIPPED, payload={}, next_attempt_at=None, detail="Team order updated")


def queue_restock(listing, users):
    """Use the same durable queue without creating an order for a stock alert."""
    if not apps.is_installed("aadiscordmultiverse") or not users:
        return
    from .tasks import deliver_discord

    try:
        with transaction.atomic():
            guild_id = MarketSettings.get_solo().discord_guild_id
            if not guild_id:
                return
            when = timezone.now()
            due = delivery_times([user.pk for user in users])
            payload = restock_payload(listing, when)
            for user in users:
                slot = due[user.pk]
                delivery = DiscordDelivery.objects.create(
                    user=user,
                    restock=listing,
                    restocked_at=when,
                    guild_id=guild_id,
                    kind="RESTOCK",
                    digest_at=slot,
                    next_attempt_at=slot or when,
                    payload={} if slot else payload,
                )
                if slot is None:
                    transaction.on_commit(
                        lambda pk=delivery.pk: deliver_discord.delay(pk), robust=True
                    )
    except Exception as exc:
        logger.error(
            "Could not queue stock alert for listing %s (%s)", listing.pk, type(exc).__name__
        )


def ready_deliveries():
    """Keep messages in event order without filling the recovery batch with blocked rows."""
    earlier = DiscordDelivery.objects.filter(
        user_id=OuterRef("user_id"),
        event__order_id=OuterRef("event__order_id"),
        event_id__lt=OuterRef("event_id"),
        digest_at=None,
        state=State.PENDING,
    )
    return DiscordDelivery.objects.filter(
        ~Exists(earlier), digest_at=None, state=State.PENDING, next_attempt_at__lte=timezone.now()
    )


@transaction.atomic
def claim(pk):
    """A short lease prevents duplicate workers without holding locks during HTTP."""
    # Lock only the delivery row. A restock has no related order to lock.
    delivery = (
        DiscordDelivery.objects.select_for_update()
        .filter(pk=pk, state=State.PENDING, digest_at=None, next_attempt_at__lte=timezone.now())
        .first()
    )
    if delivery is None or (delivery.event_id and not ready_deliveries().filter(pk=pk).exists()):
        return None
    delivery.next_attempt_at = timezone.now() + timedelta(minutes=2)
    delivery.attempts += 1
    delivery.save(update_fields=["attempts", "next_attempt_at"])
    return delivery


def fallback_allowed(user, guild_id, uid):
    """Keep exceptions local to AAmazon. Never override a Multiverse registration."""
    from aadiscordmultiverse.models import MultiDiscordUser

    return (
        uid > 0
        and not MultiDiscordUser.objects.filter(guild_id=guild_id, user=user).exists()
        and not MultiDiscordUser.objects.filter(uid=uid).exclude(user=user).exists()
    )


def linked_account(user, guild_id):
    """Resolve the same unambiguous activated account for delivery and settings status."""
    if not apps.is_installed("aadiscordmultiverse"):
        return None
    from aadiscordmultiverse.models import DiscordManagedServer, MultiDiscordUser

    if (
        not user.is_active
        or not user.has_perm("aamazon.basic_access")
        or not DiscordManagedServer.user_can_access_guild(user, guild_id)
    ):
        return None
    links = list(
        MultiDiscordUser.objects.filter(
            user=user, guild_id=guild_id, activated__isnull=False
        ).values_list("uid", "activated")[:2]
    )
    if not links:
        fallback = DiscordRecipient.objects.filter(user=user, guild_id=guild_id).first()
        if fallback and fallback_allowed(user, guild_id, fallback.uid):
            return fallback.uid, fallback.activated
        return None
    if len(links) != 1:
        return None
    uid, activated = links[0]
    if uid <= 0:
        return None
    if (
        MultiDiscordUser.objects.filter(guild_id=guild_id, uid=uid, activated__isnull=False)
        .exclude(user=user)
        .exists()
    ):
        return None
    return uid, activated


def linked_uid(user, guild_id, *, occurred_at=None):
    account = linked_account(user, guild_id)
    if not account or (occurred_at is not None and account[1] > occurred_at):
        return None
    return account[0]


def recipient(delivery):
    if MarketSettings.get_solo().discord_guild_id != delivery.guild_id:
        return None
    occurred_at = eligible_event_time(delivery, delivery.user)
    if occurred_at:
        return linked_uid(delivery.user, delivery.guild_id, occurred_at=occurred_at)
    return None


def eligible_event_time(delivery, user):
    if delivery.restock_id:
        listing = delivery.restock
        if not listing.active or listing.sold_out or not teams.available(listing, buyer_id=user.pk):
            return None
        occurred_at = delivery.restocked_at
    else:
        occurred_at = delivery.event.created_at
        if not can_receive_order(delivery, user):
            return None

    return occurred_at


def can_receive_order(delivery, user):
    order = delivery.event.order
    if order.is_import and delivery.kind in (
        Notice.QUOTED.name,
        Notice.ACCEPTED.name,
        Notice.CONTRACT.name,
        Notice.REOPENED.name,
    ):
        # A later quote, contract, cancellation or completion supersedes old instructions.
        if order.events.filter(pk__gt=delivery.event_id).exists():
            return False
        if (
            user.pk == order.seller_id
            and order.pending_quote
            and not user.has_perm("aamazon.import_goods")
        ):
            return False
    if (
        order.combined_id
        and user.pk == order.seller_id
        and delivery.kind in (Notice.CLAIMED.name, Notice.REOPENED.name, Notice.ADJUSTED.name)
    ):
        # A queued single-order title is obsolete once the seeder prepares a group.
        return False
    if delivery.kind == Notice.ADJUSTED.name and user.pk != order.buyer_id:
        if order.status != Status.OPEN or order.confirmation_requested or order.contract_id:
            return False
    if (
        delivery.kind in (Notice.TEAM_ORDER.name, Notice.RETURNED.name)
        and user.pk != order.buyer_id
    ):
        return (
            order.needs_seeder
            and teams.for_user(user).filter(pk=order.team_id).exists()
            and not order.events.filter(
                pk__gt=delivery.event_id, previous_unit_price__isnull=True
            ).exists()
        )
    if delivery.kind == Notice.CLAIMED.name and (
        not order.claimed_at or order.claimed_at > delivery.event.created_at
    ):
        return False
    if delivery.kind == Notice.REQUESTED.name and user.pk != order.buyer_id:
        # A first quote, withdrawal or new opt-in must invalidate delayed invitations.
        if (
            not order.is_import
            or order.status != Status.REQUESTED
            or order.revision != 1
            or not order.buyer_id
            or not order.buyer.is_active
            or not user.has_perm("aamazon.import_goods")
            or not ImporterRegistration.for_request(delivery.event).filter(user=user).exists()
        ):
            return False
    elif user.pk not in (order.buyer_id, order.seller_id) and not (
        delivery.kind in (Notice.QUOTE_DECLINED.name, Notice.RETRACTED.name)
        and user.has_perm("aamazon.import_goods")
    ):
        return False
    return True


class SendError(Exception):
    """Only store a safe summary of the failure. Never include a response or credentials."""

    def __init__(self, detail, retry_after=None):
        super().__init__(detail)
        self.retry_after = retry_after


def rate_limit_delay(response):
    try:
        seconds = response.json().get("retry_after")
    except (ValueError, AttributeError):
        seconds = None
    try:
        return max(1, ceil(float(seconds or response.headers.get("Retry-After", 60))))
    except (ValueError, TypeError, OverflowError):
        return 60


def send_message(payload, uid, nonce):
    import requests
    from aadiscordmultiverse.app_settings import DISCORD_BOT_TOKEN
    from aadiscordmultiverse.discord_client.app_settings import DISCORD_API_BASE_URL

    if not DISCORD_BOT_TOKEN:
        raise SendError("Multiverse bot token missing")

    def post(path, body):
        try:
            response = requests.post(
                DISCORD_API_BASE_URL.rstrip("/") + path,
                headers={
                    "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
                    "User-Agent": f"DiscordBot ({auth_url}, {__version__}) AAmazon",
                },
                json=body,
                timeout=(5, 15),
                allow_redirects=False,
            )
        except requests.RequestException:
            raise SendError("Discord connection error", 0) from None

        status = response.status_code
        if status == 429:
            raise SendError("Discord rate limit", rate_limit_delay(response))
        if status == 408 or status >= 500:
            raise SendError(f"Discord unavailable (HTTP {status})", 0)
        if status == 403:
            raise SendError("Discord refused this DM (HTTP 403)")
        if not 200 <= status < 300:
            raise SendError(f"Discord rejected request (HTTP {status})")
        return response

    channel = post("/users/@me/channels", {"recipient_id": str(uid)})
    try:
        channel_id = int(channel.json()["id"])
        if channel_id <= 0:
            raise ValueError
    except (ValueError, KeyError, TypeError, OverflowError):
        raise SendError("Invalid Discord channel response", 0) from None

    post(
        f"/channels/{channel_id}/messages",
        {**payload, "nonce": nonce, "enforce_nonce": True},
    )


def send_delivery(pk):
    delivery = claim(pk)
    if delivery is None:
        return
    lease = DiscordDelivery.objects.filter(pk=pk, state=State.PENDING, attempts=delivery.attempts)
    try:
        if delivery.attempts > 1:
            # A user can select quiet hours while an immediate DM is awaiting a retry.
            schedule = (
                NotificationPreference.objects.filter(user_id=delivery.user_id)
                .values_list("discord_schedule", flat=True)
                .first()
            )
            now = timezone.now()
            allowed = schedules.allowed_at(schedule or schedules.DEFAULT, now)
            if allowed > now:
                lease.update(next_attempt_at=allowed, attempts=delivery.attempts - 1)
                return
        if delivery.attempts > MAX_ATTEMPTS:
            raise SendError("Retry limit reached")
        choices = preferences.choices_for([delivery.user_id]).get(delivery.user_id, {})
        buyer_id = None if delivery.restock_id else delivery.event.order.buyer_id
        if not preferences.discord_enabled(choices, delivery.kind, delivery.user_id, buyer_id):
            state, detail = State.SKIPPED, "Disabled in notification preferences"
        elif (uid := recipient(delivery)) is None:
            state, detail = State.SKIPPED, "No eligible Multiverse link or access changed"
        else:
            send_message(delivery.payload, uid, f"aam-{delivery.pk}")
            state, detail = State.SENT, ""
    except SendError as exc:
        state, detail = State.FAILED, str(exc)
        if exc.retry_after is not None and delivery.attempts < MAX_ATTEMPTS:
            delay = max(exc.retry_after, 15 * 2 ** (delivery.attempts - 1))
            lease.update(next_attempt_at=timezone.now() + timedelta(seconds=delay), detail=detail)
            return
    except Exception as exc:
        # Keep worker tracebacks from serializing bot credentials or private order details.
        logger.error("Discord delivery %s failed (%s)", pk, type(exc).__name__)
        state, detail = State.FAILED, "Multiverse integration error"

    lease.update(
        state=state,
        detail=detail,
        next_attempt_at=None,
        delivered_at=timezone.now() if state == State.SENT else None,
        payload={},
    )
