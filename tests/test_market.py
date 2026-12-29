from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from allianceauth.notifications.models import Notification
from django.test import Client

from aamazon.forms import ListingForm, TermsForm
from aamazon.models import ImporterRegistration, Listing, MarketSettings, Order, Status
from aamazon.templatetags.aamazon import contract_isk, duration, exact_isk, isk

from .helpers import add_character, path, pilot

pytestmark = pytest.mark.django_db

TERMS = dict(amount="1.25", scale="B", duration=2, unit="days")
LISTING = TERMS | dict(
    title="Guardian", category="ship", location="Amarr", description="[Guardian, Fleet]"
)


def checkout(client, item, buyer, **changes):
    url = path("checkout", item.pk)
    ticket = client.get(url).context["form"].initial["ticket"]
    return (
        dict(ticket=ticket, quantity="2", recipient=buyer.profile.main_character.character_id)
        | changes
    )


def transition(client, order, action, **data):
    response = client.post(
        path("update", order.pk), {"action": action, "revision": order.revision} | data
    )
    order.refresh_from_db()
    return response


def test_access_and_real_aa_theme(client, buyer, seller, importer, listing):
    assert client.get(path("market")).status_code == 302
    client.force_login(pilot("Visitor", 999))
    assert client.get(path("market")).status_code == 403
    client.force_login(buyer)
    response = client.get(path("market"))
    assert response.status_code == 200
    assert b"flatly/bootstrap.min.css" in response.content
    assert b'aria-label="AAmazon"' in response.content
    assert listing.title.encode() in response.content
    for name in ("sources", "listings", "new", "desk", "add_character", "add_corporation"):
        assert client.get(path(name)).status_code == 403
    client.force_login(seller)
    for name in ("market", "orders", "listings", "new", "import", "sources"):
        assert client.get(path(name)).status_code == 200
    assert client.get(path("checkout", listing.pk)).status_code == 403
    assert client.get(path("desk")).status_code == 403
    client.force_login(importer)
    assert client.get(path("desk")).status_code == 200
    assert client.get(path("sources")).status_code == 200
    assert client.get(path("new")).status_code == 403


@pytest.mark.parametrize(
    ("amount", "scale", "expected"),
    [
        ("0.01", "ISK", "0.01"),
        ("1.23456789", "M", "1234567.89"),
        ("0.00000000001", "B", "0.01"),
        ("1.25", "B", "1250000000"),
    ],
)
def test_precise_price_and_edit(amount, scale, expected):
    form = TermsForm(TERMS | dict(amount=amount, scale=scale))
    assert form.is_valid()
    assert form.cleaned_data["price"] == Decimal(expected)
    assert form.cleaned_data["delivery_hours"] == 48
    initial = ListingForm.initial_for(Listing(price=Decimal(expected), delivery_hours=48))
    edit = TermsForm(initial)
    assert edit.is_valid() and edit.cleaned_data["price"] == Decimal(expected)
    assert isk(1250000000) == "1.25 B ISK"
    assert isk(12300000) == "12.3 M ISK"
    assert exact_isk(Decimal("1000.05")) == "1,000.05 ISK"
    assert contract_isk(Decimal(expected)) == expected
    assert duration(24) == "1 day" and duration(7) == "7 hours"


def test_contract_copy_uses_chosen_alt_and_saved_total(client, listing, buyer, seller):
    alt = add_character(buyer, "Pilot O'Neil", 99002001)
    listing.price = Decimal("123456789.02")
    listing.save()
    client.force_login(buyer)
    values = checkout(client, listing, buyer, recipient=alt.character_id, quantity="3")
    client.post(path("checkout", listing.pk), values)
    order = Order.objects.get()
    listing.price = Decimal("1000")
    listing.save()
    assert b"To Pilot O&#x27;Neil" in client.get(path("orders")).content
    client.force_login(seller)
    for url in (path("orders") + "?role=seller", path("order", order.pk)):
        html = client.get(url).content.decode()
        assert 'data-copy="Pilot O&#x27;Neil"' in html
        assert 'data-copy="370370367.06"' in html
        assert 'data-copy="3000"' not in html
    assert f'data-copy="{order.reference}"' in html


