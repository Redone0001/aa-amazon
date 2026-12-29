"""Order creation and transitions shared by web requests and background checks."""

from datetime import timedelta

from allianceauth.notifications import notify
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone

from .discord import queue_event
from .embeds import Notice, absolute_url
from .models import MAX_ISK, ImporterRegistration, Listing, MarketSettings, Order, Status


def visible_orders(user):
    condition = Q(buyer=user) | Q(seller=user)
    if user.has_perm("aamazon.import_goods"):
        condition |= Q(status=Status.REQUESTED, buyer__is_active=True)
    return Order.objects.filter(condition)


def can_fulfill(user):
    return user.has_perm("aamazon.sell") or user.has_perm("aamazon.import_goods")


def check_revision(obj, revision):
    if str(obj.revision) != str(revision):
        raise ValidationError("This page is out of date. Reload it to review the latest changes.")


def record(order, actor, message, *recipients, kind, former_seller_id=None):
    event = order.events.create(actor=actor, message=message)
    if kind is Notice.REQUESTED:
        registrations = ImporterRegistration.for_request(event).select_related(
            "user__profile__state"
        )
        recipients = [
            entry.user
            for entry in registrations
            if entry.user.has_perms(("aamazon.basic_access", "aamazon.import_goods"))
        ]
        queue_event(event, kind, importer_ids=[user.pk for user in recipients])
        path = reverse("aamazon:review_request", args=[order.pk])
        message = "A new import request is ready for a quote."
        title = f"AAmazon · New import request · {order.reference}"
    else:
        queue_event(event, kind, former_seller_id)
        path = reverse("aamazon:order", args=[order.pk])
        title = f"AAmazon · {order.reference}"
    url = absolute_url(path) or path
    for user in recipients:
        if user:
            transaction.on_commit(
                lambda user=user: notify.info(user, title, f"{message}\n{url}"),
                robust=True,
            )


def commit_terms(order):
    grace = MarketSettings.get_solo().withdrawal_grace_hours
    order.status = Status.OPEN
    order.committed_at = timezone.now()
    order.due_at = order.committed_at + timedelta(hours=order.delivery_hours)
    order.withdraw_at = order.due_at + timedelta(hours=grace)


@transaction.atomic
def place_order(user, data, listing=None):
    """Use only the locked listing's price, even when the checkout form is stale."""
    recipient = data["recipient"]
    order = Order(
        reference=data["ticket"],
        buyer=user,
        recipient_id=recipient.character_id,
        recipient_name=recipient.character_name,
        note=data["note"],
    )
    if listing is not None:
        current = get_object_or_404(Listing.objects.select_for_update(), pk=listing.pk, active=True)
        check_revision(current, listing.revision)
        if current.seller_id == user.pk:
            raise PermissionDenied
        if (
            not current.seller.has_perms(["aamazon.basic_access", "aamazon.sell"])
            or not current.seller.profile.main_character
        ):
            raise ValidationError("This seller is no longer available.")
        order.listing = current
        order.seller = current.seller
        order.seller_name = current.seller_name
        order.quantity = data["quantity"]
        order.unit_price = current.price
        if order.total > MAX_ISK:
            raise ValidationError(f"Reduce the quantity to keep the total under {MAX_ISK:,} ISK.")
        for field in ("title", "category", "description", "location", "delivery_hours"):
            setattr(order, field, getattr(current, field))
        commit_terms(order)
    else:
        order.status = Status.REQUESTED
        order.category = "import"
        order.title = data["title"]
        order.description = data["items"]
        order.janice_url = data.get("janice_url", "")
        order.location = data["location"]

    # A browser retry of the same signed ticket must not create another purchase.
    try:
        with transaction.atomic():
            order.save(force_insert=True)
    except IntegrityError:
        previous = Order.objects.filter(reference=order.reference, buyer=user).first()
        if previous is None:
            raise
        return previous
    record(
        order,
        recipient.character_name,
        "Import requested." if order.is_import else "Order placed.",
        order.seller,
        kind=Notice.REQUESTED if order.is_import else Notice.PLACED,
    )
    return order


@transaction.atomic
def change_order(user, pk, revision, action, terms=None):
    order = get_object_or_404(visible_orders(user).select_for_update(), pk=pk)
    check_revision(order, revision)
    buyer = order.buyer_id == user.pk
    seller = order.seller_id == user.pk
    other = order.seller if buyer else order.buyer
    former_seller_id = None
    actor = user.profile.main_character.character_name

    if (
        action == "quote"
        and order.status == Status.REQUESTED
        and not buyer
        and user.has_perm("aamazon.import_goods")
    ):
        order.seller = user
        order.seller_name = actor
        order.unit_price = terms["price"]
        order.delivery_hours = terms["delivery_hours"]
        order.status = Status.QUOTED
        message = "Import quote submitted."
        kind = Notice.QUOTED
    elif action == "accept" and buyer and order.status == Status.QUOTED:
        if not order.seller or not order.seller.has_perms(
            ["aamazon.basic_access", "aamazon.import_goods"]
        ):
            raise ValidationError(
                "The importer is unavailable. Decline this quote to request another."
            )
        commit_terms(order)
        message = "Quote accepted. Import in progress."
        kind = Notice.ACCEPTED
    elif action == "release" and (buyer or seller) and order.status == Status.QUOTED:
        former_seller_id = order.seller_id
        order.seller = order.unit_price = order.delivery_hours = None
        order.seller_name = ""
        order.status = Status.REQUESTED
        message = "Quote declined." if buyer else "Quote retracted."
        kind = Notice.QUOTE_DECLINED if buyer else Notice.RETRACTED
    elif action == "withdraw" and buyer:
        if not order.can_withdraw:
            raise ValidationError("You cannot withdraw this order yet.")
        order.status = Status.WITHDRAWN
        message = "Order withdrawn."
        kind = Notice.WITHDRAWN
    elif action == "decline" and seller and order.status == Status.OPEN:
        order.status = Status.DECLINED
        message = "Seller declined the order."
        kind = Notice.DECLINED
    elif (
        action == "request_confirmation"
        and seller
        and order.status == Status.OPEN
        and not order.confirmation_requested
    ):
        order.confirmation_requested = True
        message = "Seller requested confirmation of a direct trade."
        kind = Notice.CONFIRMATION
    elif action == "confirm" and buyer and order.is_live:
        order.status = Status.COMPLETED
        order.completed_at = timezone.now()
        message = "Buyer confirmed receipt manually."
        kind = Notice.CONFIRMED
    else:
        raise PermissionDenied
    order.revision += 1
    order.save()
    record(order, actor, message, other, kind=kind, former_seller_id=former_seller_id)
    return order
