"""Order creation and transitions shared by web requests and background checks."""

from datetime import timedelta

from allianceauth.notifications import notify
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone

from . import fulfillment, preferences, teams
from .discord import queue_event, queue_restock, supersede_terms
from .embeds import Notice, absolute_url
from .models import (
    MAX_ISK,
    MAX_QUANTITY,
    DiscordDelivery,
    ImporterRegistration,
    Listing,
    MarketSettings,
    Order,
    Status,
    StockWatch,
)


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


def record(
    order,
    actor,
    message,
    *,
    kind,
    former_seller=None,
    seeders=None,
    previous_fit=None,
    previous_unit_price=None,
):
    event = order.events.create(
        actor=actor,
        message=message,
        previous_fit=previous_fit,
        previous_unit_price=previous_unit_price,
    )
    if kind is Notice.ADJUSTED:
        supersede_terms(event)
    if order.team_id and kind in (Notice.CLAIMED, Notice.WITHDRAWN, Notice.RETURNED):
        # A stale invitation retry must not delay the actual delivery instructions.
        obsolete = (
            [Notice.CLAIMED] if kind == Notice.RETURNED else [Notice.TEAM_ORDER, Notice.RETURNED]
        )
        DiscordDelivery.objects.filter(
            event__order=order,
            kind__in=[notice.name for notice in obsolete],
            state=DiscordDelivery.State.PENDING,
        ).exclude(user_id=order.buyer_id).update(
            state=DiscordDelivery.State.SKIPPED,
            payload={},
            next_attempt_at=None,
            detail="Team assignment changed",
        )
    if seeders is not None:
        others = [member for member in seeders if member.pk != order.buyer_id]
    elif kind is Notice.REQUESTED:
        registrations = ImporterRegistration.for_request(event).select_related(
            "user__profile__state"
        )
        others = [
            entry.user
            for entry in registrations
            if entry.user.has_perms(("aamazon.basic_access", "aamazon.import_goods"))
        ]
    else:
        others = [order.seller or former_seller]
    recipients = [user for user in (order.buyer if kind.buyer else None, *others) if user]
    recipient_ids = [user.pk for user in recipients]
    choices = preferences.choices_for(recipient_ids)
    queue_event(event, kind, recipient_ids=recipient_ids, choices=choices)
    for user in recipients:
        buyer = user.pk == order.buyer_id
        if not preferences.enabled(choices.get(user.pk, {}), "aa", kind.name, buyer=buyer):
            continue
        title = f"AAmazon · {order.reference}"
        text = message
        path = reverse("aamazon:order", args=[order.pk])
        if seeders is not None and not buyer:
            title = f"AAmazon · {order.team.name} · Order available"
            text = f"{order.title} × {order.quantity} needs a seeder. Claim it before delivering."
            path = reverse("aamazon:team", args=[order.team_id]) + f"?q={order.reference}"
        elif kind is Notice.REQUESTED and not buyer:
            title = f"AAmazon · New import request · {order.reference}"
            text = "A new import request is ready for a quote."
            path = reverse("aamazon:review_request", args=[order.pk])
        elif not buyer and kind in (Notice.QUOTE_DECLINED, Notice.RETRACTED):
            path = reverse("aamazon:desk")
        elif kind is Notice.ADJUSTED:
            title = f"AAmazon · Order updated · {order.reference}"
            text = f"{order.title} × {order.quantity}. {message} Review the updated order before delivery."
        body = f"{text}\n{absolute_url(path) or path}"
        transaction.on_commit(
            lambda user=user, title=title, body=body: notify.info(user, title, body), robust=True
        )


def commit_terms(order, *, accepted_at=None):
    grace = MarketSettings.get_solo().withdrawal_grace_hours
    if order.pending_quote:
        order.claimed_at = order.quote_started_at
    order.status = Status.SENT if order.contract_id else Status.OPEN
    order.committed_at = accepted_at or timezone.now()
    order.due_at = order.committed_at + timedelta(hours=order.delivery_hours)
    order.withdraw_at = order.due_at + timedelta(hours=grace)


