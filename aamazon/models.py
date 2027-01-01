import secrets
from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from solo.models import SingletonModel

MAX_ISK = Decimal("9999999999999.99")
MAX_HOURS = 365 * 24
MAX_QUANTITY = 10000


def order_reference():
    return "AA-" + secrets.token_hex(6).upper()


def combined_reference():
    return "AG-" + secrets.token_hex(6).upper()


class MarketSettings(SingletonModel):
    discord_guild_id = models.PositiveBigIntegerField(
        "Discord Multiverse server",
        null=True,
        blank=True,
        help_text="Send order DMs to the buyer and seller using their activated accounts on this server. Leave blank to disable.",
    )
    withdrawal_grace_hours = models.PositiveIntegerField(
        default=48,
        validators=[MaxValueValidator(MAX_HOURS)],
        help_text="Extra hours after the delivery estimate. Applies to new orders and newly accepted quotes.",
    )

    class Meta:
        verbose_name = "Marketplace settings"

    def __str__(self):
        return "Marketplace settings"


class Category(models.TextChoices):
    SHIP = "ship", "Fitted ship"
    MODULE = "module", "Modules"
    SERVICE = "service", "Service"
    OTHER = "other", "Other"


class NotificationPreference(models.Model):
    """Only exceptions to AAmazon's delivery defaults are stored, per AA account."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="aamazon_notifications",
    )
    overrides = models.JSONField(default=dict)
    discord_schedule = models.JSONField(null=True, blank=True)
    revision = models.PositiveIntegerField(default=0)

    class Meta:
        default_permissions = ()


class DiscordRecipient(models.Model):
    """Superuser-approved DM fallback for a specific Multiverse server."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    guild_id = models.PositiveBigIntegerField(
        "Discord server ID", validators=[MinValueValidator(1)]
    )
    uid = models.PositiveBigIntegerField(
        "Discord user ID",
        validators=[MinValueValidator(1)],
        help_text="Verify ownership first. Applies only to future AAmazon notifications.",
    )
    activated = models.DateTimeField(auto_now=True)

    class Meta:
        default_permissions = ()
        verbose_name = "Discord DM fallback"
        constraints = [
            models.UniqueConstraint(fields=["guild_id", "user"], name="aamazon_guild_recipient"),
            models.UniqueConstraint(fields=["guild_id", "uid"], name="aamazon_guild_uid"),
        ]

    def __str__(self):
        return f"{self.user} · {self.uid}"


class ImporterRegistration(models.Model):
    """One opt-in per AA account, independent of the current main character."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="aamazon_importer",
    )
    registered_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()

    @classmethod
    def for_request(cls, event):
        """Only registrations already active when another buyer submitted the request."""
        return cls.objects.filter(
            registered_at__lte=event.created_at,
            user__is_active=True,
            user__profile__main_character__isnull=False,
        ).exclude(user_id=event.order.buyer_id)


class SeedingTeam(models.Model):
    """Public seller identity for a shared catalogue."""

    name = models.CharField(max_length=80, unique=True)
    group = models.OneToOneField(
        "auth.Group",
        null=True,
        on_delete=models.SET_NULL,
        help_text="Members need AAmazon basic access and seller permission. The team name is public.",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class CurrentListings(models.Manager):
    """Keep retired listings out of all storefront, editing and checkout queries."""

    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


class Listing(models.Model):
    seller = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.CASCADE)
    team = models.ForeignKey(SeedingTeam, null=True, on_delete=models.PROTECT)
    title = models.CharField(max_length=120)
    category = models.CharField(max_length=12, choices=Category)
    description = models.TextField(blank=True, max_length=10000)
    location = models.CharField(max_length=160)
    price = models.DecimalField(
        max_digits=15, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    delivery_hours = models.PositiveIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(MAX_HOURS)]
    )
    active = models.BooleanField(default=True)
    stock = models.PositiveBigIntegerField(null=True, blank=True)
    revision = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, editable=False)

    objects = CurrentListings()
    with_deleted = models.Manager()

    class Meta:
        ordering = ["-updated_at", "-pk"]
        permissions = [
            ("basic_access", "Can use AAmazon and place orders"),
            ("sell", "Can publish listings and sell goods"),
            ("adjust_team_orders", "Can update fits and prices on open team orders"),
            ("import_goods", "Can view and quote import requests"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(price__gt=0, delivery_hours__gt=0), name="aamazon_positive_terms"
            ),
            models.CheckConstraint(
                condition=models.Q(seller__isnull=False, team__isnull=True)
                | models.Q(seller__isnull=True, team__isnull=False),
                name="aamazon_one_listing_owner",
            ),
        ]

    def __str__(self):
        return self.title

    @property
    def seller_name(self):
        if self.team_id:
            return self.team.name
        return self.seller.profile.main_character.character_name

    @property
    def sold_out(self):
        return self.stock == 0


class CartLine(models.Model):
    """One future order. Stock is only reserved when the entire cart checks out."""

    buyer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    listing = models.ForeignKey(Listing, on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(MAX_QUANTITY)]
    )
    recipient_id = models.PositiveBigIntegerField()
    note = models.TextField(blank=True, max_length=1000)

    class Meta:
        default_permissions = ()
        ordering = ["pk"]


class StockWatch(models.Model):
    """A buyer's one-time request for the next available unit of a listing."""

    listing = models.ForeignKey(Listing, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=["listing", "user"], name="aamazon_stock_watch")
        ]


