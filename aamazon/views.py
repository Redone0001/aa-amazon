from allianceauth.authentication.decorators import permissions_required
from allianceauth.impersonate.decorators import not_while_impersonating
from django.apps import apps
from django.contrib import messages
from django.contrib.auth.decorators import permission_required
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.crypto import salted_hmac
from django.views.decorators.http import require_http_methods, require_POST
from esi.decorators import token_required
from kombu.exceptions import OperationalError

from . import contracts, discord, orders, preferences, sales
from .forms import ImportForm, ListingForm, PurchaseForm, TermsForm
from .models import (
    Category,
    ContractSource,
    ImporterRegistration,
    Listing,
    MarketSettings,
    NotificationPreference,
    Order,
    Status,
    StockWatch,
)
from .tasks import check_source

access = permission_required("aamazon.basic_access", raise_exception=True)
seller_only = permission_required(("aamazon.basic_access", "aamazon.sell"), raise_exception=True)
importer_only = permission_required(
    ("aamazon.basic_access", "aamazon.import_goods"), raise_exception=True
)
fulfiller = permissions_required(("aamazon.sell", "aamazon.import_goods"), raise_exception=True)


def page(request, template, title, section, **context):
    if request.user.has_perm("aamazon.import_goods"):
        context["import_count"] = unquoted(request.user).count()
    return render(
        request,
        f"aamazon/{template}.html",
        {
            "title": title,
            "section": section,
            "fulfiller": orders.can_fulfill(request.user),
            **context,
        },
    )


def paginate(request, objects):
    return Paginator(objects, 20).get_page(request.GET.get("page"))


def discord_server():
    if apps.is_installed("aadiscordmultiverse"):
        return MarketSettings.get_solo().discord_guild_id


@access
@not_while_impersonating
@require_http_methods(["GET", "POST"])
def notifications(request):
    user = request.user
    settings = NotificationPreference.objects.filter(user=user).first()
    choices = settings.overrides if settings else {}
    revision = settings.revision if settings else 0
    guild_id = discord_server()
    seller = orders.can_fulfill(user) or Order.objects.filter(seller=user).exists()
    importer = user.has_perm("aamazon.import_goods")
    groups = list(
        preferences.controls(
            preferences.sections(seller=seller, importer=importer),
            choices,
            discord_available=bool(guild_id),
        )
    )
    # Detect a page left open across an account, access or server change.
    scope = salted_hmac(
        "aamazon.preferences", f"{user.pk}-{revision}-{seller}-{importer}-{guild_id}"
    ).hexdigest()
    if request.method == "POST":
        if request.POST.get("scope") != scope:
            messages.error(request, "Settings changed. Review your current choices and try again.")
            return redirect("aamazon:notifications")
        fields = {
            column["key"]
            for group in groups
            for row in group["rows"]
            for column in row["columns"]
            if not column["disabled"]
        }
        selected = set(request.POST.getlist("enabled"))
        if request.POST.get("action") != "save" or not selected.issubset(fields):
            raise PermissionDenied
        try:
            preferences.save(user, revision, fields, selected)
        except ValidationError as exc:
            messages.error(request, exc.message)
        else:
            messages.success(request, "Notification preferences saved.")
        return redirect("aamazon:notifications")
    return page(
        request,
        "notifications",
        "Notifications",
        "notifications",
        groups=groups,
        scope=scope,
        discord_enabled=bool(guild_id),
        discord_linked=bool(guild_id and discord.linked_uid(user, guild_id)),
        registered=importer and ImporterRegistration.objects.filter(user=user).exists(),
        watches=StockWatch.objects.filter(user=user)
        .select_related("listing")
        .order_by("listing__title", "pk"),
    )


def unquoted(user):
    return Order.objects.filter(status=Status.REQUESTED, buyer__is_active=True).exclude(buyer=user)


def listings():
    return Listing.objects.select_related("seller__profile__main_character")


def available(user):
    return (
        listings()
        .annotate(watching=Exists(StockWatch.objects.filter(listing_id=OuterRef("pk"), user=user)))
        .filter(active=True, seller__is_active=True, seller__profile__main_character__isnull=False)
    )


