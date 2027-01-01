"""Run explicitly with pytest tests/review.py. Uses an isolated AA test site and demo pilots."""

import os
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

import pytest
from django.apps import apps
from django.contrib.auth.models import Group
from django.contrib.staticfiles import finders
from django.db import connections
from django.test import Client
from playwright.sync_api import expect, sync_playwright

from aamazon import contracts, orders
from aamazon.models import (
    ContractSource,
    Listing,
    MarketSettings,
    Order,
    SeedingTeam,
    order_reference,
)
from aamazon.templatetags.aamazon import isk

from .helpers import add_character, contract_for, path, pilot, token_for
from .test_adjustments import grant, revise
from .test_fulfillment import offer, sale
from .test_queue import DEMO_TYPES, busy_queue
from .test_stock import buy

SCREENSHOTS = Path("docs/screenshots")
MOBILE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1"
ROLES = ("basic_access", "sell", "import_goods")


def demo():
    main = pilot("Iris Vale", 90000102, *ROLES)
    main.profile.main_character.corporation_name = "Vale Industries"
    main.profile.main_character.save()
    rhea = pilot("Rhea Kestrel", 90000103, *ROLES)
    orin = pilot("Orin Kale", 90000104, *ROLES)
    mara = pilot("Mara Voss", 90000105, *ROLES)
    fit = """[Scimitar, Shield logistics]
Damage Control II
Power Diagnostic System II
Capacitor Power Relay II
Capacitor Power Relay II

10MN Afterburner II
Large Shield Extender II
Multispectrum Shield Hardener II
Cap Recharger II
Cap Recharger II

Large Remote Shield Booster II x4"""
    goods = [
        (rhea, "Scimitar · Shield logistics", "ship", "Jita IV – Moon 4", 235000000, 6),
        (orin, "Damage Control II · 10 pack", "module", "Amarr VIII", 8500000, 2),
        (mara, "Jump freighter delivery", "service", "Jita to 1DQ1-A", 1250000000, 48),
        (rhea, "Muninn · Fleet fit", "ship", "1DQ1-A", 295000000, 12),
        (orin, "Caldari Fuel Blocks · 10,000", "other", "Jita IV – Moon 4", 184000000, 24),
        (mara, "Multispectrum Shield Hardener II", "module", "Perimeter", 2450000, 3),
        (rhea, "Paladin · Incursion fit", "ship", "Amarr VIII", 3650000000, 72),
        (orin, "Blueprint research", "service", "Perimeter", 45000000, 96),
    ]
    listed = []
    for user, title, kind, location, price, hours in reversed(goods):
        listed.insert(
            0,
            Listing.objects.create(
                seller=user,
                title=title,
                category=kind,
                location=location,
                price=price,
                delivery_hours=hours,
                description=fit if "Scimitar" in title else "Ready for collection.",
            ),
        )
    source = contracts.register_source(rhea, token_for(rhea), False)
    contracts.register_source(main, token_for(main), False)
    contracts.register_source(main, token_for(main, corporate=True), True)

    def purchase(user, item=None, quantity=1, recipient=None):
        return orders.place_order(
            user,
            dict(
                recipient=recipient or user.profile.main_character,
                ticket=order_reference(),
                quantity=quantity,
                note="",
                title="Doctrine resupply",
                location="1DQ1-A",
                items="Damage Control II    10\nScourge Fury Heavy Missile    5000\nNanite Repair Paste    200",
            ),
            item,
        )

    complete = purchase(main, listed[1])
    orders.change_order(main, complete.pk, complete.revision, "confirm")
    sent = purchase(main, listed[3])
    contracts.apply_contract(source, sent.pk, contract_for(source, sent))
    purchase(main, listed[2], recipient=add_character(main, "Vela Nox", 90000107))
    request = purchase(main)
    orders.change_order(
        orin, request.pk, request.revision, "quote", dict(price=156000000, delivery_hours=24)
    )
    open_request = purchase(mara)
    for buyer, index, units in [(mara, 0, 5), (orin, 3, 3), (mara, 6, 1)]:
        sale = purchase(buyer, listed[index], quantity=units)
        orders.change_order(buyer, sale.pk, sale.revision, "confirm")
    purchase(orin, listed[0])
    purchase(mara, listed[3])
    quote_request = purchase(orin)
    orders.change_order(
        rhea,
        quote_request.pk,
        quote_request.revision,
        "quote",
        dict(price=156000000, delivery_hours=24),
    )
    declined = purchase(mara, listed[6])
    orders.change_order(rhea, declined.pk, declined.revision, "decline")
    for index, units in [(0, 5), (1, 0), (3, 4), (4, 28), (6, 1)]:
        listed[index].stock = units
        listed[index].save(update_fields=["stock"])
    return main, rhea, listed[0], open_request, request, sent


def session(pilot):
    client = Client()
    client.force_login(pilot)
    return client.cookies["sessionid"].value


def sync_demo_quote(pk, *, accepted=False):
    """Run the simulated ESI update outside the browser's event loop."""

    def update():
        try:
            order = Order.objects.get(pk=pk)
            source = ContractSource.objects.get(seller_id=order.seller_id, corporate=False)
            early = contract_for(source, order, contract_id=4100043)
            if accepted:
                early.status = "finished"
                early.acceptor_id = order.recipient_id
            assert contracts.apply_contract(source, order.pk, early)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(update).result()


def route_assets(route, origin, logo):
    url = route.request.url
    host = urlparse(url).hostname
    if url.startswith(origin + "/"):
        return route.continue_()
    if host == "images.evetech.net":
        # No real player images for fictional characters.
        return route.fulfill(path=logo[0 if "characters" in url else 1], content_type="image/png")
    if host == "cdnjs.cloudflare.com":
        name = Path(url).name
        if name == "bootstrap.min.css":
            name = Path(url).parent.name + ".css"
        asset = Path(".review/assets") / name
        if asset.is_file():
            return route.fulfill(path=asset, headers={"Access-Control-Allow-Origin": "*"})
        return route.continue_()
    if host in ("fonts.googleapis.com", "fonts.gstatic.com"):
        return route.continue_()
    return route.abort()


