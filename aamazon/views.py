from allianceauth.authentication.decorators import permissions_required
from allianceauth.impersonate.decorators import not_while_impersonating
from django.apps import apps
from django.contrib import messages
from django.contrib.auth.decorators import permission_required
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.http import require_http_methods, require_POST
from esi.decorators import token_required
from kombu.exceptions import OperationalError

from . import cart, contracts, discord, fulfillment, orders, preferences, sales, schedules, teams
from .forms import ImportForm, ListingForm, PurchaseForm, TermsForm
from .models import (
    CartLine,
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
BUYER_SESSION = "aamazon_buyer_view"


def in_buyer_view(request):
    """The switch changes navigation only. Deep links to seeder tools still work."""
    return (
        request.session.get(BUYER_SESSION) == request.user.pk
        and teams.for_user(request.user).exists()
    )


@seller_only
@not_while_impersonating
@require_POST
def switch_view(request):
    mode = request.POST.get("view")
    if mode not in ("buyer", "seeder") or not teams.for_user(request.user).exists():
        raise PermissionDenied
    if mode == "buyer":
        request.session[BUYER_SESSION] = request.user.pk
    else:
        request.session.pop(BUYER_SESSION, None)
    url = reverse("aamazon:market")
    if request.GET:
        url += "?" + request.GET.urlencode()
    return redirect(url)


def page(request, template, title, section, **context):
    memberships = list(teams.for_user(request.user))
    if memberships:
        counts = dict(
            Order.objects.filter(team__in=memberships, status=Status.OPEN, seller=None)
            .exclude(buyer=request.user)
            .order_by()
            .values("team_id")
            .annotate(waiting=Count("pk"))
            .values_list("team_id", "waiting")
        )
        for membership in memberships:
            membership.waiting = counts.get(membership.pk, 0)
        context["user_teams"] = memberships
        context["team_inbox"] = max(memberships, key=lambda group: group.waiting)
        context["team_waiting"] = sum(counts.values())
    if request.user.has_perm("aamazon.import_goods"):
        context["import_count"] = unquoted(request.user).count()
    return render(
        request,
        f"aamazon/{template}.html",
        {
            "title": title,
            "section": section,
            "fulfiller": orders.can_fulfill(request.user),
            "cart_count": CartLine.objects.filter(buyer=request.user).count(),
            **context,
        },
    )


def paginate(request, objects, *, per_page=20):
    return Paginator(objects, per_page).get_page(request.GET.get("page"))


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
    schedule = (settings and settings.discord_schedule) or schedules.DEFAULT
    timing = schedules.ScheduleForm(
        request.POST if guild_id and "discord-mode" in request.POST else None, schedule=schedule
    )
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
        if not timing.is_bound or timing.is_valid():
            try:
                preferences.save(
                    user,
                    revision,
                    fields,
                    selected,
                    schedule=timing.schedule() if timing.is_bound else None,
                )
            except ValidationError as exc:
                messages.error(request, exc.message)
            else:
                messages.success(request, "Notification preferences saved.")
            return redirect("aamazon:notifications")
        for group in groups:
            for row in group["rows"]:
                for column in row["columns"]:
                    if not column["disabled"]:
                        column["on"] = column["key"] in selected
    return page(
        request,
        "notifications",
        "Notifications",
        "notifications",
        buyer_view=in_buyer_view(request),
        groups=groups,
        timing=timing,
        next_summary=schedules.next_slot(schedule, timezone.now()) if guild_id else None,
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
    return Listing.objects.select_related("seller__profile__main_character", "team")


def available(user):
    trading = teams.trading_ids(user.pk)
    return (
        listings()
        .annotate(
            watching=Exists(StockWatch.objects.filter(listing_id=OuterRef("pk"), user=user)),
            needs_teammate=Q(team_id__isnull=False) & ~Q(team_id__in=trading),
        )
        .filter(
            Q(seller__is_active=True, seller__profile__main_character__isnull=False)
            | Q(team_id__in=trading)
            | Q(team__in=teams.for_user(user)),
            active=True,
        )
    )


def listing_redirect(team_id):
    if team_id:
        return redirect("aamazon:team_listings", team_id)
    return redirect("aamazon:listings")


@access
def market(request, manage=False, team_pk=None):
    if manage and not request.user.has_perm("aamazon.sell"):
        raise PermissionDenied
    team = None
    buyer_view = not manage and in_buyer_view(request)
    if team_pk is not None:
        team = get_object_or_404(teams.for_user(request.user), pk=team_pk)
        items = listings().filter(team=team)
    elif manage:
        items = listings().filter(seller=request.user)
    elif buyer_view:
        items = available(request.user).exclude(seller=request.user)
    else:
        items = available(request.user).annotate(can_manage=teams.managed_by(request.user))
    query = request.GET.get("q", "").strip()[:120]
    category = request.GET.get("category", "")
    sort = request.GET.get("sort", "")
    if query:
        items = items.filter(
            Q(title__icontains=query)
            | Q(location__icontains=query)
            | Q(team__name__icontains=query)
            | Q(seller__profile__main_character__character_name__icontains=query)
        )
    if category in Category.values:
        items = items.filter(category=category)
    if sort in ("price", "-price", "delivery_hours"):
        items = items.order_by(sort, "-updated_at", "-pk")
    return page(
        request,
        "market",
        team.name if team else ("My listings" if manage else "Marketplace"),
        "team" if team else ("listings" if manage else "market"),
        team=team,
        team_tab="listings",
        items=paginate(request, items.defer("description"), per_page=50),
        manage=manage,
        buyer_view=buyer_view,
        q=query,
        category=category,
        sort=sort,
        categories=Category.choices,
    )


@seller_only
@not_while_impersonating
@transaction.atomic
def edit_listing(request, pk=None, team_pk=None):
    item = (
        get_object_or_404(
            Listing.objects.select_for_update(), teams.managed_by(request.user), pk=pk
        )
        if pk is not None
        else None
    )
    choices = teams.for_user(request.user)
    initial = ListingForm.initial_for(item) if item else {}
    if team_pk is not None:
        initial["team"] = get_object_or_404(choices, pk=team_pk)
    form = ListingForm(
        request.POST if request.method == "POST" else None,
        initial=initial,
        teams=None if item else choices,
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
    duplicate = None
    if form.is_valid():
        team = item.team if item else form.cleaned_data["team"]
        if team:
            # Serialize shared catalogue changes, even when two pilots create the first offer.
            team = get_object_or_404(choices.select_for_update(), pk=team.pk)
            duplicate = teams.matching_offer(team, form.cleaned_data, pk)
            if duplicate:
                form.add_error(
                    "title", "This team already has the same offer. Update its stock instead."
                )
    if form.is_valid():
        if item:
            item.revision += 1
        else:
            item = Listing(team=team) if team else Listing(seller=request.user)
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
        return listing_redirect(item.team_id)
    return page(
        request,
        "listing",
        "Edit listing" if item else "New listing",
        "team" if team_pk or (item and item.team_id) else "listings",
        team=item.team if item else initial.get("team"),
        duplicate=duplicate,
        form=form,
        item=item,
    )


@seller_only
@not_while_impersonating
@require_POST
@transaction.atomic
def toggle_listing(request, pk):
    item = get_object_or_404(
        Listing.objects.select_for_update(), teams.managed_by(request.user), pk=pk
    )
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
    return listing_redirect(item.team_id)


@seller_only
@not_while_impersonating
@require_http_methods(["GET", "POST"])
@transaction.atomic
def delete_listing(request, pk):
    items = Listing.objects.filter(teams.managed_by(request.user))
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
        return listing_redirect(item.team_id)
    return page(
        request,
        "delete_listing",
        "Delete listing",
        "team" if item.team_id else "listings",
        item=item,
        team=item.team,
        open_orders=open_orders,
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
        if not item.active or not teams.available(item, buyer_id=request.user.pk):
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
@require_POST
def add_to_cart(request, pk):
    item = get_object_or_404(available(request.user), pk=pk)
    inline = request.headers.get("Accept") == "application/json"
    try:
        cart.add(request.user, item)
    except ValidationError as exc:
        if inline:
            return JsonResponse({"error": exc.messages[0]}, status=409)
        messages.error(request, exc.messages[0])
    else:
        if inline:
            return JsonResponse({"count": CartLine.objects.filter(buyer=request.user).count()})
        messages.success(request, f"{item.title} added to cart.")
    url = reverse("aamazon:market")
    if request.GET:
        url += "?" + request.GET.urlencode()
    return redirect(url + f"#listing-{pk}")


@access
@not_while_impersonating
@require_http_methods(["GET", "POST"])
def shopping_cart(request):
    data = request.POST if request.method == "POST" else None
    if data is not None:
        try:
            result = cart.submit(request.user, data)
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
        else:
            if result:
                messages.success(request, result)
                if not data.get("remove"):
                    if data.get("action") == "place":
                        return redirect("aamazon:orders")
                    if data.get("action") == "shop":
                        return redirect("aamazon:market")
                return redirect("aamazon:cart")
    review = cart.review(request.user, data)
    if data is not None and review["snapshot"] != data.get("snapshot"):
        review = cart.review(request.user)
    return page(
        request,
        "cart",
        "Shopping cart",
        "cart",
        buyer_view=in_buyer_view(request),
        cart=review,
    )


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
            if item and request.POST.get("action") == "cart":
                cart.add(
                    request.user,
                    item,
                    **{k: form.cleaned_data[k] for k in ("recipient", "quantity", "note")},
                )
                messages.success(request, f"{item.title} added to cart.")
                return redirect("aamazon:cart")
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
        buyer_view=in_buyer_view(request),
        item=item,
        form=form,
        policy=MarketSettings.get_solo(),
    )


@seller_only
def team_queue(request, team_pk):
    team = get_object_or_404(teams.for_user(request.user), pk=team_pk)
    # Identify the buyer by the AA main, never by the private contract recipient.
    items = (
        Order.objects.filter(team=team)
        .annotate(
            buyer_main=F("buyer__profile__main_character__character_name"),
            buyer_corp=F("buyer__profile__main_character__corporation_name"),
        )
        .defer("recipient_name", "recipient_id", "note", "description")
    )
    unclaimed = items.filter(status=Status.OPEN, seller=None).exclude(buyer=request.user).count()
    status = request.GET.get("status", "pipeline")
    if status == "unclaimed":
        items = items.filter(status=Status.OPEN, seller=None).exclude(buyer=request.user)
    elif status in sales.GROUPS:
        items = items.filter(status__in=sales.GROUPS[status])
    elif status in Status.values:
        items = items.filter(status=status)
    listing = request.GET.get("listing", "")
    if listing.isascii() and listing.isdigit() and len(listing) <= 18:
        items = items.filter(listing_id=listing)
    else:
        listing = ""
    query = request.GET.get("q", "").strip()[:120]
    if query:
        items = items.filter(
            Q(title__icontains=query)
            | Q(reference__icontains=query)
            | Q(buyer_main__icontains=query)
            | Q(buyer_corp__icontains=query)
            | Q(seller_name__icontains=query)
            | Q(location__icontains=query)
        )
    return page(
        request,
        "team",
        team.name,
        "team",
        team=team,
        team_tab="queue",
        claims=fulfillment.claim_choices(request.user, team, items),
        items=paginate(request, items.order_by("due_at", "pk")),
        statuses=Status.choices,
        status=status,
        q=query,
        listing=listing,
        unclaimed=unclaimed,
    )


@seller_only
@not_while_impersonating
@require_POST
def bulk_claim(request, team_pk):
    team = get_object_or_404(teams.for_user(request.user), pk=team_pk)
    try:
        revisions = fulfillment.selection(request.user, team, "claim", request.POST)
        claimed = orders.claim_orders(request.user, team.pk, revisions)
    except ValidationError as exc:
        messages.error(request, exc.message)
        return redirect("aamazon:team", team.pk)
    noun = "order" if len(claimed) == 1 else "orders"
    messages.success(request, f"Claimed {len(claimed)} {noun} for delivery.")
    if all(order.category == Category.SERVICE for order in claimed):
        return redirect("aamazon:team", team.pk)
    return redirect("aamazon:deliveries", team.pk)


@seller_only
def deliveries(request, team_pk):
    team = get_object_or_404(teams.for_user(request.user), pk=team_pk)
    return page(
        request,
        "deliveries",
        "My contracts",
        "team",
        team=team,
        team_tab="deliveries",
        cards=fulfillment.deliveries(request.user, team),
        connected=ContractSource.objects.filter(seller=request.user, token__isnull=False).exists(),
    )


@seller_only
@not_while_impersonating
@require_POST
def prepare_contract(request, team_pk):
    team = get_object_or_404(teams.for_user(request.user), pk=team_pk)
    try:
        revisions = fulfillment.selection(request.user, team, "prepare", request.POST)
        group = fulfillment.prepare(request.user, team, revisions)
    except ValidationError as exc:
        messages.error(request, exc.message)
        return redirect("aamazon:deliveries", team.pk)
    messages.success(request, f"Prepared {group.reference}. Create the private contract in EVE.")
    return redirect(reverse("aamazon:deliveries", args=[team.pk]) + "#" + group.reference)


@seller_only
@not_while_impersonating
@require_POST
def claim_order(request, team_pk, pk):
    try:
        orders.claim_order(request.user, team_pk, pk, request.POST.get("revision"))
    except ValidationError as exc:
        messages.error(request, exc.message)
        return redirect("aamazon:team", team_pk)
    messages.success(request, "Order claimed. You’re responsible for delivery.")
    return redirect("aamazon:order", pk)


@seller_only
def summary(request, team_pk=None):
    team = (
        get_object_or_404(teams.for_user(request.user), pk=team_pk) if team_pk is not None else None
    )
    totals, rows = sales.summary(request.user, team=team)
    items = paginate(request, rows)
    for row in items:
        row["cells"] = sales.breakdown(row, team=team)
    return page(
        request,
        "summary",
        "Sales summary",
        "team" if team else "summary",
        team=team,
        team_tab="summary",
        items=items,
        totals=totals,
        columns=sales.COLUMNS,
    )


@access
def order_list(request, desk=False):
    user = request.user
    role = request.GET.get("role", "buyer")
    if role not in ("buyer", "seller", "all"):
        role = "buyer"
    status = request.GET.get("status", "active")
    if status not in (*Status.values, *sales.GROUPS, "history"):
        status = "active"
    history = status in (*sales.HISTORY, "history", "closed")
    group = "history" if history else "active"
    statuses = sales.HISTORY if history else sales.ACTIVE
    query = request.GET.get("q", "").strip()[:120]
    selection = {}
    payment = None
    characters = []
    recipient = None
    has_sales = False
    if desk:
        if not user.has_perm("aamazon.import_goods"):
            raise PermissionDenied
        items = unquoted(user).order_by("created_at", "pk")
    else:
        items = Order.objects.select_related("team", "combined").defer("description", "note")
        has_sales = (
            role != "buyer" or orders.can_fulfill(user) or items.filter(seller=user).exists()
        )
        if role == "buyer":
            items = items.filter(buyer=user)
            if not history:
                payment, characters = sales.purchase_totals(user)
                selected = request.GET.get("recipient")
                recipient = next(
                    (row for row in characters if str(row["recipient_id"]) == selected), None
                )
                if recipient:
                    items = items.filter(recipient_id=recipient["recipient_id"])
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
        else:
            items = items.filter(Q(buyer=user) | Q(seller=user))
        if status in Status.values:
            items = items.filter(status=status)
        else:
            items = items.filter(status__in=sales.GROUPS.get(status, statuses))
    if query:
        items = items.filter(
            Q(title__icontains=query)
            | Q(team__name__icontains=query)
            | Q(combined__reference__icontains=query)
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
        buyer_view=not desk and role == "buyer" and in_buyer_view(request),
        items=paginate(request, items),
        desk=desk,
        registered=desk and ImporterRegistration.objects.filter(user=user).exists(),
        discord_enabled=desk and bool(discord_server()),
        role=role,
        status=status,
        history=history,
        group=group,
        has_sales=has_sales,
        payment=payment,
        characters=characters,
        recipient=recipient,
        filtered=bool(query or recipient or (not desk and (selection or status != group))),
        q=query,
        statuses=[(s.value, s.label) for s in statuses],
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
    order = get_object_or_404(orders.visible_orders(request.user).select_related("combined"), pk=pk)
    buyer = order.buyer_id == request.user.pk
    seller = order.seller_id == request.user.pk
    quoting = not buyer and order.status == Status.REQUESTED
    return page(
        request,
        "order",
        order.reference,
        "desk" if quoting else "orders",
        buyer_view=buyer and in_buyer_view(request),
        order=order,
        member_of_team=seller
        and order.team_id
        and teams.for_user(request.user).filter(pk=order.team_id).exists(),
        members=orders.visible_orders(request.user)
        .filter(combined=order.combined_id)
        .order_by("pk")
        if order.combined_id
        else [],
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
        order = orders.change_order(request.user, pk, request.POST.get("revision"), action, terms)
    except ValidationError as exc:
        messages.error(request, exc.message)
    else:
        messages.success(request, "Order updated.")
        if action == "split" and teams.for_user(request.user).filter(pk=order.team_id).exists():
            return redirect("aamazon:deliveries", order.team_id)
        if action == "release":
            if order.buyer_id != request.user.pk:
                return redirect(reverse("aamazon:orders") + "?role=seller")
            return redirect("aamazon:orders")
        if action == "return_to_team":
            if teams.for_user(request.user).filter(pk=order.team_id).exists():
                return redirect("aamazon:team", order.team_id)
            return redirect(reverse("aamazon:orders") + "?role=seller")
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