@access
def market(request, manage=False):
    if manage and not request.user.has_perm("aamazon.sell"):
        raise PermissionDenied
    items = listings().filter(seller=request.user) if manage else available(request.user)
    query = request.GET.get("q", "").strip()[:120]
    category = request.GET.get("category", "")
    sort = request.GET.get("sort", "")
    if query:
        items = items.filter(
            Q(title__icontains=query)
            | Q(location__icontains=query)
            | Q(seller__profile__main_character__character_name__icontains=query)
        )
    if category in Category.values:
        items = items.filter(category=category)
    if sort in ("price", "-price", "delivery_hours"):
        items = items.order_by(sort, "-updated_at", "-pk")
    return page(
        request,
        "market",
        "My listings" if manage else "Marketplace",
        "listings" if manage else "market",
        items=paginate(request, items),
        manage=manage,
        q=query,
        category=category,
        sort=sort,
        categories=Category.choices,
    )


@seller_only
@not_while_impersonating
@transaction.atomic
def edit_listing(request, pk=None):
    item = (
        get_object_or_404(Listing.objects.select_for_update(), pk=pk, seller=request.user)
        if pk is not None
        else None
    )
    form = ListingForm(
        request.POST if request.method == "POST" else None,
        initial=ListingForm.initial_for(item) if item else {},
    )
    if item and request.method == "POST":
        try:
            orders.check_revision(item, request.POST.get("revision"))
            # A purchase or cancellation can change the count without changing the terms.
            if request.POST.get("previous_stock", "") != (
                "" if item.stock is None else str(item.stock)
            ):
                raise ValidationError(
                    "Stock changed while you were editing. Review the current count before saving."
                )
        except ValidationError as exc:
            messages.error(request, exc.message)
            return redirect("aamazon:edit", pk)
    if form.is_valid():
        if item:
            item.revision += 1
        else:
            item = Listing(seller=request.user)
        for field in (
            "title",
            "category",
            "description",
            "location",
            "price",
            "delivery_hours",
            "stock",
        ):
            setattr(item, field, form.cleaned_data[field])
        item.save()
        if pk:
            orders.stock_changed(item)
        messages.success(request, "Listing updated." if pk else "Listing published.")
        return redirect("aamazon:listings")
    return page(
        request,
        "listing",
        "Edit listing" if item else "New listing",
        "listings",
        form=form,
        item=item,
    )


@seller_only
@not_while_impersonating
@require_POST
@transaction.atomic
def toggle_listing(request, pk):
    item = get_object_or_404(Listing.objects.select_for_update(), pk=pk, seller=request.user)
    try:
        orders.check_revision(item, request.POST.get("revision"))
    except ValidationError as exc:
        messages.error(request, exc.message)
    else:
        item.active = not item.active
        item.revision += 1
        item.save()
        orders.stock_changed(item)
        messages.success(
            request,
            "Listing published."
            if item.active
            else "Listing paused. Existing orders are unchanged.",
        )
    return redirect("aamazon:listings")


@seller_only
@not_while_impersonating
@require_http_methods(["GET", "POST"])
@transaction.atomic
def delete_listing(request, pk):
    items = Listing.objects.filter(seller=request.user)
    if request.method == "POST":
        items = items.select_for_update()
    item = get_object_or_404(items, pk=pk)
    open_orders = item.order_set.filter(status__in=sales.PIPELINE).count()
    if request.method == "POST":
        if request.POST.get("confirm") != "delete":
            raise PermissionDenied
        try:
            orders.check_revision(item, request.POST.get("revision"))
            if request.POST.get("open_orders") != str(open_orders):
                raise ValidationError("The number of open orders changed. Review before deleting.")
        except ValidationError as exc:
            messages.error(request, exc.message)
            return redirect("aamazon:delete", pk)
        orders.remove_listing(item)
        messages.success(request, "Listing deleted. Existing orders are unchanged.")
        return redirect("aamazon:listings")
    return page(
        request, "delete_listing", "Delete listing", "listings", item=item, open_orders=open_orders
    )