class Status(models.TextChoices):
    REQUESTED = "requested", "Awaiting quote"
    QUOTED = "quoted", "Quote ready"
    OPEN = "open", "In progress"
    SENT = "sent", "Contract sent"
    COMPLETED = "completed", "Completed"
    WITHDRAWN = "withdrawn", "Withdrawn"
    DECLINED = "declined", "Declined"


class CombinedContract(models.Model):
    """A fixed set of orders, prepared for one outgoing item exchange."""

    reference = models.CharField(max_length=15, unique=True, default=combined_reference)
    created_at = models.DateTimeField(auto_now_add=True)
    total = models.DecimalField(max_digits=15, decimal_places=2)
    size = models.PositiveIntegerField(validators=[MinValueValidator(2)])
    contract_id = models.PositiveBigIntegerField(unique=True, null=True)

    class Meta:
        default_permissions = ()


class Order(models.Model):
    reference = models.CharField(
        max_length=15, default=order_reference, unique=True, editable=False
    )
    status = models.CharField(max_length=12, choices=Status, db_index=True)
    revision = models.PositiveIntegerField(default=1)
    buyer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="aamazon_purchases",
        null=True,
        on_delete=models.SET_NULL,
    )
    seller = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="aamazon_sales", null=True, on_delete=models.SET_NULL
    )
    seller_name = models.CharField(max_length=254, blank=True)
    # Snapshot the team independently of the listing and the pilot fulfilling this order.
    team = models.ForeignKey(SeedingTeam, null=True, on_delete=models.PROTECT)
    # When a seeder claimed the order or the current importer took it by quoting.
    claimed_at = models.DateTimeField(null=True)
    recipient_id = models.PositiveBigIntegerField()
    recipient_name = models.CharField(max_length=254)
    listing = models.ForeignKey(Listing, null=True, on_delete=models.SET_NULL)
    # Copy the terms so a listing edit, a change of main or a policy change cannot rewrite an order.
    title = models.CharField(max_length=120)
    category = models.CharField(max_length=12, choices=[*Category.choices, ("import", "Import")])
    location = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    janice_url = models.URLField(blank=True)
    note = models.TextField(blank=True, max_length=1000)
    quantity = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)])
    # Orders placed while unlimited never return units to a later limited stock.
    from_stock = models.BooleanField(default=False, db_default=False)
    unit_price = models.DecimalField(max_digits=15, decimal_places=2, null=True)
    delivery_hours = models.PositiveIntegerField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    committed_at = models.DateTimeField(null=True)
    due_at = models.DateTimeField(null=True)
    withdraw_at = models.DateTimeField(null=True)
    confirmation_requested = models.BooleanField(default=False)
    combined = models.ForeignKey(
        CombinedContract, related_name="orders", null=True, on_delete=models.PROTECT
    )
    contract_id = models.PositiveBigIntegerField(unique=True, null=True)
    contract_expiry = models.DateTimeField(null=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ["-updated_at", "-pk"]
        constraints = [
            models.CheckConstraint(condition=models.Q(quantity__gt=0), name="aamazon_positive_qty"),
            models.CheckConstraint(
                condition=~models.Q(buyer=models.F("seller")), name="aamazon_no_self_order"
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=[Status.REQUESTED, Status.WITHDRAWN])
                | models.Q(
                    unit_price__isnull=False,
                    unit_price__gt=0,
                    delivery_hours__isnull=False,
                    delivery_hours__gt=0,
                ),
                name="aamazon_order_terms",
            ),
        ]

    def __str__(self):
        return f"{self.reference} · {self.title}"

    @property
    def eve_contract_id(self):
        return self.combined.contract_id if self.combined_id else self.contract_id

    @property
    def total(self):
        if self.unit_price is not None:
            return self.quantity * self.unit_price

    @property
    def is_import(self):
        return self.category == "import"

    @property
    def pending_quote(self):
        return self.is_import and self.status == Status.QUOTED

    @property
    def quote_started_at(self):
        # Older pending quotes have no assignment timestamp. Their last change was the quote.
        return self.claimed_at or (self.updated_at if self.pending_quote else None)

    @property
    def is_live(self):
        return self.status in (Status.OPEN, Status.SENT)

    @property
    def needs_seeder(self):
        return bool(self.team_id and not self.seller_id and self.status == Status.OPEN)

    @property
    def can_return_to_team(self):
        return bool(
            self.team_id
            and self.seller_id
            and self.status == Status.OPEN
            and not self.confirmation_requested
            and not self.contract_id
            and not self.combined_id
        )

    @property
    def can_withdraw(self):
        if self.status in (Status.REQUESTED, Status.QUOTED):
            return True
        now = timezone.now()
        if self.status == Status.SENT and self.contract_expiry > now:
            return False
        return self.is_live and self.withdraw_at <= now