@pytest.mark.parametrize(
    "changes",
    [
        {"amount": 0},
        {"amount": -4},
        {"amount": "0.001", "scale": "ISK"},
        {"amount": "NaN"},
        {"amount": "10000"},
        {"duration": 0},
        {"duration": 366},
        {"scale": "x"},
        {"unit": "years"},
    ],
)
def test_reject_bad_terms(changes):
    assert not TermsForm(TERMS | changes).is_valid()


def test_create_edit_pause_permissions_search_and_stale_price(client, seller, buyer):
    client.force_login(seller)
    assert client.post(path("new"), LISTING).status_code == 302
    item = Listing.objects.get()
    assert item.price == 1250000000 and item.seller == seller
    assert (
        client.get(path("market"), {"q": "amarr", "category": "ship"})
        .context["items"]
        .paginator.count
        == 1
    )
    assert not client.get(path("market"), {"q": "foo"}).context["items"]
    client.force_login(buyer)
    data = checkout(client, item, buyer)
    client.force_login(pilot("Other", 100, "sell", "basic_access"))
    assert client.post(path("edit", item.pk), LISTING).status_code == 404
    assert client.post(path("toggle", item.pk)).status_code == 404
    client.force_login(seller)
    assert client.get(path("edit", item.pk)).status_code == 200
    client.post(path("edit", item.pk), LISTING | dict(amount=2, revision=1))
    item.refresh_from_db()
    assert item.price == 2000000000
    client.force_login(buyer)
    assert b"listing changed" in client.post(path("checkout", item.pk), data).content
    assert not Order.objects.exists()
    client.force_login(seller)
    assert client.get(path("toggle", item.pk)).status_code == 405
    client.post(path("toggle", item.pk), {"revision": item.revision})
    assert not client.get(path("market")).context["items"]
    assert client.get(path("listings")).context["items"]
    client.force_login(buyer)
    assert client.post(path("checkout", item.pk), data).status_code == 404


def test_purchase_snapshot_alt_idempotent_and_notification(
    client, buyer, listing, django_capture_on_commit_callbacks
):
    client.force_login(buyer)
    alt = add_character(buyer, "Alt", 111222)
    data = checkout(
        client, listing, buyer, recipient=alt.character_id, price="0", delivery_hours="0"
    )
    url = path("checkout", listing.pk)
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(url, data)
        client.post(url, data)
    order = Order.objects.get()
    assert response.url == path("order", order.pk)
    assert Notification.objects.get(user=listing.seller).title.endswith(order.reference)
    assert order.recipient_id == alt.character_id
    assert order.total == 250000000
    assert order.due_at == order.committed_at + timedelta(hours=6)
    assert order.withdraw_at == order.due_at + timedelta(hours=48)
    Listing.objects.filter(pk=listing.pk).update(title="Changed", price=1)
    order.refresh_from_db()
    assert order.title == "Scimitar" and order.total == 250000000
    assert b"Withdrawal available" in client.get(response.url).content


def test_reject_forged_checkout_and_csrf(client, buyer, listing):
    client.force_login(buyer)
    data = checkout(client, listing, buyer)
    url = path("checkout", listing.pk)
    for forged in (
        {"quantity": -1},
        {"quantity": 0},
        {"recipient": listing.seller.profile.main_character.character_id},
        {"ticket": "wrong"},
        {"quantity": 10001},
    ):
        assert client.post(url, data | forged).context["form"].errors
    assert not Order.objects.exists()
    protected = Client(enforce_csrf_checks=True)
    protected.force_login(buyer)
    assert protected.post(url, data).status_code == 403


