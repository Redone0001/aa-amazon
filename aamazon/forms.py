import re
from decimal import Decimal

from allianceauth.eveonline.models import EveCharacter
from django import forms
from django.core import signing
from django.core.exceptions import ValidationError

from .models import MAX_HOURS, MAX_ISK, MAX_QUANTITY, Category, SeedingTeam, order_reference

SCALES = {"M": 10**6, "B": 10**9, "ISK": 1}


class TermsForm(forms.Form):
    amount = forms.DecimalField(
        label="Price",
        max_digits=24,
        decimal_places=11,
        widget=forms.NumberInput(attrs={"placeholder": "125", "min": "0", "step": "any"}),
    )
    scale = forms.ChoiceField(
        label="Price unit", choices=[("M", "Million ISK"), ("B", "Billion ISK"), ("ISK", "ISK")]
    )
    duration = forms.IntegerField(
        label="Estimated delivery",
        min_value=1,
        max_value=MAX_HOURS,
        widget=forms.NumberInput(attrs={"placeholder": "12"}),
    )
    unit = forms.ChoiceField(label="Time unit", choices=[("hours", "Hours"), ("days", "Days")])

    def clean(self):
        data = super().clean()
        if "amount" in data and "scale" in data:
            price = data["amount"] * SCALES[data["scale"]]
            if not 0 < price <= MAX_ISK or price != price.quantize(Decimal("0.01")):
                self.add_error("amount", f"Enter 0.01 to {MAX_ISK:,} ISK, to the nearest 0.01 ISK.")
            else:
                data["price"] = price
        if "duration" in data and "unit" in data:
            data["delivery_hours"] = data["duration"] * (24 if data["unit"] == "days" else 1)
            if data["delivery_hours"] > MAX_HOURS:
                self.add_error("duration", "Choose a delivery time within 365 days.")
        return data


class ListingForm(TermsForm):
    team = forms.ModelChoiceField(
        label="Sell as",
        queryset=SeedingTeam.objects.none(),
        required=False,
        empty_label="My personal listing",
        help_text="Team members share the price, stock and order queue.",
    )
    stock = forms.IntegerField(
        label="Available stock",
        min_value=0,
        max_value=2**63 - 1,
        required=False,
        widget=forms.NumberInput(attrs={"placeholder": "Unlimited"}),
        help_text="Enter units still available to order. Leave blank for unlimited stock or enter 0 for sold out.",
    )
    title = forms.CharField(
        max_length=120,
        label="Listing title",
        widget=forms.TextInput(attrs={"placeholder": "e.g. Scimitar · Logistics fit"}),
    )
    category = forms.ChoiceField(choices=Category.choices)
    location = forms.CharField(
        max_length=160,
        label="Delivery location",
        widget=forms.TextInput(attrs={"placeholder": "System, station or meeting point"}),
    )
    description = forms.CharField(
        required=False,
        max_length=10000,
        label="Description or fitting",
        help_text="For packed volume, paste one unit’s EFT fit or Buy All list (item and quantity per line). Include the hull and cargo.",
        widget=forms.Textarea(
            attrs={
                "rows": 6,
                "placeholder": "Paste an EFT fit, a Buy All list or a description.",
            }
        ),
    )

    def __init__(self, *args, teams=None, **kwargs):
        super().__init__(*args, **kwargs)
        if teams is not None:
            self.fields["team"].queryset = teams

    @staticmethod
    def initial_for(listing):
        scale = next(
            key
            for key, factor in [("B", 10**9), ("M", 10**6), ("ISK", 1)]
            if listing.price >= factor or key == "ISK"
        )
        days = listing.delivery_hours % 24 == 0
        return {
            "title": listing.title,
            "stock": listing.stock,
            "category": listing.category,
            "location": listing.location,
            "description": listing.description,
            "scale": scale,
            "amount": format((listing.price / SCALES[scale]).normalize(), "f"),
            "duration": listing.delivery_hours // 24 if days else listing.delivery_hours,
            "unit": "days" if days else "hours",
        }


class RequestForm(forms.Form):
    recipient = forms.ModelChoiceField(
        label="Receiving character",
        queryset=EveCharacter.objects.none(),
        empty_label=None,
        to_field_name="character_id",
    )
    note = forms.CharField(
        required=False,
        max_length=1000,
        label="Note for the seller",
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "Optional delivery instructions"}),
    )
    ticket = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, data=None, *, user, listing=None):
        super().__init__(data)
        self.fields["recipient"].queryset = EveCharacter.objects.filter(
            character_ownership__user=user
        ).order_by("character_name")
        self.initial["recipient"] = user.profile.main_character.character_id
        self.context = [
            user.pk,
            listing.pk if listing else None,
            listing.revision if listing else None,
        ]
        if data is None:
            self.initial["ticket"] = signing.dumps(
                [self.context, order_reference()], salt="aamazon.order"
            )

    def clean_ticket(self):
        try:
            context, reference = signing.loads(
                self.cleaned_data["ticket"], salt="aamazon.order", max_age=86400
            )
        except signing.BadSignature as exc:
            raise ValidationError("This form expired. Reload the page before ordering.") from exc
        if context != self.context:
            raise ValidationError(
                "The listing changed. Reload and review its terms before ordering."
            )
        return reference


class PurchaseForm(RequestForm):
    quantity = forms.IntegerField(min_value=1, max_value=MAX_QUANTITY, initial=1)

    def __init__(self, data=None, *, user, listing):
        super().__init__(data, user=user, listing=listing)
        if listing.stock is not None:
            # The server rechecks the stock under the listing lock at order time.
            self.fields["quantity"].widget.attrs["max"] = min(MAX_QUANTITY, listing.stock)


class ImportForm(RequestForm):
    title = forms.CharField(
        max_length=120,
        label="Request title",
        widget=forms.TextInput(attrs={"placeholder": "e.g. Fleet resupply"}),
    )
    location = forms.CharField(
        max_length=160,
        label="Deliver to",
        widget=forms.TextInput(attrs={"placeholder": "System and station"}),
    )
    items = forms.CharField(
        max_length=20000,
        label="Janice appraisal or item list",
        widget=forms.Textarea(
            attrs={
                "rows": 7,
                "placeholder": "https://janice.e-351.com/a/…\n\nor paste items and quantities, one per line",
            }
        ),
    )

    def clean_items(self):
        items = self.cleaned_data["items"]
        if re.fullmatch(r"https://janice\.e-351\.com/a/[a-zA-Z0-9_-]{1,100}/?", items):
            self.cleaned_data["janice_url"] = items
            return ""
        if re.search(r"://|janice\.|www\.", items, re.IGNORECASE) or not any(
            c.isalpha() for c in items
        ):
            raise ValidationError(
                "Use a single https://janice.e-351.com/a/… link or paste item names and quantities."
            )
        return items
