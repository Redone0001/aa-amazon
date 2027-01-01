"""Per-recipient channel choices shared by the settings page, orders and workers."""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from . import schedules
from .models import DiscordDelivery, NotificationPreference

# AA historically notified the other party and both parties for ESI events.
# Discord also sent confirmations to the person who performed the action.
PURCHASES = (
    ("buyer_PLACED", "I place an order", False),
    ("buyer_TEAM_ORDER", "I order from a seeding team", False),
    ("buyer_CLAIMED", "A seeder claims my order", True),
    ("buyer_ADJUSTED", "Team updates my fit or price", True),
    ("buyer_RETURNED", "My order returns to the team", True),
    ("buyer_DECLINED", "Seller declines my order", True),
    ("buyer_WITHDRAWN", "I withdraw an order", False),
    ("buyer_REQUESTED", "I request an import", False),
    ("buyer_QUOTED", "Importer sends a quote", True),
    ("buyer_ACCEPTED", "I accept a quote", False),
    ("buyer_QUOTE_DECLINED", "I decline a quote", False),
    ("buyer_RETRACTED", "Importer retracts a quote", True),
    ("buyer_CONTRACT", "Contract sent to me", True),
    ("buyer_REOPENED", "Order reopened", True),
    ("buyer_COMPLETED", "Contract completed", True),
    ("buyer_CONFIRMATION", "Seller asks me to confirm receipt", True),
    ("buyer_CONFIRMED", "I confirm receipt", False),
)
SALES = (
    ("seller_PLACED", "Buyer places an order", True),
    ("seller_TEAM_ORDER", "New order for my team", True),
    ("seller_CLAIMED", "I claim a team order", False),
    ("seller_ADJUSTED", "Team updates an order I claimed", True),
    ("seller_RETURNED", "Order returned to my team", True),
    ("seller_DECLINED", "I decline an order", False),
    ("seller_WITHDRAWN", "Buyer withdraws an order", True),
    ("seller_QUOTED", "I send a quote", False),
    ("seller_ACCEPTED", "Buyer accepts my quote", True),
    ("seller_QUOTE_DECLINED", "Buyer declines my quote", True),
    ("seller_RETRACTED", "I retract a quote", False),
    ("seller_CONTRACT", "Contract sent to buyer", True),
    ("seller_REOPENED", "Order reopened", True),
    ("seller_COMPLETED", "Contract completed", True),
    ("seller_CONFIRMATION", "I ask the buyer to confirm receipt", False),
    ("seller_CONFIRMED", "Buyer confirms receipt", True),
)
ALERTS = (
    ("buyer_RESTOCK", "Back in stock", True),
    ("seller_REQUESTED", "New import requests", True),
)
DEFAULTS = {
    f"{channel}_{topic}": channel == "discord" or native
    for topic, _, native in (*PURCHASES, *SALES, *ALERTS)
    for channel in ("aa", "discord")
}


def choices_for(user_ids):
    return dict(
        NotificationPreference.objects.filter(user_id__in=user_ids).values_list(
            "user_id", "overrides"
        )
    )


def enabled(choices, channel, kind, *, buyer):
    key = f"{channel}_{'buyer' if buyer else 'seller'}_{kind}"
    return choices.get(key, DEFAULTS.get(key, channel == "discord"))


def discord_enabled(choices, kind, user_id, buyer_id):
    return enabled(choices, "discord", kind, buyer=kind == "RESTOCK" or user_id == buyer_id)


def sections(*, seller, importer):
    """Offer settings only for relevant roles. Changes never grant access or subscribe users."""
    yield "Purchases", "fa-bag-shopping", PURCHASES
    if seller:
        yield "Sales", "fa-store", SALES
    alerts = ALERTS if importer else ALERTS[:1]
    yield "Alerts", "fa-bell", alerts


def controls(groups, choices, *, discord_available):
    for title, icon, topics in groups:
        rows = []
        for topic, label, _ in topics:
            columns = []
            for channel in ("aa", "discord"):
                key = f"{channel}_{topic}"
                columns.append(
                    {
                        "key": key,
                        "channel": channel,
                        "default": DEFAULTS[key],
                        "on": choices.get(key, DEFAULTS[key]),
                        "disabled": channel == "discord" and not discord_available,
                    }
                )
            rows.append({"topic": topic, "label": label, "columns": columns})
        yield {"title": title, "icon": icon, "rows": rows}


@transaction.atomic
def save(user, revision, fields, selected, *, schedule=None):
    """Merge visible controls only. Never reset hidden roles or a disabled Discord channel."""
    record, _ = NotificationPreference.objects.select_for_update().get_or_create(user=user)
    if record.revision != revision:
        raise ValidationError("Your preferences changed in another tab. Review them and try again.")
    for key in fields:
        if (key in selected) == DEFAULTS[key]:
            record.overrides.pop(key, None)
        else:
            record.overrides[key] = key in selected
    changed = schedule is not None and schedule != (record.discord_schedule or schedules.DEFAULT)
    if changed:
        record.discord_schedule = schedule if schedule != schedules.DEFAULT else None
    record.revision += 1
    record.save(update_fields=["overrides", "revision", "discord_schedule"])

    # A muted notification must not come back if the user later re-enables it.
    pending = DiscordDelivery.objects.filter(user=user, state=DiscordDelivery.State.PENDING)
    muted = [
        pk
        for pk, kind, buyer_id in pending.values_list("pk", "kind", "event__order__buyer_id")
        if not discord_enabled(record.overrides, kind, user.pk, buyer_id)
    ]
    if muted:
        pending.filter(pk__in=muted).update(
            state=DiscordDelivery.State.SKIPPED,
            payload={},
            next_attempt_at=None,
            detail="Disabled in notification preferences",
        )
    if changed:
        # Send an existing backlog once, even if the user switches to immediate DMs.
        now = timezone.now()
        due = schedules.next_slot(schedule, now) or now
        pending.filter(attempts=0).update(digest_at=due, next_attempt_at=due)
