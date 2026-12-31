"""Selections for a seeder, and fixed groups for private item exchanges."""

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from . import teams
from .models import MAX_ISK, Category, CombinedContract, Order, Status


def snapshot(user, team, purpose, rows):
    """Include just order IDs, revisions and listing IDs. Never sign buyer details into forms."""
    return signing.dumps(list(rows), salt=f"aamazon.{purpose}.{user.pk}.{team.pk}", compress=True)


def selection(user, team, purpose, data):
    try:
        rows = signing.loads(
            data.get("snapshot", ""), salt=f"aamazon.{purpose}.{user.pk}.{team.pk}", max_age=3600
        )
    except signing.BadSignature as exc:
        raise ValidationError("This selection has expired. Review the current orders.") from exc
    action = data.get("action")
    if (purpose, action) in (("claim", "selected"), ("prepare", "prepare")):
        selected = set(data.getlist("chosen"))
        if not selected.issubset({str(pk) for pk, _, _ in rows}):
            raise PermissionDenied
        if purpose == "prepare" and len(selected) < 2:
            raise ValidationError(
                "Choose at least two orders to combine. Use Send separately for one order."
            )
        rows = [row for row in rows if str(row[0]) in selected]
    elif purpose == "claim" and action == "all":
        listing = data.get("scope")
        if listing != "all":
            rows = [row for row in rows if row[2] and str(row[2]) == listing]
    else:
        raise PermissionDenied
    if not rows:
        raise ValidationError("Choose at least one order.")
    return {pk: revision for pk, revision, _ in rows}


def claim_choices(user, team, items):
    """Scope 'all' to every matching page as seen when the queue was displayed."""
    candidates = items.filter(status=Status.OPEN, seller=None).exclude(buyer=user).order_by("pk")
    rows = []
    offers = {}
    units = total = 0
    for pk, rev, listing, title, quantity, price in candidates.values_list(
        "pk", "revision", "listing_id", "title", "quantity", "unit_price"
    ):
        rows.append((pk, rev, listing))
        units += quantity
        total += price * quantity
        if listing:
            option = offers.setdefault(
                listing, {"pk": listing, "title": title, "orders": 0, "units": 0, "total": 0}
            )
            option["orders"] += 1
            option["units"] += quantity
            option["total"] += price * quantity
    if not rows:
        return None
    return {
        "count": len(rows),
        "units": units,
        "total": total,
        "offers": sorted(offers.values(), key=lambda row: row["title"].casefold()),
        "snapshot": snapshot(user, team, "claim", rows),
    }


def delivery_key(order):
    return order.seller_id, order.team_id, order.buyer_id, order.recipient_id, order.location


def eligible(order):
    return (
        order.team_id
        and order.buyer_id
        and order.seller_id
        and order.status == Status.OPEN
        and not order.confirmation_requested
        and not order.contract_id
        and order.category != Category.SERVICE
        and not order.combined_id
    )


def deliveries(user, team):
    """Keep prepared groups intact. Suggest new ones from the remaining assigned orders."""
    items = (
        Order.objects.filter(team=team, seller=user, status=Status.OPEN)
        .select_related("combined")
        .defer("description")
        .order_by("due_at", "pk")
    )
    cards = []
    pending = {}
    for order in items:
        if not order.combined_id and not eligible(order):
            continue
        key = (order.combined_id, delivery_key(order))
        card = pending.get(key)
        if card is None or card["total"] + order.total > MAX_ISK:
            card = {"first": order, "orders": [], "total": 0, "units": 0}
            cards.append(card)
            pending[key] = card
        card["orders"].append(order)
        card["units"] += order.quantity
        card["total"] += order.total
    for card in cards:
        first = card["first"]
        rows = card["orders"]
        card["references"] = " ".join(o.reference for o in rows)
        if first.combined_id:
            card["title"] = first.combined.reference
        elif len(rows) == 1:
            card["title"] = first.reference
        else:
            card["snapshot"] = snapshot(
                user, team, "prepare", ((o.pk, o.revision, o.listing_id) for o in rows)
            )
    return cards


@transaction.atomic
def prepare(user, team, revisions):
    if not teams.for_user(user).filter(pk=team.pk).exists():
        raise PermissionDenied
    rows = list(
        Order.objects.select_for_update()
        .filter(pk__in=revisions, team=team, seller=user)
        .order_by("pk")
    )
    if (
        len(rows) < 2
        or len(rows) != len(revisions)
        or any(not eligible(o) or o.revision != revisions[o.pk] for o in rows)
        or len({delivery_key(o) for o in rows}) != 1
    ):
        raise ValidationError("These orders can no longer be combined. Review your deliveries.")
    total = sum(o.total for o in rows)
    if total > MAX_ISK:
        raise ValidationError("The combined price exceeds the contract limit.")
    group = CombinedContract.objects.create(total=total, size=len(rows))
    for order in rows:
        order.combined = group
        order.revision += 1
        order.save(update_fields=["combined", "revision", "updated_at"])
        order.events.create(
            actor=order.seller_name, message=f"Prepared combined contract {group.reference}."
        )
    return group


def lock_group(group_id):
    """Lock the parent before its orders for ESI, manual receipt, withdrawal and splitting."""
    group = CombinedContract.objects.select_for_update().filter(pk=group_id).first()
    if not group:
        return []
    rows = list(Order.objects.select_for_update().filter(combined=group).order_by("pk"))
    if (
        len(rows) != group.size
        or len({delivery_key(o) for o in rows}) != 1
        or len({o.status for o in rows}) != 1
        or sum(o.total for o in rows) != group.total
    ):
        return []
    for order in rows:
        order.combined = group
    return rows


def separate(rows, actor):
    """Invalidate the prepared title. A later preparation must use a fresh reference."""
    group = rows[0].combined
    for order in rows:
        order.combined = None
        order.revision += 1
        order.save(update_fields=["combined", "revision", "updated_at"])
        order.events.create(
            actor=actor, message=f"Removed from combined contract {group.reference}."
        )
    group.delete()