def stock_changed(listing):
    """Consume one-time watches while holding the listing lock, including on republish."""
    if not listing.active or listing.sold_out:
        DiscordDelivery.objects.filter(restock=listing, state=DiscordDelivery.State.PENDING).update(
            state=DiscordDelivery.State.SKIPPED,
            payload={},
            next_attempt_at=None,
            detail="Listing no longer available",
        )
        return
    watches = StockWatch.objects.filter(listing=listing)
    if not watches.exists():
        return
    # A team member can buy from any other eligible seeder. Resolve the roster once.
    sellers = (
        {member.pk for member in teams.members(listing.team)}
        if listing.team_id
        else {listing.seller_id}
    )
    users = [
        watch.user
        for watch in watches.select_related("user__profile__state")
        if sellers
        and sellers != {watch.user_id}
        and watch.user.is_active
        and watch.user.has_perm("aamazon.basic_access")
    ]
    watches.delete()
    choices = preferences.choices_for([user.pk for user in users])
    queue_restock(
        listing,
        [
            user
            for user in users
            if preferences.enabled(choices.get(user.pk, {}), "discord", "RESTOCK", buyer=True)
        ],
    )
    path = reverse("aamazon:checkout", args=[listing.pk])
    url = absolute_url(path) or path
    for user in users:
        if not preferences.enabled(choices.get(user.pk, {}), "aa", "RESTOCK", buyer=True):
            continue
        transaction.on_commit(
            lambda user=user: notify.info(
                user,
                f"AAmazon · Back in stock · {listing.title}",
                f"This listing is available again. Check stock before ordering.\n{url}",
            ),
            robust=True,
        )


def release_stock(order):
    if not order.from_stock or not order.listing_id:
        return
    listing = Listing.objects.select_for_update().filter(pk=order.listing_id).first()
    if listing and listing.stock is not None:
        listing.stock += order.quantity
        listing.save(update_fields=["stock"])
        stock_changed(listing)


def remove_listing(listing):
    """Called with the listing locked, just like checkout and watch registration."""
    if not listing.order_set.exists() and not listing.discorddelivery_set.exists():
        # Stock watches cascade. There is no order or delivery history to retain.
        listing.delete()
        return
    # Keep the original ID so distinct listings never merge in the seller's summary.
    listing.active = False
    listing.deleted_at = timezone.now()
    listing.revision += 1
    listing.save(update_fields=["active", "deleted_at", "revision", "updated_at"])
    listing.stockwatch_set.all().delete()
    stock_changed(listing)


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
    seeders = None
    if listing is not None:
        current = get_object_or_404(Listing.objects.select_for_update(), pk=listing.pk, active=True)
        # A retry may arrive after the original purchase reserved the last unit.
        previous = Order.objects.filter(
            reference=order.reference, buyer=user, listing=current
        ).first()
        if previous:
            return previous
        check_revision(current, listing.revision)
        if current.seller_id == user.pk:
            raise PermissionDenied
        order.listing = current
        if current.team_id:
            order.team = current.team
            seeders = teams.members(current.team, buyer_id=user.pk)
            if not seeders:
                raise ValidationError("Another eligible seeder is needed to fulfil this order.")
        else:
            if not teams.available(current, buyer_id=user.pk):
                raise ValidationError("This seller is no longer available.")
            order.seller = current.seller
            order.seller_name = current.seller_name
        order.quantity = data["quantity"]
        if not isinstance(order.quantity, int) or not 1 <= order.quantity <= MAX_QUANTITY:
            raise ValidationError("Enter a quantity from 1 to 10,000.")
        if current.stock is not None:
            if order.quantity > current.stock:
                if current.sold_out:
                    raise ValidationError("This listing has sold out.")
                raise ValidationError(f"Only {current.stock:,} available. Reduce the quantity.")
            order.from_stock = True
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
    if order.from_stock:
        current.stock -= order.quantity
        current.save(update_fields=["stock"])
        if current.sold_out:
            stock_changed(current)
    record(
        order,
        recipient.character_name,
        "Import requested." if order.is_import else "Order placed.",
        kind=Notice.TEAM_ORDER
        if order.team_id
        else (Notice.REQUESTED if order.is_import else Notice.PLACED),
        seeders=seeders,
    )
    return order


@transaction.atomic
def claim_order(user, team_id, pk, revision):
    """Only one team member may get the buyer's details and send the order."""
    order = get_object_or_404(Order.objects.select_for_update(), pk=pk, team_id=team_id)
    if not teams.for_user(user).filter(pk=team_id).exists():
        raise PermissionDenied
    return assign(user, order, revision)


@transaction.atomic
def claim_orders(user, team_id, revisions):
    """Lock in the same order for overlapping selections. A stale selection claims nothing."""
    if not teams.for_user(user).filter(pk=team_id).exists():
        raise PermissionDenied
    rows = list(
        Order.objects.select_for_update().filter(team_id=team_id, pk__in=revisions).order_by("pk")
    )
    if not rows or len(rows) != len(revisions):
        raise ValidationError("The queue changed. Review the current orders and try again.")
    for order in rows:
        assign(user, order, revisions[order.pk])
    return rows