class OrderEvent(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="events")
    created_at = models.DateTimeField(auto_now_add=True)
    actor = models.CharField(max_length=254)
    message = models.CharField(max_length=255)
    previous_fit = models.TextField(null=True, editable=False)
    previous_unit_price = models.DecimalField(
        max_digits=15, decimal_places=2, null=True, editable=False
    )

    class Meta:
        ordering = ["-pk"]


class DiscordDelivery(models.Model):
    """One event per recipient. Scheduled events share one private summary when due."""

    class State(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        SKIPPED = "skipped", "Skipped"
        FAILED = "failed", "Failed"

    event = models.ForeignKey(OrderEvent, null=True, on_delete=models.CASCADE)
    restock = models.ForeignKey(Listing, null=True, on_delete=models.CASCADE)
    restocked_at = models.DateTimeField(null=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    guild_id = models.PositiveBigIntegerField()
    kind = models.CharField(max_length=32)
    payload = models.JSONField()
    state = models.CharField(max_length=8, choices=State, default=State.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now, null=True, db_index=True)
    digest_at = models.DateTimeField(null=True, db_index=True)
    digest_key = models.PositiveBigIntegerField(null=True, db_index=True)
    delivered_at = models.DateTimeField(null=True)
    detail = models.CharField(max_length=120, blank=True)

    class Meta:
        default_permissions = ("view",)
        verbose_name = "Discord delivery"
        verbose_name_plural = "Discord deliveries"
        constraints = [
            models.UniqueConstraint(fields=["event", "user"], name="aamazon_one_dm_per_user_event"),
            models.UniqueConstraint(
                fields=["restock", "restocked_at", "user"], name="aamazon_one_dm_per_restock"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    event__isnull=False, restock__isnull=True, restocked_at__isnull=True
                )
                | models.Q(
                    event__isnull=True,
                    restock__isnull=False,
                    restocked_at__isnull=False,
                    kind="RESTOCK",
                ),
                name="aamazon_delivery_source",
            ),
        ]


class ContractSource(models.Model):
    """Seller opt-in. ESI owns and refreshes the credentials."""

    seller = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    token = models.ForeignKey("esi.Token", null=True, on_delete=models.SET_NULL)
    corporate = models.BooleanField()
    entity_id = models.PositiveBigIntegerField()
    name = models.CharField(max_length=254)
    authorized_by = models.CharField(max_length=254)
    last_checked = models.DateTimeField(null=True)
    error = models.CharField(max_length=180, blank=True)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["seller", "corporate", "entity_id"], name="aamazon_source"
            ),
        ]
