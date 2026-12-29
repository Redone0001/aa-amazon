"""One private Discord summary per recipient and server, using the existing delivery queue."""

import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Min
from django.utils import timezone

from . import discord, preferences, schedules
from .embeds import summary_payload
from .models import DiscordDelivery, MarketSettings, NotificationPreference

logger = logging.getLogger(__name__)
State = DiscordDelivery.State


def ready_ids():
    # One task per recipient, even when hundreds of orders arrive in one interval.
    return (
        DiscordDelivery.objects.filter(
            state=State.PENDING, digest_at__isnull=False, next_attempt_at__lte=timezone.now()
        )
        .values("user_id", "guild_id")
        .annotate(first=Min("pk"), due=Min("next_attempt_at"))
        .order_by("due", "first")
        .values_list("first", flat=True)
    )


def settings_for(user_id):
    row = (
        NotificationPreference.objects.filter(user_id=user_id)
        .values("discord_schedule", "overrides")
        .first()
        or {}
    )
    return row.get("discord_schedule") or schedules.DEFAULT, row.get("overrides", {})


@transaction.atomic
def claim(pk):
    """Lock only the queue rows. Freeze the set and nonce across retries and expired leases."""
    now = timezone.now()
    anchor = DiscordDelivery.objects.filter(
        pk=pk, state=State.PENDING, digest_at__lte=now, next_attempt_at__lte=now
    ).first()
    if not anchor:
        return None
    pending = DiscordDelivery.objects.filter(
        user_id=anchor.user_id, guild_id=anchor.guild_id, state=State.PENDING, digest_at__lte=now
    )
    rows = list(
        pending.select_for_update()
        .only("pk", "digest_key", "next_attempt_at", "attempts")
        .order_by("pk")
    )
    if not any(row.pk == pk for row in rows):
        return None
    # Never append new updates to a summary Discord might already have accepted.
    active = next((row for row in rows if row.digest_key), None)
    if active:
        if active.next_attempt_at > now:
            return None
        rows = [row for row in rows if row.digest_key == active.digest_key]
    else:
        rows = [row for row in rows if row.next_attempt_at <= now]
    if not rows:
        return None
    schedule, _ = settings_for(anchor.user_id)
    allowed = schedules.allowed_at(schedule, now)
    selected = pending.filter(pk__in=[row.pk for row in rows])
    if allowed > now:
        selected.update(next_attempt_at=allowed)
        return None
    key = rows[0].digest_key or rows[0].pk
    attempt = rows[0].attempts + 1
    selected.update(digest_key=key, attempts=attempt, next_attempt_at=now + timedelta(minutes=3))
    return key, attempt


def finish(rows, state, detail):
    rows.update(
        state=state,
        detail=detail,
        next_attempt_at=None,
        payload={},
        delivered_at=timezone.now() if state == State.SENT else None,
    )


def eligible(rows, user, activated, choices):
    for row in rows:
        buyer_id = None if row.restock_id else row.event.order.buyer_id
        if not preferences.discord_enabled(choices, row.kind, user.pk, buyer_id):
            continue
        occurred = discord.eligible_event_time(row, user)
        if occurred and activated <= occurred:
            yield row


def send(pk):
    claimed = claim(pk)
    if not claimed:
        return
    key, attempt = claimed
    lease = DiscordDelivery.objects.filter(digest_key=key, state=State.PENDING, attempts=attempt)
    try:
        if attempt > discord.MAX_ATTEMPTS:
            raise discord.SendError("Retry limit reached")
        rows = list(
            lease.select_related(
                "event__order__team", "event__order__combined", "restock__team"
            ).order_by("pk")
        )
        if not rows:
            return
        user, guild_id = rows[0].user, rows[0].guild_id
        if guild_id != MarketSettings.get_solo().discord_guild_id or not (
            account := discord.linked_account(user, guild_id)
        ):
            finish(lease, State.SKIPPED, "No eligible Multiverse link or access changed")
            return
        uid, activated = account
        schedule, choices = settings_for(user.pk)
        now = timezone.now()
        allowed = schedules.allowed_at(schedule, now)
        if allowed > now:
            lease.update(next_attempt_at=allowed, attempts=attempt - 1)
            return
        visible = list(eligible(rows, user, activated, choices))
        if len(visible) != len(rows):
            finish(
                lease.exclude(pk__in=[row.pk for row in visible]),
                State.SKIPPED,
                "Muted, outdated or access changed",
            )
        if not visible:
            return
        # A concurrent opt-out or handoff may have removed rows during the access checks.
        remaining = set(lease.values_list("pk", flat=True))
        visible = [row for row in visible if row.pk in remaining]
        if not visible:
            return
        discord.send_message(summary_payload(visible, timezone.now()), uid, f"aams-{key}")
    except discord.SendError as exc:
        if exc.retry_after is not None and attempt < discord.MAX_ATTEMPTS:
            delay = max(exc.retry_after, 15 * 2 ** (attempt - 1))
            next_try = schedules.allowed_at(schedule, timezone.now() + timedelta(seconds=delay))
            lease.update(next_attempt_at=next_try, detail=str(exc))
            return
        finish(lease, State.FAILED, str(exc))
    except Exception as exc:
        logger.error("Discord summary %s failed (%s)", key, type(exc).__name__)
        finish(lease, State.FAILED, "Multiverse integration error")
    else:
        finish(lease, State.SENT, "Included in Discord summary")