def capture_page(page, name, theme, width, height):
    mobile = width < 600
    screenshots = SCREENSHOTS / "darkly" if theme == "darkly" else SCREENSHOTS
    screenshots.mkdir(exist_ok=True, parents=True)
    page.wait_for_load_state("load")
    page.evaluate("document.fonts.ready")
    assert page.locator("html").get_attribute("data-theme") == theme
    assert (
        page.evaluate(
            "getComputedStyle(document.documentElement).getPropertyValue('--bs-primary').trim()"
        )
        == {"flatly": "#2c3e50", "darkly": "#375a7f"}[theme]
    )
    assert page.evaluate("document.fonts.check('900 16px \"Font Awesome 6 Free\"')")
    low_contrast = page.evaluate("""
        () => {
            function luminance(rgb) {
                const [r,g,b] = rgb.match(/\\d+/g).slice(0,3).map(n => n/255)
                    .map(c => c <= .04045 ? c/12.92 : ((c+.055)/1.055)**2.4);
                return r*.2126 + g*.7152 + b*.0722;
            }
            const targets = '.pickup :is(summary, .text-body-secondary, [data-pickup-title], [data-pickup-units], [data-copy-pickup], [data-pickup-count]), .adjust-orders :is(h3, p, label, .small, dt, dd, summary, .btn, strong, .badge, a, .form-check-input, [data-count]), .market-results th, .market-results td, .market-results td .text-body-secondary, .item-list, .copy-reference, .product-icon, .order-state, .btn-outline-primary, .notice-panel a, .delete-link, .delete-panel .btn-danger, .order-switch a, .cart-layout :is(h3, dt, dd, output, label, .small, input, select, summary, .btn, strong), .cart-summary [data-count], .buy-actions .btn, .market-nav .badge, .queue :is(.queue-metrics a, label, select, input, button, .small, summary, .queue-breakdown a, strong, [data-hidden-count]), .delivery-card :is(h4, strong, label, .small, a, .btn, [data-total], .delivery-item > span, .form-check-input)';
            return [...document.querySelectorAll(targets)].filter(el => {
                if (!el.getClientRects().length) return false;
                const style = getComputedStyle(el);
                const checkbox = el.matches('.form-check-input');
                let parent = checkbox ? el.parentElement : el;
                while (parent && getComputedStyle(parent).backgroundColor === 'rgba(0, 0, 0, 0)') {
                    parent = parent.parentElement;
                }
                const bg = luminance(getComputedStyle(parent).backgroundColor);
                const fg = luminance(checkbox ? style.borderTopColor : style.color);
                if (checkbox && (!parseFloat(style.borderTopWidth) ||
                    (el.checked && 1.05 / (luminance(style.backgroundColor) + .05) < 3))) return true;
                return (Math.max(bg,fg)+.05)/(Math.min(bg,fg)+.05) < (checkbox ? 3 : 4.5);
            }).map(el => el.className || el.tagName);
        }
    """)
    assert not low_contrast, (name, low_contrast)
    if name in ("market", "orders", "history", "team-queue", "desk") and width < 1100:
        # Check that table column sizing did not carry over to stacked rows.
        cell = page.locator(".market-results tbody td:first-child").first
        assert cell.evaluate("el => el.clientWidth > el.parentElement.clientWidth * 0.8")
    assert not page.evaluate(
        """() => [...document.querySelectorAll('body,main,.nav-padding,.aamazon,.market-results,.market-panel,.notice-panel')].filter(e => e.clientWidth > 0 && e.scrollWidth > e.clientWidth+1).map(e => e.className)"""
    ), name
    if width != 1024:
        # AA scrolls the content column independently. Capture all fields in long forms.
        page.evaluate("""() => {
            document.activeElement.blur();
            document.querySelectorAll('textarea,.nav-padding').forEach(el => el.scrollTop = 0);
        }""")
        if name in ("team-queue", "team-breakdown", "team-listing-filter", "pickup-large"):
            page.set_viewport_size(
                {"width": width, "height": max(height, 1540 if mobile else 1090)}
            )
        elif not mobile or name != "market":
            content = page.locator(".aamazon").evaluate("el => el.offsetHeight")
            page.set_viewport_size({"width": width, "height": max(height, content + 105)})
        page.screenshot(path=screenshots / f"{name}{'-mobile' if mobile else ''}.png")
        page.set_viewport_size({"width": width, "height": height})


@pytest.mark.parametrize("theme", ["flatly", "darkly"])
@pytest.mark.parametrize(("width", "height"), [(1440, 940), (390, 844), (1024, 840)])
def test_ready_orders(live_server, settings, team, seller, buyer, seeder, theme, width, height):
    settings.DEFAULT_THEME = f"allianceauth.theme.{theme}.auth_hooks.{theme.title()}ThemeHook"
    location = "X-7OMU · Fleet staging"
    recipient = add_character(buyer, "Iris Vale", 90000200)
    delayed = sale(
        seller, buyer, offer(team, "Devoter · Heavy tackle", location, 315000000), recipient
    )
    ready = []
    for title, price, units in [
        ("Svipul · DPS", "95000000.02", 3),
        ("Scimitar · Logistics", "235000000", 1),
        ("Kitsune · ECM", "45000000", 2),
        ("Legion · Fleet tackle", "530000000", 1),
    ]:
        item = offer(team, title, location, Decimal(price))
        item.delivery_hours = 24
        item.save()
        ready.append(sale(seller, buyer, item, recipient, units))
    alt = add_character(buyer, "Long Distance Courier Pilot", 90000201)
    other = offer(
        team,
        "Svipul · Fleet reserve with alternate tackle, spare ammunition and a mobile depot for refitting",
        location,
    )
    other.delivery_hours = 48
    other.save()
    for _ in range(2):
        sale(seller, buyer, other, alt)
    logo = [finders.find(f"allianceauth/icons/favicon-{px}x{px}.png") for px in (96, 32)]
    empty, restricted, key = session(seeder), session(buyer), session(seller)
    url = live_server.url + path("deliveries", team.pk)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        page = browser.new_page(
            viewport={"width": width, "height": height}, user_agent=MOBILE if width < 600 else None
        )
        page.set_default_timeout(6000)
        page.route("**/*", lambda route: route_assets(route, live_server.url, logo))
        page.add_init_script("""Object.defineProperty(navigator, 'clipboard', {value: {
            writeText: async value => { window.copied = value; }
        }})""")
        for token, status in [(empty, 200), (restricted, 403), (key, 200)]:
            page.context.add_cookies(
                [{"name": "sessionid", "value": token, "url": live_server.url}]
            )
            assert page.goto(url).status == status
            if token == empty:
                expect(page.get_by_text("No contracts to prepare")).to_be_visible()
            if token != key:
                expect(page.locator(".delivery-item")).to_have_count(0)
        cards = page.locator(".delivery-card")
        expect(cards).to_have_count(2)
        card = cards.first
        boxes = card.get_by_role("checkbox", name="Include AA-")
        expect(boxes).to_have_count(5)
        expect(card.locator("[data-total]")).to_have_text("1,455,000,000.06 ISK")
        boxes.first.focus()
        page.keyboard.press("Space")
        assert boxes.first.evaluate(
            "el => el.matches(':focus-visible') && parseFloat(getComputedStyle(el).outlineWidth)>=3"
        )
        expect(card.locator("[data-count]")).to_have_text("4 of 5 orders selected · 7 units")
        expect(card.locator("[data-total]")).to_have_text("1,140,000,000.06 ISK")
        expect(card.locator("[data-earliest] span")).to_have_text(
            boxes.nth(1).get_attribute("data-due")
        )
        expect(card.locator(".for-later:visible")).to_have_count(1)
        expect(cards.last.locator("[data-count]")).to_have_text("2 of 2 orders selected · 2 units")
        capture_page(page, "select-orders", theme, width, height)
        card.get_by_role("button", name="Copy combined total").click()
        assert page.evaluate("window.copied") == "1140000000.06"
        card.get_by_role("button", name="Copy selected order IDs").click()
        assert page.evaluate("window.copied") == " ".join(o.reference for o in ready)
        for n in range(1, 4):
            boxes.nth(n).uncheck()
        single = card.get_by_role("link", name=f"Send {ready[-1].reference} separately")
        expect(single).to_have_attribute("href", live_server.url + path("order", ready[-1].pk))
        expect(card.locator("[data-total]")).to_have_text("530,000,000 ISK")
        boxes.last.uncheck()
        expect(single).to_be_hidden()
        expect(card.locator("[data-earliest]")).to_be_hidden()
        expect(card.get_by_role("button", name="Copy selected order IDs")).to_be_disabled()
        expect(card.get_by_role("button", name="Copy combined total")).to_be_disabled()
        submit = card.get_by_role("button", name="Prepare combined contract")
        expect(submit).to_be_disabled()
        for n in range(1, 5):
            card.locator("label").nth(n).click()
        submit.click()
        prepared = cards.filter(has_text="Prepared")
        expect(prepared.locator(".delivery-item")).to_have_count(4)
        expect(prepared.get_by_role("button", name="Copy exact total")).to_have_attribute(
            "data-copy", "1140000000.06"
        )
        expect(prepared.get_by_role("checkbox")).to_have_count(0)
        expect(cards.filter(has_text=delayed.reference)).to_contain_text("Single order")
        expect(cards.last.locator("[data-count]")).to_have_text("2 of 2 orders selected · 2 units")
        browser.close()


