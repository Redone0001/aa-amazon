"""Private shopping carts. Only checkout reserves stock or creates order events."""

from collections import Counter
from decimal import Decimal

from allianceauth.eveonline.models import EveCharacter
from django import forms
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils.crypto import constant_time_compare, salted_hmac

from . import orders, teams
from .models import MAX_ISK, MAX_QUANTITY, CartLine, Listing, order_reference


class LineForm(forms.Form):
    quantity = forms.IntegerField(
        min_value=1,
        max_value=MAX_QUANTITY,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )
    recipient = forms.TypedChoiceField(
        label="Receiving character", coerce=int, widget=forms.Select(attrs={"class": "form-select"})
    )
    note = forms.CharField(
        required=False,
        max_length=1000,
        label="Note for seller",
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 2}),
    )


def characters(user, lock=False):
    owned = EveCharacter.objects.filter(character_ownership__user=user).order_by("character_name")
    if lock:
        owned = owned.select_for_update()
    return {c.character_id: c for c in owned}


def add(user, listing, *, quantity=1, recipient=None, note=""):
    if listing.seller_id == user.pk:
        raise PermissionDenied
    if not listing.active or listing.deleted_at or not teams.available(listing, buyer_id=user.pk):
        raise ValidationError("This listing has no available seller.")
    if listing.stock is not None and quantity > listing.stock:
        raise ValidationError("There is not enough stock to add this quantity.")
    if quantity * listing.price > MAX_ISK:
        raise ValidationError("Reduce the quantity to stay within the order limit.")
    # Keep the entire cart editable in a single Django form post.
    limit = settings.DATA_UPLOAD_MAX_NUMBER_FIELDS
    if (
        limit
        and (CartLine.objects.filter(buyer=user).count() + 1) * len(LineForm.base_fields) + 5
        > limit
    ):
        raise ValidationError("Your cart is full. Check out or remove items before adding more.")
    recipient = recipient or user.profile.main_character
    if not recipient:
        raise ValidationError("Choose your main character before adding a listing.")
    return CartLine.objects.create(
        buyer=user,
        listing=listing,
        recipient_id=recipient.character_id,
        quantity=quantity,
        note=note,
    )


def review(user, data=None, *, lock=False):
    lines = CartLine.objects.filter(buyer=user)
    if lock:
        lines = lines.select_for_update()
    rows = list(lines)
    offers = Listing.with_deleted.filter(pk__in={r.listing_id for r in rows}).order_by("pk")
    if lock:
        # Lock distinct offers in a stable order even if two carts overlap in reverse order.
        offers = offers.select_for_update()
    else:
        offers = offers.select_related("seller__profile__main_character", "team")
    listings = {item.pk: item for item in offers}
    # A hard deletion can cascade to cart rows between the two read-only queries.
    rows = [row for row in rows if row.listing_id in listings]
    owned = characters(user, lock=lock)
    options = [(pk, c.character_name) for pk, c in owned.items()]
    state = []
    units = 0
    total = Decimal(0)
    by_character = {}
    requested = Counter()
    for row in rows:
        item = row.listing = listings[row.listing_id]
        state.append(
            (
                row.pk,
                item.pk,
                item.revision,
                str(item.price),
                row.quantity,
                row.recipient_id,
                row.note,
            )
        )
        form = row.form = LineForm(
            data,
            prefix=str(row.pk),
            initial={"quantity": row.quantity, "recipient": row.recipient_id, "note": row.note},
        )
        form.fields["recipient"].choices = (
            options if row.recipient_id in owned else [("", "Choose a character"), *options]
        )
        form.fields["quantity"].widget.attrs["max"] = min(
            MAX_QUANTITY, max(1, item.stock) if item.stock is not None else MAX_QUANTITY
        )
        if form.is_bound:
            form.is_valid()
        values = form.cleaned_data if form.is_bound else form.initial
        qty = values.get("quantity", 0)
        char = owned.get(values.get("recipient"))
        requested[item.pk] += qty
        row.subtotal = item.price * qty
        total += row.subtotal
        units += qty
        if char:
            by_character[char.character_name] = (
                by_character.get(char.character_name, 0) + row.subtotal
            )
    for row in rows:
        item = row.listing
        row.problem = ""
        if item.deleted_at or not item.active or item.seller_id == user.pk:
            row.problem = "Listing unavailable. Remove this order to continue."
        elif item.stock is not None and requested[item.pk] > item.stock:
            row.problem = f"{item.stock:,} available across all orders for this listing."
        elif row.subtotal > MAX_ISK:
            row.problem = "This order exceeds the ISK limit. Reduce the quantity."
    return {
        "lines": rows,
        "units": units,
        "total": total,
        "by_character": by_character,
        "snapshot": salted_hmac("aamazon.cart", repr((user.pk, state))).hexdigest(),
        "owned": owned,
    }


@transaction.atomic
def submit(user, data):
    cart = review(user, data, lock=True)
    rows = cart["lines"]
    if not rows or not constant_time_compare(data.get("snapshot", ""), cart["snapshot"]):
        raise ValidationError(
            "Your cart or a listing changed. Review the current terms and totals before continuing."
        )
    remove = data.get("remove")
    action = "remove" if remove else data.get("action")
    if action not in ("remove", "save", "shop", "place"):
        raise PermissionDenied
    if remove:
        target = next((r for r in rows if str(r.pk) == remove), None)
        if not target:
            raise PermissionDenied
        target.delete()
        rows.remove(target)
    invalid = any(row.form.errors for row in rows)
    if invalid and not remove:
        return None
    if action != "place":
        for row in rows:
            if row.form.errors:
                continue
            values = row.form.cleaned_data
            row.recipient_id = values["recipient"]
            row.quantity = values["quantity"]
            row.note = values["note"]
            row.save(update_fields=["recipient_id", "quantity", "note"])
        return "Removed from cart." if remove else "Cart saved."
    for row in rows:
        if row.problem:
            raise ValidationError(f"{row.listing.title} · {row.problem}")
    for row in rows:
        values = row.form.cleaned_data
        try:
            orders.place_order(
                user,
                {
                    **values,
                    "recipient": cart["owned"][values["recipient"]],
                    "ticket": order_reference(),
                },
                row.listing,
            )
        except ValidationError as exc:
            raise ValidationError(f"{row.listing.title} · {exc.messages[0]}") from exc
    CartLine.objects.filter(buyer=user, pk__in=[r.pk for r in rows]).delete()
    noun = "order" if len(rows) == 1 else "orders"
    return f"{len(rows)} {noun} placed for {cart['total']:,.2f} ISK."
