"""Public team queue fields and exact cross-page totals for a seeder."""

from collections import Counter
from datetime import timedelta

from django.db.models import F, Max, Q
from django.utils import timezone

from . import fulfillment, sales, volume
from .models import Order, Status

PAGE_SIZES = (20, 50, 100)
SORTS = {
    "due": ("Earliest due", "due_at"),
    "-due": ("Latest due", "-due_at"),
    "-amount": ("Highest ISK", "-amount"),
    "amount": ("Lowest ISK", "amount"),
    "-quantity": ("Most units", "-quantity"),
    "quantity": ("Fewest units", "quantity"),
    "title": ("Listing name", "title"),
    "buyer": ("Buyer name", "buyer_main"),
}
DEADLINES = {
    "overdue": "Overdue",
    "24": "Next 24 hours",
    "72": "Next 3 days",
    "later": "After 3 days",
}


def orders_for(team):
    # The buyer's AA main is visible to the team. Delivery details are private until claim.
    return (
        Order.objects.filter(team=team)
        .annotate(
            buyer_main=F("buyer__profile__main_character__character_name"),
            buyer_corp=F("buyer__profile__main_character__corporation_name"),
        )
        .defer("recipient_name", "recipient_id", "note")
    )


def available(items, user):
    return items.filter(status=Status.OPEN, seller=None).exclude(buyer=user)


def choices(items):
    return {
        "listings": items.order_by()
        .values("listing_id")
        .exclude(listing_id=None)
        .annotate(title=Max("title"))
        .order_by("title", "listing_id"),
        "locations": items.order_by("location").values_list("location", flat=True).distinct(),
        "deadlines": DEADLINES,
        "sorts": SORTS,
        "page_sizes": PAGE_SIZES,
    }


def filter_orders(items, user, params, now):
    status = params.get("status", "unclaimed")
    if status not in ("", "unclaimed", *sales.GROUPS, *Status.values):
        status = "unclaimed"
    if status == "unclaimed":
        items = available(items, user)
    elif status in sales.GROUPS:
        items = items.filter(status__in=sales.GROUPS[status])
    elif status:
        items = items.filter(status=status)
    requested = set(params.getlist("listing")) - {""}
    listings = {
        int(value)
        for value in requested
        if value.isascii() and value.isdigit() and len(value) <= 18
    }
    if requested:
        items = items.filter(listing_id__in=listings)
    location = params.get("location", "")[:160]
    if location:
        items = items.filter(location=location)
    filters = {"status": status, "location": location, "listings": listings}
    query = params.get("q", "").strip()[:120]
    if query:
        items = items.filter(
            Q(title__icontains=query)
            | Q(reference__icontains=query)
            | Q(buyer_main__icontains=query)
            | Q(buyer_corp__icontains=query)
            | Q(seller_name__icontains=query)
            | Q(location__icontains=query)
        )
    deadline = params.get("deadline", "")
    if deadline == "overdue":
        items = items.filter(status=Status.OPEN, due_at__lt=now)
    elif deadline in ("24", "72"):
        items = items.filter(due_at__gte=now, due_at__lt=now + timedelta(hours=int(deadline)))
    elif deadline == "later":
        items = items.filter(due_at__gte=now + timedelta(hours=72))
    else:
        deadline = ""
    sort = params.get("sort", "due")
    if sort not in SORTS:
        sort = "due"
    if sort.lstrip("-") == "amount":
        items = items.alias(amount=F("unit_price") * F("quantity"))
    per_page = next((n for n in PAGE_SIZES if str(n) == params.get("per_page")), 50)
    filters.update(q=query, deadline=deadline, sort=sort, per_page=per_page)
    return items.order_by(SORTS[sort][1], "pk"), filters


def totals():
    return {"orders": 0, "units": 0, "total": 0}


def include(summary, quantity, amount):
    summary["orders"] += 1
    summary["units"] += quantity
    summary["total"] += amount


def overview(items, user):
    """Only unclaimed order keys, quantities and amounts go to the selection control."""
    pipeline = totals()
    waiting = totals()
    index = {}
    rows = (
        items.filter(status__in=sales.PIPELINE)
        .order_by()
        .values_list("pk", "revision", "status", "seller_id", "buyer_id", "quantity", "unit_price")
    )
    for pk, rev, status, seller, buyer, quantity, price in rows.iterator():
        amount = price * quantity
        include(pipeline, quantity, amount)
        if status == Status.OPEN and seller is None and buyer != user.pk:
            include(waiting, quantity, amount)
            index[f"{pk}:{rev}"] = (quantity, str(amount))
    return {"pipeline": pipeline, "waiting": waiting, "claim_index": index}