@pytest.mark.parametrize("theme", ["flatly", "darkly"])
@pytest.mark.parametrize("width", [1440, 390])
def test_listing_scroll(live_server, settings, team, seeder, buyer, theme, width):
    """The AA content column owns scrolling, even with a full page of listings."""
    settings.DEFAULT_THEME = f"allianceauth.theme.{theme}.auth_hooks.{theme.title()}ThemeHook"
    Listing.objects.bulk_create(
        [
            Listing(
                team=team,
                title=f"Fleet ship {n}",
                category="ship",
                location="Jita IV – Moon 4 – Caldari Navy Assembly Plant",
                description="[Scimitar, Fleet]\n" + "Damage Control II\n" * 40,
                price=100_000_000,
                delivery_hours=120,
            )
            for n in range(51)
        ]
    )
    views = [(session(buyer), path("market")), (session(seeder), path("team_listings", team.pk))]
    logo = [finders.find(f"allianceauth/icons/favicon-{px}x{px}.png") for px in (96, 32)]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        for key, url in views:
            page = browser.new_page(
                viewport={"width": width, "height": 780}, user_agent=MOBILE if width < 600 else None
            )
            page.route("**/*", lambda route: route_assets(route, live_server.url, logo))
            page.context.add_cookies([{"name": "sessionid", "value": key, "url": live_server.url}])
            page.goto(live_server.url + url)
            page.evaluate("document.fonts.ready")
            expect(page.locator(".market-results tbody tr")).to_have_count(50)
            assert page.evaluate("document.scrollingElement.scrollHeight <= innerHeight + 1")
            column = page.locator(".nav-padding.col")
            distance = column.evaluate("el => el.scrollHeight - el.clientHeight")
            assert distance > 0
            page.mouse.move(width * 0.7, 400)
            page.mouse.wheel(0, distance + 500)
            next_page = page.get_by_role("link", name="Next", exact=True)
            expect(next_page).to_be_in_viewport()
            page.mouse.wheel(0, 1000)
            page.evaluate(
                "new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))"
            )
            assert page.evaluate("window.scrollY") == 0
            next_page.click()
            expect(page.locator(".market-results tbody tr")).to_have_count(1)
            expect(page.get_by_text("Showing 51–51 of 51")).to_be_visible()
            page.close()
        browser.close()


