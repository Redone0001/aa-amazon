"""Counts for a seller's assigned orders. Each row represents one listing or import title."""

from urllib.parse import urlencode

from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.urls import reverse

from .models import Order, Status

# Requests awaiting a quote have no seller and belong on the import desk.
PIPELINE = (Status.QUOTED, Status.OPEN, Status.SENT)
CLOSED = (Status.WITHDRAWN, Status.DECLINED)
GROUPS = {"pipeline": PIPELINE, "closed": CLOSED}
COLUMNS = [
    ("pipeline", "Pipeline"),
    *((key.value, key.label) for key in (*PIPELINE, Status.COMPLETED, *CLOSED)),
]
TOTALS = [
    ("pipeline", "In the pipeline"),
    (Status.COMPLETED.value, "Completed"),
    ("closed", "Withdrawn or declined"),
]


def counts(columns):
    fields = {}
    for key, _ in columns:
        selected = Q(status__in=GROUPS.get(key, (key,)))
        fields[f"{key}_orders"] = Count("pk", filter=selected)
        fields[f"{key}_units"] = Sum("quantity", filter=selected, default=0)
    return fields


def cells(row, columns, *, team=None, **filters):
    if team:
        destination = reverse("aamazon:team", args=[team.pk])
    else:
        destination = reverse("aamazon:orders")
        filters = {"role": "seller", **filters}
    return [
        {
            "key": key,
            "label": label,
            "orders": row[f"{key}_orders"],
            "units": row[f"{key}_units"],
            "url": destination + "?" + urlencode({**filters, "status": key}),
        }
        for key, label in columns
    ]


def summary(user, *, team=None):
    sales = Order.objects.filter(team=team) if team else Order.objects.filter(seller=user)
    sales = sales.order_by()
    totals = cells(sales.aggregate(**counts(TOTALS)), TOTALS, team=team)
    rows = (
        sales.values(
            "listing_id",
            "listing__deleted_at",
            name=Coalesce("listing__title", "title"),
            kind=Coalesce("listing__category", "category"),
        )
        .annotate(**counts(COLUMNS))
        .order_by("-pipeline_units", "-completed_units", "name", "kind", "listing_id")
    )
    return totals, rows


def breakdown(row, *, team=None):
    if row["listing_id"]:
        return cells(row, COLUMNS, team=team, listing=row["listing_id"])
    return cells(row, COLUMNS, team=team, item=row["name"], category=row["kind"])
