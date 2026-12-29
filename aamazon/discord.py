"""Private order updates via the site's Discord Multiverse bot."""

import logging
from datetime import timedelta
from math import ceil

from allianceauth import __url__ as auth_url
from django.apps import apps
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from . import __version__
from .embeds import Notice, message_payload, restock_payload
from .models import DiscordDelivery, ImporterRegistration, MarketSettings, Status

logger = logging.getLogger(__name__)
State = DiscordDelivery.State
MAX_ATTEMPTS = 5


def queue_event(event, kind, former_seller_id=None, *, importer_ids=()):
    """Snapshot each participant's view inside the order transaction. Publish only IDs."""
    if not apps.is_installed("aadiscordmultiverse"):
        return
    try:
        # A local notification error must not roll back a purchase or an ESI update.
        with transaction.atomic():
            _enqueue(event, kind, former_seller_id, importer_ids)
    except Exception as exc:
        logger.error("Could not queue Discord for event %s (%s)", event.pk, type(exc).__name__)


def _enqueue(event, kind, former_seller_id, importer_ids):
    guild_id = MarketSettings.get_solo().discord_guild_id
    if not guild_id:
        return

    from .tasks import deliver_discord

    order = event.order
    others = importer_ids if kind is Notice.REQUESTED else (order.seller_id or former_seller_id,)
    payloads = {}
    for user_id in (order.buyer_id, *others):
        if user_id is None:
            continue
        buyer = user_id == order.buyer_id
        if buyer not in payloads:
            payloads[buyer] = message_payload(event, kind, buyer=buyer)
        delivery, created = DiscordDelivery.objects.get_or_create(
            event=event,
            user_id=user_id,
            defaults={
                "guild_id": guild_id,
                "kind": kind.name,
                "payload": payloads[buyer],
            },
        )
        if created:
            transaction.on_commit(lambda pk=delivery.pk: deliver_discord.delay(pk), robust=True)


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
            payload = restock_payload(listing, when)
            for user in users:
                delivery = DiscordDelivery.objects.create(
                    user=user,
                    restock=listing,
                    restocked_at=when,
                    guild_id=guild_id,
                    kind="RESTOCK",
                    payload=payload,
                )
                transaction.on_commit(lambda pk=delivery.pk: deliver_discord.delay(pk), robust=True)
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
        state=State.PENDING,
    )
    return DiscordDelivery.objects.filter(
        ~Exists(earlier), state=State.PENDING, next_attempt_at__lte=timezone.now()
    )


@transaction.atomic
def claim(pk):
    """A short lease prevents duplicate workers without holding locks during HTTP."""
    # Lock only the delivery row. A restock has no related order to lock.
    delivery = (
        DiscordDelivery.objects.select_for_update()
        .filter(pk=pk, state=State.PENDING, next_attempt_at__lte=timezone.now())
        .first()
    )
    if delivery is None or (delivery.event_id and not ready_deliveries().filter(pk=pk).exists()):
        return None
    delivery.next_attempt_at = timezone.now() + timedelta(minutes=2)
    delivery.attempts += 1
    delivery.save(update_fields=["attempts", "next_attempt_at"])
    return delivery


def recipient(delivery):
    if not apps.is_installed("aadiscordmultiverse"):
        return None
    from aadiscordmultiverse.models import DiscordManagedServer, MultiDiscordUser

    user = delivery.user
    if (
        MarketSettings.get_solo().discord_guild_id != delivery.guild_id
        or not user.is_active
        or not user.has_perm("aamazon.basic_access")
        or not DiscordManagedServer.user_can_access_guild(user, delivery.guild_id)
    ):
        return None
    if delivery.restock_id:
        listing = delivery.restock
        if (
            not listing.active
            or listing.sold_out
            or listing.seller_id == user.pk
            or not listing.seller.has_perms(("aamazon.basic_access", "aamazon.sell"))
            or not listing.seller.profile.main_character_id
        ):
            return None
        occurred_at = delivery.restocked_at
    else:
        occurred_at = delivery.event.created_at
        if not can_receive_order(delivery, user):
            return None

    # A new or ambiguous link must never receive a previous account's pending DMs.
    links = list(
        MultiDiscordUser.objects.filter(
            user=user, guild_id=delivery.guild_id, activated__isnull=False
        ).values_list("uid", "activated")[:2]
    )
    if len(links) != 1:
        return None
    uid, activated = links[0]
    if uid <= 0 or activated > occurred_at:
        return None
    if (
        MultiDiscordUser.objects.filter(
            guild_id=delivery.guild_id, uid=uid, activated__isnull=False
        )
        .exclude(user=user)
        .exists()
    ):
        return None
    return uid


def can_receive_order(delivery, user):
    order = delivery.event.order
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


def send_message(delivery, uid):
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
        {**delivery.payload, "nonce": f"aam-{delivery.pk}", "enforce_nonce": True},
    )


def send_delivery(pk):
    delivery = claim(pk)
    if delivery is None:
        return
    lease = DiscordDelivery.objects.filter(pk=pk, state=State.PENDING, attempts=delivery.attempts)
    try:
        if delivery.attempts > MAX_ATTEMPTS:
            raise SendError("Retry limit reached")
        uid = recipient(delivery)
        if uid is None:
            state, detail = State.SKIPPED, "No eligible Multiverse link or access changed"
        else:
            send_message(delivery, uid)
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