def assign(user, order, revision):
    if user.pk == order.buyer_id:
        raise PermissionDenied
    if not order.needs_seeder:
        raise ValidationError("This order is no longer available to claim.")
    check_revision(order, revision)
    order.seller = user
    order.seller_name = user.profile.main_character.character_name
    order.claimed_at = timezone.now()
    order.revision += 1
    order.save()
    record(order, order.seller_name, "Order claimed for delivery.", kind=Notice.CLAIMED)
    return order


def reopen_group(rows, message, *, withdrawing=None):
    group = rows[0].combined
    for row in rows:
        row.combined = row.contract_expiry = None
        row.status = Status.OPEN
        row.revision += 1
        row.save()
        if row != withdrawing:
            record(row, "EVE ESI", message, kind=Notice.REOPENED)
        else:
            row.events.create(actor="EVE ESI", message=message)
    group.delete()


def change_combined(user, pk, revision, action, group_id):
    rows = fulfillment.lock_group(group_id)
    order = next((o for o in rows if o.pk == pk), None)
    if not order:
        raise ValidationError("These orders changed. Reload the page before trying again.")
    check_revision(order, revision)
    actor = user.profile.main_character.character_name
    if action == "split" and user.pk == order.seller_id and order.status == Status.OPEN:
        fulfillment.separate(rows, actor)
    elif action == "confirm_group" and user.pk == order.buyer_id and order.is_live:
        now = timezone.now()
        for row in rows:
            row.status = Status.COMPLETED
            row.completed_at = now
            row.revision += 1
            row.save()
            record(
                row,
                actor,
                "Buyer confirmed receipt of the combined delivery.",
                kind=Notice.CONFIRMED,
            )
    elif action == "withdraw" and user.pk == order.buyer_id:
        if not order.can_withdraw:
            raise ValidationError("You cannot withdraw this order yet.")
        if order.status == Status.SENT:
            reopen_group(rows, "Combined contract expired. Order reopened.", withdrawing=order)
        else:
            fulfillment.separate(rows, actor)
        withdraw(order, actor)
    else:
        raise PermissionDenied
    return order


def withdraw(order, actor):
    message = "Order withdrawn."
    if order.pending_quote:
        order.contract_id = order.contract_expiry = None
        message = "Import request withdrawn. AAmazon cannot cancel a contract in EVE."
    order.status = Status.WITHDRAWN
    order.revision += 1
    order.save()
    release_stock(order)
    record(order, actor, message, kind=Notice.WITHDRAWN)


@transaction.atomic
def change_order(user, pk, revision, action, terms=None):
    visible = visible_orders(user)
    group_id = visible.filter(pk=pk).values_list("combined_id", flat=True).first()
    if group_id:
        return change_combined(user, pk, revision, action, group_id)
    order = get_object_or_404(visible.select_for_update(), pk=pk)
    check_revision(order, revision)
    if order.combined_id:
        raise ValidationError("This order was just combined. Reload the page.")
    buyer = order.buyer_id == user.pk
    seller = order.seller_id == user.pk
    former_seller = None
    seeders = None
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
        order.claimed_at = timezone.now()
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
        message = (
            "Quote accepted. The existing contract is awaiting acceptance in EVE."
            if order.contract_id
            else "Quote accepted. Import in progress."
        )
        kind = Notice.ACCEPTED
    elif action == "release" and (buyer or seller) and order.status == Status.QUOTED:
        former_seller = order.seller
        order.seller = order.unit_price = order.delivery_hours = None
        order.claimed_at = order.contract_id = order.contract_expiry = None
        order.seller_name = ""
        order.status = Status.REQUESTED
        message = "Quote declined." if buyer else "Quote retracted."
        message += " AAmazon cannot cancel a contract in EVE."
        kind = Notice.QUOTE_DECLINED if buyer else Notice.RETRACTED
    elif action == "return_to_team" and seller and order.can_return_to_team:
        seeders = teams.members(order.team, buyer_id=order.buyer_id)
        if not seeders:
            raise ValidationError("There are no eligible team members to claim this order.")
        order.seller = order.claimed_at = None
        order.seller_name = ""
        message = "Order returned to the team for another seeder to claim."
        kind = Notice.RETURNED
    elif action == "withdraw" and buyer:
        if not order.can_withdraw:
            raise ValidationError("You cannot withdraw this order yet.")
        withdraw(order, actor)
        return order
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
    elif action == "confirm" and buyer and order.is_live and not order.needs_seeder:
        order.status = Status.COMPLETED
        order.completed_at = timezone.now()
        message = "Buyer confirmed receipt manually."
        kind = Notice.CONFIRMED
    else:
        raise PermissionDenied
    order.revision += 1
    order.save()
    if order.status == Status.DECLINED:
        release_stock(order)
    record(order, actor, message, kind=kind, former_seller=former_seller, seeders=seeders)
    return order