@access
@not_while_impersonating
@require_POST
@transaction.atomic
def watch_stock(request, pk):
    item = get_object_or_404(Listing.objects.select_for_update(), pk=pk)
    if item.seller_id == request.user.pk:
        raise PermissionDenied
    action = request.POST.get("action")
    if action == "unwatch":
        StockWatch.objects.filter(listing=item, user=request.user).delete()
        messages.success(request, "Stock alert cancelled.")
    elif action == "watch":
        if (
            not item.active
            or not item.seller.is_active
            or not item.seller.profile.main_character_id
        ):
            messages.info(request, "This listing is no longer available.")
            return redirect("aamazon:market")
        if not item.sold_out:
            messages.info(request, "This listing is already back in stock.")
            return redirect("aamazon:checkout", item.pk)
        StockWatch.objects.get_or_create(listing=item, user=request.user)
        messages.success(request, "Stock alert saved. Choose where to receive it in Notifications.")
    else:
        raise PermissionDenied
    if request.POST.get("source") == "notifications":
        return redirect("aamazon:notifications")
    if request.POST.get("source") == "checkout" and item.active:
        return redirect("aamazon:checkout", item.pk)
    return redirect("aamazon:market")


@access
@not_while_impersonating
def checkout(request, pk=None):
    item = get_object_or_404(available(request.user), pk=pk) if pk is not None else None
    if item and item.seller_id == request.user.pk:
        raise PermissionDenied
    form_class = PurchaseForm if item else ImportForm
    form = form_class(
        request.POST if request.method == "POST" else None, user=request.user, listing=item
    )
    if form.is_valid():
        try:
            order = orders.place_order(request.user, form.cleaned_data, item)
        except ValidationError as exc:
            form.add_error(None, exc)
            if item:
                item.refresh_from_db(fields=["stock"])
                if item.stock is not None:
                    form.fields["quantity"].widget.attrs["max"] = min(
                        form.fields["quantity"].max_value, item.stock
                    )
        else:
            messages.success(
                request, "Order placed." if item else "Request sent to the import desk."
            )
            return redirect("aamazon:order", order.pk)
    return page(
        request,
        "checkout",
        ("Sold out" if item.sold_out else "Place order") if item else "Request import",
        "market" if item else "orders",
        item=item,
        form=form,
        policy=MarketSettings.get_solo(),
    )


@seller_only
def summary(request):
    totals, rows = sales.summary(request.user)
    items = paginate(request, rows)
    for row in items:
        row["cells"] = sales.breakdown(row)
    return page(
        request,
        "summary",
        "Sales summary",
        "summary",
        items=items,
        totals=totals,
        columns=sales.COLUMNS,
    )


@access
def order_list(request, desk=False):
    user = request.user
    role = request.GET.get("role", "")
    status = request.GET.get("status", "")
    query = request.GET.get("q", "").strip()[:120]
    selection = {}
    if desk:
        if not user.has_perm("aamazon.import_goods"):
            raise PermissionDenied
        items = unquoted(user).order_by("created_at", "pk")
    else:
        items = Order.objects.filter(Q(buyer=user) | Q(seller=user))
        if role == "buyer":
            items = items.filter(buyer=user)
        elif role == "seller":
            items = items.filter(seller=user)
            listing = request.GET.get("listing", "")
            if (
                listing.isascii()
                and listing.isdigit()
                and len(listing) <= 19
                and int(listing) < 2**63
            ):
                selection = {"listing": listing}
                items = items.filter(listing_id=listing)
            elif request.GET.get("item") and request.GET.get("category"):
                selection = {
                    "item": request.GET["item"][:120],
                    "category": request.GET["category"][:12],
                }
                items = items.filter(
                    listing__isnull=True, title=selection["item"], category=selection["category"]
                )
        if status in Status.values:
            items = items.filter(status=status)
        elif status in sales.GROUPS:
            items = items.filter(status__in=sales.GROUPS[status])
    if query:
        items = items.filter(
            Q(title__icontains=query)
            | Q(reference__icontains=query)
            | Q(recipient_name__icontains=query)
            | Q(seller_name__icontains=query)
            | Q(location__icontains=query)
        )
    return page(
        request,
        "orders",
        "Import desk" if desk else "My orders",
        "desk" if desk else "orders",
        items=paginate(request, items),
        desk=desk,
        registered=desk and ImporterRegistration.objects.filter(user=user).exists(),
        discord_enabled=desk and bool(discord_server()),
        role=role,
        status=status,
        q=query,
        statuses=Status.choices,
        selection=selection,
    )