@pytest.mark.parametrize("theme", ["flatly", "darkly"])
@pytest.mark.parametrize(("width", "height"), [(1440, 940), (390, 844), (1024, 840)])
def test_market_theme(live_server, settings, theme, width, height):
    settings.DEFAULT_THEME = f"allianceauth.theme.{theme}.auth_hooks.{theme.title()}ThemeHook"
    main, seller, listing, open_request, request, sent = demo()
    importer_buyer = session(open_request.buyer)
    teammate = pilot("Nova Fields", 90000106, "basic_access", "sell")
    group = Group.objects.create(name="Logistics staff")
    team = SeedingTeam.objects.create(name="Aurora Logistics", group=group)
    group.user_set.add(seller, teammate)
    nova = session(teammate)
    iris, rhea = session(main), session(seller)
    courier = session(pilot("Long Distance Courier Pilot", 90000108, "basic_access"))
    logo = [finders.find(f"allianceauth/icons/favicon-{px}x{px}.png") for px in (96, 32)]
    if apps.is_installed("aadiscordmultiverse"):
        from aadiscordmultiverse.models import DiscordManagedServer

        from .multiverse_integration import BUYER, GUILD, link

        server = DiscordManagedServer(guild_id=GUILD, server_name="Demo")
        DiscordManagedServer.objects.bulk_create([server])
        link(server, main, BUYER)
        config = MarketSettings.get_solo()
        config.discord_guild_id = GUILD
        config.save()
    with patch("aamazon.tasks.deliver_discord.delay"), sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        mobile = width < 600
        errors = []
        dialogs = []
        dismiss_next = []

        def dialog_handler(dialog):
            dialogs.append(dialog.message)
            if dismiss_next:
                dismiss_next.pop()
                dialog.dismiss()
            else:
                dialog.accept()

        def login(key):
            # Keep each participant in a separate session, including any in-flight AA requests.
            context = browser.new_context(
                viewport={"width": width, "height": height}, user_agent=MOBILE if mobile else None
            )
            context.route("**/*", lambda route: route_assets(route, live_server.url, logo))
            context.add_init_script("""
                Object.defineProperty(navigator, "clipboard", {value: {
                    writeText: async value => { window.copiedValue = value; }
                }});
            """)
            context.add_cookies([{"name": "sessionid", "value": key, "url": live_server.url}])
            tab = context.new_page()
            tab.set_default_timeout(7000)
            tab.on("pageerror", lambda exc: errors.append(str(exc)))
            tab.on("dialog", dialog_handler)
            return tab

        buyer_page = page = login(iris)

        def visit(route, *args):
            response = page.goto(live_server.url + path(route, *args))
            assert response.status == 200
            page.wait_for_selector(".aamazon")

        def copy_value(label, expected, scope=".aamazon"):
            page.evaluate("window.copiedValue = null")
            button = page.locator(scope).get_by_role("button", name=label, exact=True).first
            button.click()
            assert page.evaluate("window.copiedValue") == expected
            assert button.locator(".fa-check").count() == 1

        def capture(name):
            capture_page(page, name, theme, width, height)

        visit("market")
        capture("market")
        copy_value("Copy seller name", "Rhea Kestrel")
        page.get_by_role("button", name="Notify me when Damage Control", exact=False).click()
        page.get_by_role("button", name="Cancel stock alert", exact=False).wait_for()
        page.get_by_role("link", name="Damage Control II · 10 pack").click()
        page.get_by_text("Stock alert on").wait_for()
        assert not page.get_by_role("button", name="Place order").count()
        capture("sold-out")
        sold_out_url = page.url
        visit("notifications")
        page.locator("#stock-alerts summary").click()
        capture("notifications")
        for event in ("CLAIMED", "RETURNED"):
            expect(page.locator(f'input[value$="_buyer_{event}"]')).to_have_count(0)
            expect(page.locator(f'input[value="aa_seller_{event}"]')).to_be_visible()
        expect(page.locator('input[value="aa_seller_RETURNED"]')).to_be_checked()
        placement = page.locator('input[value="aa_buyer_PLACED"]')
        purchases = page.locator('#purchases [data-all="aa"]')
        sales_dm = page.locator('#sales [data-all="discord"]')
        assert not placement.is_checked()
        assert purchases.evaluate("el => el.indeterminate")
        placement.check()
        assert page.locator("[data-notice-status]").inner_text() == "Unsaved changes"
        purchases.check()
        if apps.is_installed("aadiscordmultiverse"):
            assert sales_dm.is_checked()
            timing = page.get_by_label("Discord delivery", exact=True)
            assert timing.input_value() == "interval"
            assert page.locator("#id_discord-minutes").input_value() == "30"
            timing.select_option("daily")
            page.locator("#id_discord-times").fill("08:00, 19:00")
            assert not page.locator("#id_discord-minutes").is_visible()
            timing.select_option("window")
            page.locator("#id_discord-minutes").fill("45")
            page.locator("#id_discord-start").fill("18:00")
            page.locator("#id_discord-end").fill("02:00")
            assert not page.locator("#id_discord-times").is_visible()
            sales_dm.uncheck()
        page.locator("[data-notification-form] button[type=submit]").click()
        page.get_by_text("Notification preferences saved.", exact=False).wait_for()
        # The success banner is server-rendered. The deferred script initializes the group boxes.
        expect(placement).to_be_checked()
        expect(purchases).to_be_checked()
        assert page.locator('#sales [data-channel="discord"]:checked').count() == 0
        if apps.is_installed("aadiscordmultiverse"):
            visit("notifications")
            assert timing.input_value() == "window"
            assert page.locator("#id_discord-start").input_value() == "18:00"
            assert page.locator("#id_discord-end").input_value() == "02:00"
            capture("schedule")
        page.get_by_role("button", name="Restore defaults").click()
        if apps.is_installed("aadiscordmultiverse"):
            assert timing.input_value() == "interval"
            assert page.locator("#id_discord-minutes").input_value() == "30"
        assert not placement.is_checked() and purchases.evaluate("el => el.indeterminate")
        page.locator("[data-notification-form] button[type=submit]").click()
        page.get_by_text("Notification preferences saved.", exact=False).wait_for()
        assert not placement.is_checked()
        if apps.is_installed("aadiscordmultiverse"):
            expect(sales_dm).to_be_checked()
        page.goto(sold_out_url)
        page.get_by_role("button", name="Cancel stock alert", exact=False).click()
        page.get_by_role("button", name="Notify me when", exact=False).wait_for()
        visit("new")
        page.locator("#id_title").fill("Scimitar · Shield logistics")
        page.locator("#id_location").fill("Jita IV – Moon 4")
        page.locator("#id_description").fill(listing.description)
        page.locator("#id_amount").fill("235")
        page.locator("#id_duration").fill("6")
        page.locator("#id_stock").fill("5")
        assert "235,000,000 ISK" in page.locator("[data-price-preview]").inner_text()
        capture("listing")
        page.get_by_role("button", name="Publish listing").click()
        page.get_by_text("Listing published.", exact=False).wait_for()
        visit("listings")
        capture("listings")
        page.get_by_role("link", name="Delete Scimitar").click()
        page.get_by_role("heading", name="Delete listing?").wait_for()
        page.get_by_role("link", name="Cancel", exact=True).click()
        page.get_by_role("button", name="Pause").click()
        page.get_by_role("button", name="Publish").wait_for()
        page.get_by_role("link", name="Edit", exact=True).click()
        page.get_by_role("link", name="Delete listing").click()
        page.get_by_role("button", name="Delete listing").click()
        page.get_by_text("You have no listings yet").wait_for()
        visit("checkout", listing.pk)
        for _ in range(4):
            page.get_by_role("button", name="Increase quantity").click()
        assert page.get_by_role("button", name="Increase quantity").is_disabled()
        assert page.locator("#id_quantity").input_value() == "5"
        capture("checkout")
        copy_value("Copy exact total", "1175000000")
        page.get_by_role("button", name="Decrease quantity").click()
        assert page.locator("#id_quantity").input_value() == "4"
        page.locator("#id_quantity").fill("2")
        assert "470 M ISK" in page.locator("[data-unit-price]").inner_text()
        copy_value("Copy recipient name", "Iris Vale")
        copy_value("Copy exact total", "470000000")
        page.locator("#id_quantity").fill("")
        assert page.get_by_role("button", name="Copy exact total").is_disabled()
        page.locator("#id_quantity").fill("3")
        copy_value("Copy exact total", "705000000")
        page.locator("#id_quantity").fill("2")
        page.get_by_role("button", name="Place order").click()
        page.get_by_text("Order placed.", exact=False).first.wait_for()
        url = page.url
        visit("orders")
        capture("orders")
        copy_value("Copy character total", "765000000")
        copy_value("Copy total to pay", "2015000000")
        copy_value("Copy exact total", "470000000")
        page.locator(".character-totals").get_by_text("Vela Nox").click()
        page.get_by_text("Show all characters").wait_for()
        assert page.locator(".market-results tbody tr").count() == 1
        assert "Jump freighter delivery" in page.locator(".market-results").inner_text()
        page.get_by_role("link", name="History", exact=True).click()
        page.locator(".market-results").get_by_text("Completed", exact=True).wait_for()
        assert not page.locator(".payment-summary").count()
        capture("history")
        page.get_by_role("link", name="Active", exact=True).click()
        page.locator(".payment-summary a").last.click()
        page.locator(".market-results").get_by_text("Contract sent", exact=True).wait_for()
        assert page.locator(".market-results tbody tr").count() == 1
        copy_value("Copy total to pay", "2015000000")
        visit("order", sent.pk)
        capture("sent")
        visit("import")
        page.locator("#id_title").fill("Fleet resupply")
        page.locator("#id_items").fill(open_request.description)
        page.locator("#id_location").fill("1DQ1-A")
        capture("import")
        page.get_by_role("button", name="Request import").click()
        page.get_by_text("Waiting for an importer").wait_for()
        visit("desk")
        capture("desk")
        page.get_by_role("button", name="Register as importer").click()
        page.get_by_role("button", name="Unregister").wait_for()
        visit("desk")
        capture("desk-registered")
        page.get_by_role("button", name="Unregister").click()
        page.get_by_role("button", name="Register as importer").wait_for()
        visit("review_request", open_request.pk)
        page.locator("#id_amount").fill("156")
        page.locator("#id_duration").fill("1")
        page.locator("#id_unit").select_option("days")
        capture("quote")
        page.get_by_role("button", name="Send quote").click()
        page.get_by_role("button", name="Retract quote").wait_for()
        page.wait_for_load_state("domcontentloaded")
        capture("quote-contract")
        copy_value("Copy recipient name", open_request.recipient_name, ".copy-reference")
        copy_value("Copy exact total", "156000000", ".copy-reference")
        copy_value("Copy contract title", open_request.reference, ".copy-reference")
        sync_demo_quote(open_request.pk)
        visit("order", open_request.pk)
        expect(page.get_by_role("button", name="Retract quote")).to_be_visible()
        expect(page.locator(".copy-reference")).to_have_count(0)
        page = login(importer_buyer)
        visit("order", open_request.pk)
        expect(page.get_by_role("button", name="Decline quote")).to_be_visible()
        expect(page.get_by_role("button", name="Withdraw request")).to_be_visible()
        expect(page.get_by_text("Contract sent · quote pending")).to_be_visible()
        capture("quote-sent")
        sync_demo_quote(open_request.pk, accepted=True)
        visit("order", open_request.pk)
        expect(page.get_by_text("Quote accepted automatically", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="Accept quote")).to_have_count(0)
        page = buyer_page
        visit("order", request.pk)
        capture("accept")
        page.get_by_role("button", name="Accept quote").click()
        page.get_by_text("Withdrawal available", exact=False).wait_for()
        visit("sources")
        capture("sources")
        page = login(rhea)
        visit("listings")
        page.get_by_role("link", name="Delete Scimitar").click()
        page.get_by_text("2 open orders", exact=False).wait_for()
        capture("delete-listing")
        page.get_by_role("link", name="Cancel", exact=True).click()
        visit("summary")
        capture("summary")
        page.locator(".sales-table .sales-open a").first.click()
        page.locator(".market-results tbody tr").first.wait_for()
        assert "role=seller" in page.url and "status=open" in page.url
        assert page.locator(".market-results tbody tr").count() >= 1
        page.goto(url)
        capture("delivery")
        reference = page.locator(".aamazon h2").first.inner_text()
        copy_value("Copy recipient name", "Iris Vale", ".copy-reference")
        copy_value("Copy exact total", "470000000", ".copy-reference")
        copy_value("Copy contract title", reference, ".copy-reference")
        page.evaluate("""() => {
            navigator.clipboard.writeText = async () => { throw Error("blocked"); };
            window.prompt = (label, text) => { window.fallbackValue = text; };
        }""")
        page.locator(".copy-reference").get_by_role("button", name="Copy exact total").click()
        assert page.evaluate("window.fallbackValue") == "470000000"
        page.get_by_role("button", name="Request buyer confirmation").click()
        page.get_by_text("Waiting for the buyer", exact=False).wait_for()
        page = buyer_page
        page.goto(url)
        capture("receipt")
        page.get_by_role("button", name="Confirm receipt").click()
        page.get_by_text("Buyer confirmed receipt manually.", exact=True).wait_for()

        # A seeder creates an offer. Another member manages the same units.
        seeder = page = login(nova)
        visit("market")
        page.get_by_role("link", name="Team seeding").click()
        page.get_by_role("link", name="New team listing").click()
        assert page.locator("#id_team").input_value() == str(team.pk)
        page.locator("#id_title").fill("Basilisk · Fleet logistics")
        page.locator("#id_location").fill("Jita IV – Moon 4")
        page.locator("#id_description").fill("Fleet fit with two spare sets of drones.")
        page.locator("#id_amount").fill("248")
        page.locator("#id_duration").fill("4")
        page.locator("#id_stock").fill("12")
        capture("team-new")
        page.get_by_role("button", name="Publish listing").click()
        page.get_by_role("link", name="Edit", exact=True).wait_for()
        page = login(rhea)
        visit("team_listings", team.pk)
        page.get_by_role("link", name="Edit", exact=True).click()
        page.locator("#id_stock").fill("10")
        page.get_by_role("button", name="Save changes").click()
        page.get_by_text("10 available", exact=False).wait_for()
        page = buyer_page
        visit("market")
        page.locator("input[name=q]").fill(team.name)
        page.get_by_role("button", name="Search", exact=True).click()
        page.get_by_role("link", name="Order", exact=True).click()
        checkout_url = page.url
        for quantity in (3, 2):
            page.goto(checkout_url)
            page.locator("#id_quantity").fill(str(quantity))
            page.get_by_role("button", name="Place order").click()
            page.get_by_text("Waiting for a seeder").wait_for()
        capture("team-order")
        page = seeder
        visit("team", team.pk)
        page.get_by_role("button", name="Claim AA-").first.click()
        page.get_by_text("Send an item exchange").wait_for()
        page = login(rhea)
        visit("team", team.pk)
        page.get_by_role("link", name="Full pipeline").click()
        expect(page.get_by_role("button", name="Claim AA-")).to_have_count(1)
        buyers = page.locator('.team-queue td[data-field="Buyer"]')
        expect(buyers).to_have_count(2)
        assert all(
            "Iris Vale" in cell and "Vale Industries" in cell for cell in buyers.all_inner_texts()
        )
        capture("team-pipeline")
        copy_value("Copy buyer main", "Iris Vale")
        page.get_by_role("link", name="Shared listings").click()
        page.get_by_text("5 available", exact=False).wait_for()
        capture("team-listings")
        page.get_by_role("link", name="Team summary").click()
        assert "5 units" in page.locator(".sales-totals").inner_text()
        page.locator(".sales-table .sales-open a").first.click()
        page.locator(".market-results tbody tr").first.wait_for()
        assert page.locator(".market-results tbody tr").count() == 2
        page.get_by_role("button", name="Claim AA-").click()
        page.get_by_text("Send an item exchange").wait_for()
        page.get_by_role("button", name="Return to team").click()
        page.get_by_text("Unclaimed", exact=True).wait_for()
        page = seeder
        page.get_by_role("button", name="Return to team").click()
        page.locator("#queue-filters").wait_for(state="attached")
        if mobile:
            page.get_by_role("button", name="Filters and sorting").click()
        page.locator(".queue-listing summary").click()
        page.locator('input[name="listing"]').first.check()
        expect(page.get_by_role("button", name="Claim all", exact=True)).to_be_disabled()
        page.get_by_role("button", name="Apply filters", exact=True).click()
        expect(page.get_by_role("button", name="Claim all", exact=True)).to_be_enabled()
        expect(page.get_by_role("checkbox", name="Select AA-")).to_have_count(2)
        chosen = page.get_by_role("checkbox", name="Select AA-").first
        chosen.check()
        selected_total = page.locator("[data-selected-total]").inner_text()
        page.get_by_role("button", name="Review selected").click()
        expect(page.locator("[data-selected-count]")).to_contain_text("1 order · ")
        expect(page.locator("[data-selected-total]")).to_have_text(selected_total)
        expect(page.locator("[data-selected-volume]")).to_have_text("Volume unknown")
        assert chosen.is_checked()
        page.get_by_role("link", name="Back to queue").click()
        dismiss_next.append(True)
        page.get_by_role("button", name="Claim all", exact=True).click()
        assert "2 orders · 5 units" in dialogs[-1] and "1,240,000,000 ISK" in dialogs[-1]
        page.get_by_role("button", name="Claim all", exact=True).click()
        page.get_by_role("button", name="Prepare combined contract").wait_for()
        visit("deliveries", team.pk)
        capture("combine")
        copy_value("Copy combined total", "1240000000")
        ids = page.locator(".delivery-item a:first-child").all_inner_texts()
        assert len(ids) == 2
        copy_value("Copy selected order IDs", " ".join(ids))
        page.get_by_role("button", name="Prepare combined contract").click()
        page.get_by_role("button", name="Split into separate orders").wait_for()
        visit("deliveries", team.pk)
        capture("prepared")
        copy_value("Copy all order IDs", " ".join(ids))
        title = page.locator(".copy-reference dd strong").last.inner_text()
        assert title.startswith("AG-")
        copy_value("Copy contract title", title)
        copy_value("Copy recipient name", "Iris Vale")
        copy_value("Copy exact total", "1240000000")
        page = buyer_page
        page.reload()
        page.get_by_role("button", name="Confirm all 2 orders received").click()
        page.get_by_text("Buyer confirmed receipt of the combined delivery.").wait_for()

        # A seeder buys from the shared offer and another member fulfils the order.
        page = seeder
        visit("team_listings", team.pk)
        page.get_by_role("button", name="Buyer view").click()
        page.get_by_role("button", name="Seeder view").wait_for()
        assert not page.get_by_role("link", name="Team seeding").count()
        capture("buyer-view")
        offer = page.locator(".market-results tbody tr").filter(has_text="Basilisk")
        offer.get_by_role("link", name="Order", exact=True).click()
        page.locator("#id_quantity").fill("2")
        page.get_by_role("button", name="Place order").click()
        page.get_by_text("Waiting for a seeder").wait_for()
        page.get_by_role("link", name="My orders", exact=True).click()
        page.get_by_text("Total to pay", exact=True).wait_for()
        assert "496,000,000" in page.locator(".payment-total").inner_text()
        page.get_by_role("button", name="Seeder view").click()
        page.get_by_role("link", name="Team seeding").click()
        page.get_by_text("0 to claim", exact=True).wait_for()
        assert not page.get_by_role("button", name="Claim AA-").count()
        page = login(rhea)
        visit("team", team.pk)
        page.get_by_role("button", name="Claim AA-").click()
        page.get_by_text("Send an item exchange").wait_for()

        page = buyer_page
        visit("cart")
        page.get_by_text("Your cart is empty").wait_for()
        capture("cart-empty")
        page.get_by_role("link", name="Browse marketplace").click()
        # Inline feedback depends on the deferred marketplace script. An earlier click
        # submits the regular form and follows its redirect instead.
        page.wait_for_url(live_server.url + path("market"), wait_until="domcontentloaded")
        for count, ship in enumerate(("Scimitar", "Muninn", "Basilisk"), 1):
            page.get_by_role("button", name=f"Add {ship}").first.click()
            expect(page.locator("[data-cart-count]")).to_have_text(str(count))
            expect(page.get_by_role("link", name="View cart")).to_have_count(count)
        page.locator(".market-nav").get_by_role("link", name="Cart 3").click()
        lines = page.locator(".cart-line")
        expect(lines).to_have_count(3)
        lines.nth(0).get_by_label("Quantity").fill("2")
        lines.nth(1).get_by_label("Receiving character").select_option(label="Vela Nox")
        lines.nth(2).get_by_label("Quantity").fill("2")
        expect(page.locator("[data-cart-total]")).to_have_text("1,261,000,000 ISK")
        assert "966,000,000 ISK" in page.locator("[data-balances]").inner_text()
        page.get_by_role("button", name="Save cart").click()
        page.get_by_text("Cart saved.", exact=False).first.wait_for()
        visit("cart")
        capture("cart")
        lines.first.get_by_text("Listing details").click()
        expect(lines.first.locator("pre")).to_be_visible()
        lines.first.get_by_text("Listing details").click()
        page.get_by_role("button", name="Place all orders").click()
        page.get_by_text("3 orders placed", exact=False).first.wait_for()
        visit("cart")
        expect(page.get_by_text("Your cart is empty")).to_be_visible()
        # A buyer without seller permissions, a long title, and a lengthy location.
        page = seeder
        visit("team_new", team.pk)
        page.locator("#id_title").fill("Fleet reserve " + "X" * 100)
        page.locator("#id_location").fill("Trade centre " + "Y" * 140)
        page.locator("#id_amount").fill("199000000.37")
        page.locator("#id_scale").select_option("ISK")
        page.locator("#id_duration").fill("120")
        page.get_by_role("button", name="Publish listing").click()
        page.get_by_text("Fleet reserve", exact=False).first.wait_for()
        page = login(courier)
        visit("market")
        assert not page.get_by_role("button", name="Buyer view").count()
        page.get_by_role("button", name="Add Fleet reserve").click()
        expect(page.get_by_role("link", name="View cart")).to_be_visible()
        assert not page.evaluate(
            "document.querySelector('.aamazon').scrollWidth > document.querySelector('.aamazon').clientWidth + 1"
        )
        page.get_by_role("link", name="View cart").click()
        page.get_by_label("Quantity").fill("3")
        expect(page.locator("[data-cart-total]")).to_have_text("597,000,001.11 ISK")
        page.keyboard.press("Shift+Tab")
        assert page.get_by_label("Receiving character").evaluate(
            "el => el.matches(':focus-visible') && parseFloat(getComputedStyle(el).outlineWidth)>=3"
        )
        capture("cart-long")
        page.get_by_role("button", name="Continue shopping").click()
        page.locator(".market-nav").get_by_role("link", name="Cart 1").click()
        expect(page.get_by_label("Quantity")).to_have_value("3")
        page.get_by_role("button", name="Remove Fleet reserve").click()
        expect(page.get_by_text("Your cart is empty")).to_be_visible()
        assert not errors, errors
        browser.close()


