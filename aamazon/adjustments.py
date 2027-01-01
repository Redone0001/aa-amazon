"""Review current team fits and prices against the terms saved at checkout."""

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from difflib import unified_diff

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from . import orders, teams
from .embeds import Notice
from .models import MAX_ISK, Category, Listing, Order, Status
from .templatetags.aamazon import exact_isk


def same_fit(a, b):
    # Textareas submit CRLF even when an imported EFT uses LF.
    return a.splitlines() == b.splitlines()


@dataclass
class Change:
    listing: Listing
    rows: list = field(default_factory=list)
    units: int = 0
    assigned: int = 0
    before: Decimal = Decimal(0)
    fits: dict = field(default_factory=dict)
    price_changed: bool = False
    token: str = ""

    @property
    def after(self):
        return self.units * self.listing.price

    @property
    def difference(self):
        return self.after - self.before

    def include(self, order):
        self.rows.append(order)
        self.units += order.quantity
        self.before += order.total
        self.assigned += int(order.seller_id is not None)
        self.price_changed |= order.unit_price != self.listing.price
        if not same_fit(order.description, self.listing.description):
            self.fits.setdefault(order.description, []).append(order.reference)

    def comparisons(self):
        for original, references in self.fits.items():
            lines = unified_diff(
                original.splitlines(), self.listing.description.splitlines(), n=2, lineterm=""
            )
            # Keep the surrounding EFT context without patch headers or line numbers.
            diff = ["…" if line.startswith("@@") else line for line in list(lines)[3:]]
            yield references, "\n".join(diff)

    def lines(self):
        for order in self.rows:
            yield order, self.listing.price * order.quantity

    def terms(self):
        # Also bind edits made outside the web form, without exposing full fits
        # or pilot IDs in the signed checkbox value.
        listing = self.listing
        snapshot = [
            [listing.revision, listing.title, listing.location, listing.price, listing.description],
            [
                [o.pk, o.revision, o.seller_id, o.quantity, o.unit_price, o.description]
                for o in self.rows
            ],
        ]
        return {
            "listing": listing.pk,
            "digest": hashlib.sha256(json.dumps(snapshot, default=str).encode()).hexdigest(),
            "orders": [o.pk for o in self.rows],
        }


def rule_out(order, listing):
    if not listing or order.category != Category.SHIP or listing.category != Category.SHIP:
        return "Unavailable listing"
    if order.status != Status.OPEN or order.contract_id:
        return "Contract sent"
    if order.combined_id:
        return "Prepared contract"
    if order.confirmation_requested:
        return "Direct trade pending"
    if order.quantity * listing.price > MAX_ISK:
        return "Above the ISK limit"
    return None


def group_changes(rows, listings):
    changes = {}
    skipped = Counter()
    for row in rows:
        listing = listings.get(row.listing_id)
        if (
            listing
            and row.unit_price == listing.price
            and same_fit(row.description, listing.description)
        ):
            continue
        reason = rule_out(row, listing)
        if reason:
            skipped[reason] += 1
            continue
        if listing.pk not in changes:
            changes[listing.pk] = Change(listing)
        changes[listing.pk].include(row)
    return sorted(
        changes.values(), key=lambda c: (c.listing.title.casefold(), c.listing.pk)
    ), skipped


def salt(user, team):
    return f"aamazon.adjust.{team.pk}.{user.pk}"


def preview(user, team):
    if not teams.managed_teams(user).filter(pk=team.pk).exists():
        raise PermissionDenied
    rows = list(
        Order.objects.filter(
            team=team, category=Category.SHIP, status__in=(Status.OPEN, Status.SENT)
        )
        .defer("recipient_id", "recipient_name", "note")
        .order_by("pk")
    )
    listings = Listing.objects.filter(team=team).in_bulk(
        {o.listing_id for o in rows if o.listing_id}
    )
    changes, skipped = group_changes(rows, listings)
    for change in changes:
        change.token = signing.dumps(change.terms(), salt=salt(user, team), compress=True)
    return {"changes": changes, "skipped": dict(skipped)}


def selection(user, team, tokens):
    try:
        selected = [signing.loads(t, salt=salt(user, team), max_age=3600) for t in tokens]
    except signing.BadSignature as exc:
        raise ValidationError(
            "This review is invalid or expired. Review the current orders again."
        ) from exc
    if not selected:
        raise ValidationError("Select at least one listing to update.")
    if len({s["listing"] for s in selected}) != len(selected):
        raise ValidationError("Select each listing only once.")
    return selected


@transaction.atomic
def apply(user, team, tokens):
    """Recheck the signed selection under locks, including the manager's team scope."""
    selected = selection(user, team, tokens)
    order_ids = [pk for item in selected for pk in item["orders"]]
    listing_ids = [item["listing"] for item in selected]
    # Withdrawals also lock orders before restoring stock to listings.
    rows = list(
        Order.objects.select_for_update()
        .filter(team=team, pk__in=order_ids)
        .prefetch_related("buyer", "seller")
        .order_by("pk")
    )
    listings = {
        listing.pk: listing
        for listing in Listing.objects.select_for_update()
        .filter(team=team, pk__in=listing_ids)
        .order_by("pk")
    }
    # Permission caches can predate our wait for the locks.
    user = (
        get_user_model()
        .objects.select_related("profile__state", "profile__main_character")
        .get(pk=user.pk)
    )
    if not teams.managed_teams(user).select_for_update().filter(pk=team.pk).exists():
        raise PermissionDenied
    changes, _ = group_changes(rows, listings)
    if {c.listing.pk: c.terms() for c in changes} != {s["listing"]: s for s in selected}:
        raise ValidationError(
            "A listing or order changed. Nothing was updated. Review the current orders again."
        )
    actor = user.profile.main_character.character_name
    for change in changes:
        for order in change.rows:
            order.team = team
            previous_fit = None
            message = []
            unit = order.unit_price
            if not same_fit(order.description, change.listing.description):
                previous_fit = order.description
                order.description = change.listing.description
                message.append("Fit updated.")
            if order.unit_price != change.listing.price:
                before = order.total
                order.unit_price = change.listing.price
                message.append(
                    f"Unit price changed from {exact_isk(unit)} to {exact_isk(order.unit_price)}. Total changed from {exact_isk(before)} to {exact_isk(order.total)}."
                )
            order.revision += 1
            order.save(update_fields=["description", "unit_price", "revision", "updated_at"])
            orders.record(
                order,
                actor,
                " ".join(message),
                kind=Notice.ADJUSTED,
                previous_fit=previous_fit,
                previous_unit_price=unit,
            )
    return len(rows)