@importer_only
@not_while_impersonating
@require_POST
def importer_registration(request):
    action = request.POST.get("action")
    if action == "register":
        ImporterRegistration.objects.get_or_create(user=request.user)
        messages.success(request, "Registered for new import requests.")
    elif action == "unregister":
        ImporterRegistration.objects.filter(user=request.user).delete()
        messages.success(request, "New import alerts are off. You can still quote requests.")
    else:
        raise PermissionDenied
    return redirect("aamazon:desk")


@importer_only
def review_request(request, pk):
    """A different importer may already have quoted by the time an alert is opened."""
    if orders.visible_orders(request.user).filter(pk=pk, category="import").exists():
        return redirect("aamazon:order", pk)
    messages.info(request, "This request is no longer available for a quote.")
    return redirect("aamazon:desk")


@access
def order_detail(request, pk, form=None):
    order = get_object_or_404(orders.visible_orders(request.user), pk=pk)
    buyer = order.buyer_id == request.user.pk
    seller = order.seller_id == request.user.pk
    quoting = not buyer and order.status == Status.REQUESTED
    return page(
        request,
        "order",
        order.reference,
        "desk" if quoting else "orders",
        order=order,
        buyer=buyer,
        seller=seller,
        quoting=quoting,
        form=form or TermsForm(),
        connected=seller
        and ContractSource.objects.filter(seller=request.user, token__isnull=False).exists(),
        policy=MarketSettings.get_solo(),
    )


@access
@not_while_impersonating
@require_POST
def update_order(request, pk):
    action = request.POST.get("action")
    terms = None
    if action == "quote":
        form = TermsForm(request.POST)
        if not form.is_valid():
            return order_detail(request, pk, form=form)
        terms = form.cleaned_data
    try:
        orders.change_order(request.user, pk, request.POST.get("revision"), action, terms)
    except ValidationError as exc:
        messages.error(request, exc.message)
    else:
        messages.success(request, "Order updated.")
        if action == "release":
            return redirect("aamazon:orders")
    return redirect("aamazon:order", pk)


@access
@fulfiller
def sources(request):
    return page(
        request,
        "sources",
        "Contract sync",
        "sources",
        sources=ContractSource.objects.filter(seller=request.user),
    )


def connect(request, token, corporate):
    contracts.register_source(request.user, token, corporate)
    messages.success(request, "Source connected. Use Check now to verify ESI access.")
    return redirect("aamazon:sources")


@access
@fulfiller
@not_while_impersonating
@token_required(scopes=[contracts.CHARACTER_SCOPE], new=True)
def add_character(request, token):
    return connect(request, token, False)


@access
@fulfiller
@not_while_impersonating
@token_required(scopes=[contracts.CORPORATION_SCOPE], new=True)
def add_corporation(request, token):
    return connect(request, token, True)


@access
@fulfiller
@not_while_impersonating
@require_POST
def manage_source(request, pk):
    source = get_object_or_404(ContractSource, seller=request.user, pk=pk)
    if request.POST.get("action") == "disconnect":
        source.delete()
        messages.success(request, "Source disconnected from AAmazon.")
    elif request.POST.get("action") == "check":
        key = f"aamazon.check.{source.pk}"
        if cache.add(key, 1, timeout=60):
            try:
                check_source.delay(source.pk)
            except OperationalError:
                cache.delete(key)
                messages.error(
                    request, "The task queue is unavailable. Try again in a few minutes."
                )
            else:
                messages.info(request, "Check queued. Refresh in a moment to see the result.")
        else:
            messages.info(request, "A check was recently queued. Please wait a minute.")
    else:
        raise PermissionDenied
    return redirect("aamazon:sources")