@pytest.mark.parametrize("theme", ["flatly", "darkly"])
@pytest.mark.parametrize(("width", "height"), [(1440, 940), (390, 844), (1024, 840)])
def test_order_queue(live_server, settings, team, seller, buyer, theme, width, height):
    settings.DEFAULT_THEME = f"allianceauth.theme.{theme}.auth_hooks.{theme.title()}ThemeHook"
    rows = busy_queue(team, seller)
    Order.objects.filter(pk=rows[7].pk).update(description="[Svipul, Earlier fit]\nEMP S x800")
    url = live_server.url + path("team", team.pk)
    logo = [finders.find(f"allianceauth/icons/favicon-{px}x{px}.png") for px in (96, 32)]
    key, outsider = session(seller), session(buyer)
    with patch("aamazon.volume.lookup", return_value=DEMO_TYPES), sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        page = browser.new_page(
            viewport={"width": width, "height": height}, user_agent=MOBILE if width < 600 else None
        )
        page.set_default_timeout(6200)
        page.route("**/*", lambda route: route_assets(route, live_server.url, logo))
        page.add_init_script("""Object.defineProperty(navigator, 'clipboard', {value: {
            writeText: async value => { window.pickupText = value; }
        }})""")
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.context.add_cookies([{"name": "sessionid", "value": outsider, "url": live_server.url}])
        assert page.goto(url).status == 403
        assert rows[0].reference not in page.content()
        page.context.add_cookies([{"name": "sessionid", "value": key, "url": live_server.url}])
        assert page.goto(url).status == 200
        boxes = page.get_by_role("checkbox", name="Select AA-")
        expect(boxes).to_have_count(50)
        expect(page.get_by_text("65 to claim", exact=True)).to_be_visible()
        assert (
            "Private buyer note" not in page.content() and "Hidden recipient" not in page.content()
        )
        balance = page.locator("[data-selected-total]")
        boxes.first.focus()
        page.keyboard.press("Space")
        assert boxes.first.evaluate(
            "el => el.matches(':focus-visible') && parseFloat(getComputedStyle(el).outlineWidth)>=3"
        )
        boxes.nth(1).check()
        expect(balance).to_have_text("520,000,000.06 ISK selected")
        expect(page.locator("[data-page]")).to_have_js_property("indeterminate", True)
        capture_page(page, "team-queue", theme, width, height)
        boxes.last.scroll_into_view_if_needed()
        expect(balance).to_be_in_viewport()
        assert balance.evaluate("""el => {
            const r = el.getBoundingClientRect();
            return el.contains(document.elementFromPoint(r.left + 5, r.top + 5));
        }""")
        assert page.evaluate("window.scrollY") == 0
        page.get_by_role("link", name="Next page", exact=True).click()
        expect(boxes).to_have_count(15)
        expect(page.locator("[data-hidden-count]")).to_have_text("2 off this page")
        boxes.first.check()
        expect(balance).to_have_text("990,000,000.06 ISK selected")
        page.locator("input[name=q]").fill("Mara Voss")
        page.locator('select[name="sort"]').select_option(label="Highest ISK")
        page.get_by_role("button", name="Apply", exact=True).click()
        expect(boxes).to_have_count(13)
        expect(page.locator("[data-hidden-count]")).to_have_text("3 off this page")
        page.locator(".queue-breakdown summary").click()
        capture_page(page, "team-breakdown", theme, width, height)
        page.locator(".queue-breakdown a").filter(has_text="Devoter").click()
        expect(boxes).to_have_count(2)
        expect(page.locator('input[name="listing"]:checked')).to_have_value(str(rows[3].listing_id))
        page.get_by_label("Select page").check()
        expect(page.locator("[data-selected-count]")).to_have_text("5 orders · 9 units")
        page.get_by_role("button", name="Review selected").click()
        expect(boxes).to_have_count(5)
        expect(page.locator(".team-queue input:checked")).to_have_count(5)
        pickup = page.locator(".pickup")
        quantities = pickup.locator("[data-pickup-units]:visible")
        copy = pickup.get_by_role("button", name="Copy list")
        expect(pickup.locator("[data-pickup-count]")).to_have_text("3 listings")
        expect(quantities).to_have_text(["3 ×", "3 ×", "3 ×"])
        pickup.locator("summary").click()
        expect(quantities).to_have_count(0)
        pickup.locator("summary").click()
        packed = page.locator("[data-selected-volume]")
        expect(packed).to_have_text("75,060 m³ packed")
        expect(page.locator('td[data-field="Packed volume"]').first).to_have_text("15,022.5 m³")
        assert (
            "Private buyer note" not in page.content() and "Hidden recipient" not in page.content()
        )
        boxes.nth(3).uncheck()
        expect(quantities).to_have_text(["1 ×", "3 ×", "3 ×"])
        pickup.locator("summary").focus()
        page.keyboard.press("Tab")
        expect(copy).to_be_focused()
        assert copy.evaluate("el => parseFloat(getComputedStyle(el).outlineWidth) >= 3")
        page.keyboard.press("Enter")
        assert page.evaluate("window.pickupText") == (
            "1 × Devoter · Heavy tackle — X-7OMU\n"
            "3 × Scimitar · Logistics — X-7OMU\n"
            "3 × Svipul · DPS — X-7OMU"
        )
        boxes.nth(2).uncheck()
        expect(quantities).to_have_text(["3 ×", "3 ×"])
        assert "copied" not in copy.get_attribute("class")
        assert "Devoter" not in copy.get_attribute("data-copy")
        boxes.nth(2).check()
        expect(balance).to_have_text("1,305,000,000.06 ISK selected")
        expect(packed).to_have_text("55,045 m³ packed")
        capture_page(page, "team-review", theme, width, height)
        page.get_by_role("link", name="Back to queue").click()
        expect(boxes).to_have_count(2)
        expect(page.locator(".team-queue input:checked")).to_have_count(1)
        expect(balance).to_have_text("1,305,000,000.06 ISK selected")
        page.get_by_role("link", name="Reset", exact=True).click()
        expect(boxes).to_have_count(50)
        expect(page.locator(".team-queue input:checked")).to_have_count(3)
        page.get_by_role("button", name="Review selected").click()
        expect(boxes).to_have_count(4)
        expect(page.locator("[data-selected-count]")).to_have_text("4 orders · 7 units")
        expect(balance).to_have_text("1,305,000,000.06 ISK selected")
        expect(packed).to_have_text("55,045 m³ packed")
        dialogs = []

        def accept(dialog):
            dialogs.append(dialog.message)
            dialog.accept()

        page.on("dialog", accept)
        page.get_by_role("button", name="Claim selected").click()
        page.get_by_role("heading", name="My contracts").wait_for()
        assert not dialogs
        page.goto(url)
        expect(balance).to_have_text("0 ISK selected")
        boxes.first.check()
        boxes.nth(2).check()
        page.get_by_role("button", name="Review selected").click()
        expect(packed).to_have_text("5,010 m³ known · 1 unknown")
        boxes.first.uncheck()
        expect(packed).to_have_text("Volume unknown")
        expect(pickup.locator("[data-pickup-count]")).to_have_text("1 listing")
        expect(quantities).to_have_text(["1 ×"])
        page.get_by_role("button", name="Clear", exact=True).click()
        expect(packed).to_have_text("0 m³ packed")
        expect(copy).to_be_disabled()
        expect(quantities).to_have_count(0)
        expect(pickup.locator("[data-pickup-empty]")).to_be_visible()
        page.get_by_label("Select all", exact=True).check()
        expect(quantities).to_have_count(2)
        page.get_by_role("button", name="Clear", exact=True).click()
        expect(page.get_by_role("button", name="Claim selected")).to_be_disabled()
        page.get_by_role("link", name="Back to queue").click()
        if width < 600:
            page.get_by_role("button", name="Filters and sorting").click()
        page.locator("select[name=per_page]").select_option(label="100")
        page.get_by_role("button", name="Apply", exact=True).click()
        expect(boxes).to_have_count(61)
        page.get_by_label("Select page").check()
        page.get_by_role("button", name="Review selected").click()
        expect(pickup.locator("[data-pickup-count]")).to_have_text("7 listings")
        expect(pickup.locator("[data-version-units]:visible")).to_have_count(2)
        expect(pickup).to_contain_text("Fleet reserve with extended cargo")
        capture_page(page, "pickup-large", theme, width, height)
        page.get_by_role("checkbox", name="Select " + rows[7].reference).uncheck()
        expect(pickup.locator("[data-version-units]:visible")).to_have_count(1)
        assert "Version 1" not in copy.get_attribute("data-copy")
        page.get_by_role("button", name="Clear", exact=True).click()
        page.get_by_role("link", name="Back to queue").click()
        expect(page.get_by_role("button", name="Review selected")).to_be_disabled()
        page.locator(".queue-listing summary").click()
        find = page.get_by_role("searchbox", name="Find a listing")
        find.fill("Kitsune")
        page.get_by_role("checkbox", name="Kitsune").check()
        find.fill("Legion")
        page.get_by_role("checkbox", name="Legion").check()
        find.fill("")
        expect(page.locator("#listing-count")).to_have_text("2 listings selected")
        capture_page(page, "team-listing-filter", theme, width, height)
        expect(page.get_by_role("button", name="Claim all", exact=True)).to_be_disabled()
        page.get_by_role("button", name="Apply filters", exact=True).click()
        expect(page.get_by_role("button", name="Claim all", exact=True)).to_be_enabled()
        expect(page.locator('input[name="listing"]:checked')).to_have_count(2)
        expect(page.locator("#listing-count")).to_have_text("2 listings selected")
        selected = [
            o for o in rows[:-1] if o.listing_id in {rows[2].listing_id, rows[4].listing_id}
        ]
        expect(boxes).to_have_count(len(selected))
        expect(page.locator(".queue-metrics > div strong")).to_have_text(
            isk(sum(o.total for o in selected))
        )
        page.locator(".queue-listing summary").click()
        page.get_by_role("button", name="Clear listings", exact=True).click()
        expect(page.locator("#listing-count")).to_have_text("All listings")
        page.keyboard.press("Escape")
        page.locator("input[name=q]").fill("No matches anywhere")
        page.get_by_role("button", name="Apply", exact=True).click()
        expect(page.get_by_text("No matching team orders")).to_be_visible()
        capture_page(page, "team-empty", theme, width, height)
        assert not errors, errors
        browser.close()
    assert set(Order.objects.filter(seller=seller)) == {rows[i] for i in (0, 1, 3, 50, 65)}