def summarize(items, team, user, claim_index):
    """One pass over matching rows, before pagination. Keep Decimal prices exact."""
    matched = totals()
    listings = {}
    claimable = totals()
    rows = []
    orders = items.order_by("pk").values_list(
        "pk", "revision", "listing_id", "title", "quantity", "unit_price"
    )
    for pk, rev, listing, title, quantity, price in orders.iterator():
        amount = quantity * price
        include(matched, quantity, amount)
        entry = listings.setdefault(listing, {"pk": listing, "title": title, **totals()})
        include(entry, quantity, amount)
        if f"{pk}:{rev}" in claim_index:
            rows.append((pk, rev, listing))
            include(claimable, quantity, amount)
    claims = None
    if rows:
        claims = {
            "count": len(rows),
            "units": claimable["units"],
            "total": claimable["total"],
            "snapshot": fulfillment.snapshot(user, team, "claim", rows),
        }
    breakdown = sorted(listings.values(), key=lambda row: (-row["units"], row["title"].casefold()))
    return {"matched": matched, "breakdown": breakdown, "claims": claims}


def queue_context(team, user, params):
    items = orders_for(team).defer("description")
    now = timezone.now()
    filtered, filters = filter_orders(items, user, params, now)
    counts = overview(items, user)
    return filtered, {
        **counts,
        **summarize(filtered, team, user, counts["claim_index"]),
        "filters": filters,
        "options": choices(items),
        "now": now,
        "statuses": Status.choices,
    }


def pickup_list(rows):
    """Count saved order quantities without reading the current catalogue."""
    groups = {}
    versions = {}
    for row in rows:
        # A missing listing link must not merge unrelated orders.
        key = str(row.listing_id or row.reference)
        group = groups.setdefault(key, {"title": row.title, "units": 0, "variants": []})
        group["units"] += row.quantity
        # A single listing can span different fits. Keep the fit itself private.
        terms = (key, row.title, row.location, row.category, row.description.replace("\r\n", "\n"))
        if terms not in versions:
            versions[terms] = {
                "key": len(versions),
                "title": row.title,
                "location": row.location,
                "units": 0,
            }
            group["variants"].append(versions[terms])
        row.pickup = versions[terms]
        row.pickup["units"] += row.quantity

    names = Counter(group["title"].casefold() for group in groups.values())
    for key, group in groups.items():
        variants = group["variants"]
        renamed = any(v["title"] != group["title"] for v in variants)
        if renamed:
            group["title"] = f"Listing #{key}"
        elif names[group["title"].casefold()] > 1:
            group["title"] += f" · #{key}"
        for number, variant in enumerate(variants, start=1):
            parts = []
            if names[variant["title"].casefold()] > 1 or renamed:
                parts.append(f"#{key}")
            if len(variants) > 1:
                parts.append(f"Version {number}")
            variant["tag"] = " · ".join(parts)
            variant["label"] = " · ".join(
                filter(None, [variant["title"] if renamed else "", variant["location"]])
            )
    return sorted(groups.values(), key=lambda group: group["title"].casefold())


def review(team, user, data):
    """The browser remembers identifiers only. Re-read all terms and sign the reviewed rows."""
    keys = set(data.getlist("chosen")) | set(data.get("off_page", "").split())
    ids = []
    for key in keys:
        pk = key.partition(":")[0]
        if pk.isascii() and pk.isdigit() and len(pk) <= 18:
            ids.append(int(pk))
    candidates = available(orders_for(team), user).filter(pk__in=ids).order_by("due_at", "pk")
    rows = [row for row in candidates if f"{row.pk}:{row.revision}" in keys]
    volume.annotate(rows)
    pickups = pickup_list(rows)
    snapshot = fulfillment.snapshot(
        user, team, "claim", ((o.pk, o.revision, o.listing_id) for o in rows)
    )
    return {
        "items": rows,
        "pickups": pickups,
        "review": True,
        "unknown_volume": any(o.packed_volume is None for o in rows),
        "snapshot": snapshot,
        "removed": len(keys) - len(rows),
        "claim_index": {
            f"{o.pk}:{o.revision}": (
                o.quantity,
                str(o.total),
                volume.cubic_cm(o.packed_volume),
                o.pickup["key"],
            )
            for o in rows
        },
        "now": timezone.now(),
    }
