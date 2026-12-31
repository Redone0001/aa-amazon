"""Estimate freight from the contents recorded at purchase. No ESI requests."""

import re
from decimal import Decimal
from itertools import batched

from django.apps import apps

from .models import Category

# Resolve the complete name first. A number can be part of a type name (e.g. Cap Booster 400).
NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
STACK = re.compile(rf"(.*?\S)\s+(?:[x×]\s*)?({NUMBER})", re.I)
PREFIX = re.compile(rf"({NUMBER})(?:\s*[x×]\s*|\s+)(.+)", re.I)
EMPTY = re.compile(r"\[empty (?:low|med|mid|high|rig|subsystem|service) slot\]", re.I)
SHIP_CATEGORY_ID = 6


def choices(line):
    """EFT stacks and Buy All rows, including tab-separated quantities on either side."""
    options = [(line, 1)]
    for pattern in (STACK, PREFIX):
        match = pattern.fullmatch(line)
        if not match:
            continue
        name, amount = match.groups() if pattern is STACK else match.groups()[::-1]
        digits = amount.replace(",", "")
        if len(digits) <= 12 and int(digits):
            options.append((name.strip(), int(digits)))
    return options


def contents(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return []
    entries = []
    first = lines[0]
    if first.startswith("[") and first.endswith("]") and "," in first:
        entries.append([(first[1:].split(",", 1)[0].strip(), 1)])
        lines = lines[1:]
    elif first.casefold().split() in (
        ["item", "quantity"],
        ["name", "quantity"],
        ["type", "quantity"],
    ):
        lines = lines[1:]
    for line in lines:
        if EMPTY.fullmatch(line):
            continue
        # A loaded charge can follow its module after a comma.
        line = line.removesuffix(" /offline")
        for part in re.split(r",\s+", line):
            entries.append(choices(part.strip()))
    return entries


def lookup(names):
    """Use AA's local English static data, including the packaged hull volume."""
    if not names or not apps.is_installed("eve_sde"):
        return {}
    item_type = apps.get_model("eve_sde", "ItemType")
    result = {}
    for batch in batched(sorted(names), 500):
        rows = item_type.objects.filter(name_en__in=batch, published=True).values_list(
            "name_en", "packaged_volume", "volume", "group__category_id"
        )
        for name, packaged, regular, category in rows:
            # Never substitute the assembled ship size for a missing packaged value.
            is_ship = category == SHIP_CATEGORY_ID
            if packaged is None and category and not is_ship:
                packaged = regular
            if packaged is not None and packaged >= 0:
                result[name.casefold()] = (Decimal(str(packaged)), is_ship)
    return result


def estimate(entries, types, category):
    if category == Category.SERVICE:
        return Decimal(0)
    if not entries:
        return None
    total = Decimal(0)
    has_hull = False
    for options in entries:
        for name, count in options:
            match = types.get(name.casefold())
            if match:
                volume, is_ship = match
                total += volume * count
                has_hull |= is_ship
                break
        else:
            # Don't present a partial fit as a complete shipment.
            return None
    if category == Category.SHIP and not has_hull:
        return None
    return total


def annotate(orders):
    """Parse each distinct fit once and share one set of type lookups across the review."""
    fits = {(o.category, o.description) for o in orders}
    parsed = {key: contents(key[1]) if key[0] != Category.SERVICE else [] for key in fits}
    names = {name for entries in parsed.values() for options in entries for name, _ in options}
    types = lookup(names)
    per_unit = {key: estimate(entries, types, key[0]) for key, entries in parsed.items()}
    for order in orders:
        amount = per_unit[order.category, order.description]
        order.packed_volume = amount * order.quantity if amount is not None else None


def cubic_cm(value):
    """Keep sub-m³ cargo exact when the browser adds or removes orders."""
    return str(round(value * 1_000_000)) if value is not None else None