def test_withdrawal_exact_boundary_and_custom_policy(client, buyer, listing):
    MarketSettings.objects.create(withdrawal_grace_hours=3)
    client.force_login(buyer)
    client.post(path("checkout", listing.pk), checkout(client, listing, buyer))
    order = Order.objects.get()
    assert order.withdraw_at == order.due_at + timedelta(hours=3)
    MarketSettings.objects.update(withdrawal_grace_hours=0)
    with patch(
        "django.utils.timezone.now", return_value=order.withdraw_at - timedelta(microseconds=1)
    ):
        transition(client, order, "withdraw")
        assert order.status == Status.OPEN
    with patch("django.utils.timezone.now", return_value=order.withdraw_at):
        transition(client, order, "withdraw")
        assert order.status == Status.WITHDRAWN
    assert transition(client, order, "confirm").status_code == 403


def test_direct_trade_and_privacy(client, buyer, seller, importer, order):
    client.force_login(importer)
    assert client.get(path("order", order.pk)).status_code == 404
    assert transition(client, order, "confirm").status_code == 404
    client.force_login(seller)
    assert b"Send an item exchange" in client.get(path("order", order.pk)).content
    assert transition(client, order, "confirm").status_code == 403
    assert transition(client, order, "withdraw").status_code == 403
    transition(client, order, "request_confirmation")
    assert order.status == Status.OPEN and order.confirmation_requested
    client.force_login(buyer)
    assert b"confirm a direct trade" in client.get(path("order", order.pk)).content
    transition(client, order, "confirm")
    assert order.status == Status.COMPLETED and order.completed_at
    assert order.events.first().actor == "Buyer Pilot"
    assert transition(client, order, "decline").status_code == 403


def request_import(client, buyer, items):
    client.force_login(buyer)
    ticket = client.get(path("import")).context["form"].initial["ticket"]
    return client.post(
        path("import"),
        dict(
            items=items,
            recipient=buyer.profile.main_character.character_id,
            ticket=ticket,
            title="Cargo",
            location="Jita",
        ),
    )


def test_registration_is_opt_in_and_permission_gated(client, buyer, seller, importer):
    url = path("importer_registration")
    for user in [buyer, seller, pilot("No access", 993, "import_goods")]:
        client.force_login(user)
        assert client.post(url, {"action": "register"}).status_code == 403
    client.force_login(importer)
    assert b"Register as importer" in client.get(path("desk")).content
    assert client.get(url).status_code == 405
    assert client.post(url, {"action": "other"}).status_code == 403
    protected = Client(enforce_csrf_checks=True)
    protected.force_login(importer)
    assert protected.post(url, {"action": "register"}).status_code == 403
    with patch("allianceauth.impersonate.decorators.is_impersonating", return_value=True):
        assert client.post(url, {"action": "register"}).url != path("desk")
    assert not ImporterRegistration.objects.exists()
    before = importer.get_all_permissions()
    for _ in range(2):
        assert client.post(url, {"action": "register", "user": seller.pk}).url == path("desk")
    assert ImporterRegistration.objects.get().user == importer
    page = client.get(path("desk"))
    assert b"Unregister" in page.content and b"Discord DMs" not in page.content
    for _ in range(2):
        assert client.post(url, {"action": "unregister"}).url == path("desk")
    assert not ImporterRegistration.objects.exists()
    assert client.get(path("desk")).wsgi_request.user.get_all_permissions() == before