@pytest.mark.parametrize("theme", ["flatly", "darkly"])
@pytest.mark.parametrize(("width", "height"), [(1440, 940), (390, 844)])
def test_team_updates(live_server, settings, team, seller, buyer, seeder, theme, width, height):
    settings.DEFAULT_THEME = f"allianceauth.theme.{theme}.auth_hooks.{theme.title()}ThemeHook"
    manager = grant(seller)
    location = "X-7OMU · Fleet staging"
    ship = offer(team, "DPS Svipul", location)
    revise(
        ship,
        fit="[Svipul, Fleet]\nDamage Control II\nGyrostabilizer II\n\nRepublic Fleet EMP S x1000",
    )
    alt = add_character(buyer, "Private delivery pilot", 90000201)
    first = sale(seeder, buyer, ship, alt, qty=2)
    second = buy(buyer, ship)
    trade = sale(seeder, buyer, ship)
    orders.change_order(seeder, trade.pk, trade.revision, "request_confirmation")
    revise(
        ship, price=98000000, fit=ship.description.replace("x1000", "x1600") + "\nBarrage S x1200"
    )
    second_ship = offer(team, "Scimitar · Logistics", location, 245000000)
    sale(seeder, buyer, second_ship, qty=3)
    revise(second_ship, price=242000000)
    last = offer(
        team,
        "Shield logistics · Long range support and emergency capacitor transfer with extra cargo",
        location,
        280000000,
    )
    buy(buyer, last)
    revise(last, fit="[Basilisk, Shield logistics]\nLarge Remote Shield Booster II")
    for n, row in enumerate([first, second]):
        Order.objects.filter(pk=row.pk).update(reference=f"AA-81E4C47007B{n}")
    url = live_server.url + path("adjust_orders", team.pk)
    queue_url = live_server.url + path("team", team.pk)
    key, member = session(manager), session(seeder)
    logo = [finders.find(f"allianceauth/icons/favicon-{px}x{px}.png") for px in (96, 32)]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        page = browser.new_page(
            viewport={"width": width, "height": height}, user_agent=MOBILE if width < 600 else None
        )
        page.set_default_timeout(6200)
        page.route("**/*", lambda route: route_assets(route, live_server.url, logo))
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.context.add_cookies([{"name": "sessionid", "value": member, "url": live_server.url}])
        assert page.goto(queue_url).status == 200
        assert page.get_by_role("link", name="Update orders").count() == 0
        assert page.goto(url).status == 404
        assert "Private delivery pilot" not in page.content()
        page.context.add_cookies([{"name": "sessionid", "value": key, "url": live_server.url}])
        assert page.goto(queue_url).status == 200
        page.get_by_role("link", name="Update orders").click()
        expect(page).to_have_url(url)
        assert (
            "Private delivery pilot" not in page.content()
            and "Private handover" not in page.content()
        )
        submit = page.get_by_role("button", name="Update selected orders")
        expect(submit).to_be_disabled()
        first_box = page.get_by_role("checkbox", name="DPS Svipul")
        first_box.focus()
        page.keyboard.press("Space")
        assert first_box.evaluate(
            "el => el.matches(':focus-visible') && parseFloat(getComputedStyle(el).outlineWidth)>=2"
        )
        expect(page.locator("#adjust-orders [data-total]")).to_have_text(
            "285,000,000.06 ISK → 294,000,000 ISK"
        )
        all_box = page.get_by_role("checkbox", name="Select all")
        expect(all_box).to_have_js_property("indeterminate", True)
        all_box.check()
        expect(page.locator("#adjust-orders [data-count]")).to_have_text(
            "3 listings · 4 orders · 7 units"
        )
        expect(page.locator("#adjust-orders [data-total]")).to_have_text(
            "1,300,000,000.06 ISK → 1,300,000,000 ISK"
        )
        page.locator(".adjust-orders summary").first.click()
        expect(page.locator(".adjust-orders pre").first).to_contain_text("+Barrage S x1200")
        capture_page(page, "team-update", theme, width, height)
        all_box.uncheck()
        expect(submit).to_be_disabled()
        all_box.check()
        submit.click()
        expect(page.get_by_text("No open ship orders to update")).to_be_visible()
        expect(page.get_by_text("Updated 4 open orders.", exact=True)).to_be_visible()
        capture_page(page, "team-update-empty", theme, width, height)
        assert not errors
        browser.close()