def test_import_alerts_without_discord(
    client, buyer, seller, importer, django_capture_on_commit_callbacks
):
    # Importer access may come through an AA group as well as a direct permission.
    from django.contrib.auth.models import Group

    second = pilot("Other importer", 991, "basic_access", "sell")
    group = Group.objects.create(name="Importers")
    group.permissions.add(importer.user_permissions.get(codename="import_goods"))
    second.groups.add(group)
    for user in (importer, second):
        client.force_login(user)
        assert client.post(path("importer_registration"), {"action": "register"}).status_code == 302
    client.force_login(buyer)
    ticket = client.get(path("import")).context["form"].initial["ticket"]
    data = dict(
        items="Tritanium 350",
        title="Cargo",
        location="Amarr",
        note="Private note",
        ticket=ticket,
        recipient=buyer.profile.main_character.character_id,
    )
    with django_capture_on_commit_callbacks(execute=True):
        assert client.post(path("import"), data).status_code == 302
        assert client.post(path("import"), data).status_code == 302
        assert not Notification.objects.exists()
    request = Order.objects.get()
    url = path("review_request", request.pk)
    assert Notification.objects.count() == 2
    for user in (importer, second):
        alert = Notification.objects.get(user=user)
        assert "New import request" in alert.title and request.reference in alert.title
        assert url in alert.message and "Tritanium" not in alert.message
        assert "Private note" not in alert.message
    client.force_login(seller)
    assert client.get(url).status_code == 403
    client.force_login(second)
    assert client.get(url).url == path("order", request.pk)
    client.post(path("importer_registration"), {"action": "unregister"})
    assert transition(client, request, "quote", **TERMS).status_code == 302
    client.force_login(importer)
    assert client.get(path("order", request.pk)).status_code == 404
    assert client.get(url).url == path("desk")
    with django_capture_on_commit_callbacks(execute=True):
        request_import(client, buyer, "Tritanium 700")
    assert Notification.objects.filter(user=importer).count() == 2
    assert Notification.objects.filter(user=second).count() == 1


def test_no_import_alert_for_own_request_or_lost_access(
    client, importer, seller, django_capture_on_commit_callbacks
):
    inactive = pilot("Inactive", 992, "basic_access", "import_goods")
    inactive.is_active = False
    inactive.save()
    for user in (importer, seller, inactive, pilot("Lost access", 997, "import_goods")):
        ImporterRegistration.objects.create(user=user)
    with django_capture_on_commit_callbacks(execute=True):
        request_import(client, importer, "Tritanium 300")
    assert Order.objects.get().buyer == importer
    assert not Notification.objects.exists()


@pytest.mark.parametrize(
    "items", ["https://janice.e-351.com/a/Ab23cD", "Tritanium\t5000\nMorphite  200"]
)
def test_import_quote_acceptance_and_timing(client, buyer, seller, importer, items):
    assert request_import(client, buyer, items).status_code == 302
    order = Order.objects.get()
    assert (order.janice_url or order.description) == items
    assert order.can_withdraw and order.total is None
    client.force_login(seller)
    assert transition(client, order, "quote", **TERMS).status_code == 404
    client.force_login(importer)
    assert b"Quote this import" in client.get(path("order", order.pk)).content
    assert b"Cargo" in client.get(path("desk")).content
    assert transition(client, order, "quote", amount="-1").status_code == 200
    transition(client, order, "quote", **TERMS)
    assert order.status == Status.QUOTED and order.total == 1250000000 and order.seller == importer
    assert order.due_at is None and order.can_withdraw
    assert transition(client, order, "accept").status_code == 403
    client.force_login(pilot("Second importer", 222, "basic_access", "import_goods"))
    assert transition(client, order, "quote", **TERMS).status_code == 404
    client.force_login(buyer)
    assert b"Accept quote" in client.get(path("order", order.pk)).content
    transition(client, order, "accept")
    assert order.status == Status.OPEN and not order.can_withdraw
    assert order.due_at == order.committed_at + timedelta(days=2)
    assert order.withdraw_at == order.due_at + timedelta(hours=48)


def test_quote_release_reoffer_and_withdraw_before_commit(client, buyer, importer):
    request_import(client, buyer, "Damage Control II\t3")
    order = Order.objects.get()
    client.force_login(importer)
    transition(client, order, "quote", **TERMS)
    original_revision = order.revision
    client.force_login(buyer)
    transition(client, order, "release")
    assert order.status == Status.REQUESTED and order.seller is None and order.total is None
    client.force_login(importer)
    transition(client, order, "quote", **(TERMS | {"amount": "2"}))
    client.force_login(buyer)
    transition(client, order, "accept", revision=original_revision)
    assert order.status == Status.QUOTED
    transition(client, order, "withdraw")
    assert order.status == Status.WITHDRAWN


@pytest.mark.parametrize(
    "items", ["", "https://janice.e-351.com.example/a/ABC", "http://localhost/x", "123"]
)
def test_invalid_appraisal(client, buyer, items):
    assert "items" in request_import(client, buyer, items).context["form"].errors
    assert not Order.objects.exists()


def test_solo_grace_policy_admin_and_zero_hour_cutoff(client, listing, buyer, admin_user):
    from django.urls import reverse

    client.force_login(admin_user)
    settings_url = reverse("admin:aamazon_marketsettings_change")
    assert client.get(settings_url).status_code == 200
    assert (
        client.post(settings_url, {"withdrawal_grace_hours": "-1", "_save": "Save"}).status_code
        == 200
    )
    assert MarketSettings.get_solo().withdrawal_grace_hours == 48
    assert (
        client.post(settings_url, {"withdrawal_grace_hours": "0", "_save": "Save"}).status_code
        == 302
    )
    client.force_login(buyer)
    client.post(path("checkout", listing.pk), checkout(client, listing, buyer))
    order = Order.objects.get()
    assert order.withdraw_at == order.due_at


def test_importer_cannot_quote_own_order_or_see_other_sales(client, importer, order):
    request_import(client, importer, "Tritanium 300")
    own = Order.objects.get(buyer=importer)
    assert transition(client, own, "quote", **TERMS).status_code == 403
    assert not client.get(path("desk")).context["items"]
    assert order not in client.get(path("orders")).context["items"]
    assert client.get(path("order", order.pk)).status_code == 404


def test_lost_selling_permissions_cannot_take_new_orders(client, listing, buyer, seller):
    client.force_login(buyer)
    data = checkout(client, listing, buyer)
    seller.user_permissions.clear()
    response = client.post(path("checkout", listing.pk), data)
    assert b"seller is no longer available" in response.content
    assert not Order.objects.exists()


def test_order_filters_and_decline_after_revision_change(client, order, seller):
    client.force_login(seller)
    assert not client.get(path("orders"), {"role": "buyer"}).context["items"]
    assert (
        order
        in client.get(path("orders"), {"role": "seller", "q": order.reference}).context["items"]
    )
    transition(client, order, "request_confirmation")
    transition(client, order, "decline", revision=1)
    assert order.status == Status.OPEN
    transition(client, order, "decline")
    assert order.status == Status.DECLINED
    assert not client.get(path("orders"), {"status": "open"}).context["items"]


@pytest.mark.parametrize("view", ["market", "listings", "team_listings"])
def test_listing_pagination_keeps_search_and_sort(client, view, seller, buyer, team):
    shared = view == "team_listings"
    url = path(view, team.pk) if shared else path(view)
    Listing.objects.bulk_create(
        [
            Listing(
                title=f"Scimitar {i}",
                seller=None if shared else seller,
                team=team if shared else None,
                category="ship",
                price=i,
                location="Jita",
                delivery_hours=1,
            )
            for i in range(1, 52)
        ]
    )
    client.force_login(buyer if view == "market" else seller)
    filters = {"q": "Scimitar", "category": "ship", "sort": "price"}
    response = client.get(url, filters)
    assert [row.price for row in response.context["items"]] == list(range(1, 51))
    assert b"q=Scimitar&amp;category=ship&amp;sort=price&amp;page=2" in response.content
    last = client.get(url, {**filters, "page": 2})
    assert [row.price for row in last.context["items"]] == [51]
    assert b"q=Scimitar&amp;category=ship&amp;sort=price&amp;page=1" in last.content


def test_zero_pk_does_not_create_listing_or_import(client, seller):
    client.force_login(seller)
    assert client.post(path("edit", 0), LISTING).status_code == 404
    assert client.get(path("checkout", 0)).status_code == 404
