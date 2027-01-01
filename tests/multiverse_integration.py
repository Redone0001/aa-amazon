"""Run with --ds=tests.settings_discord. Use the real Multiverse tables and mocked HTTP."""

from datetime import timedelta
from unittest.mock import Mock, call, patch

import pytest
import requests
from aadiscordmultiverse.models import DiscordManagedServer, MultiDiscordUser
from django.contrib.auth.models import Permission
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from aamazon import contracts, discord, fulfillment, orders, schedules, tasks
from aamazon.embeds import Notice
from aamazon.models import (
    DiscordDelivery,
    ImporterRegistration,
    MarketSettings,
    NotificationPreference,
    Order,
    StockWatch,
    order_reference,
)

from .helpers import contract_for, path, token_for
from .test_preferences import checked
from .test_preferences import data as preference_data

State = DiscordDelivery.State
GUILD = 100000000000000001
BUYER = 200000000000000002
SELLER = 300000000000000003
IMPORTER = 400000000000000004


def reply(status=200, **body):
    response = Mock(status_code=status, headers={})
    response.json.return_value = body
    return response


@pytest.fixture(autouse=True)
def offline():
    """These cases exercise the immediate DM option. Summary tests use the site default."""
    with (
        patch.object(schedules, "DEFAULT", {"mode": "immediate"}),
        patch("requests.post", return_value=reply(id="444")) as post,
        patch.object(tasks.deliver_discord, "delay") as delay,
    ):
        yield post, delay


def link(server, user, uid):
    user.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="aadiscordmultiverse", codename="access_discord_multiverse"
        )
    )
    server.character_access.add(user.profile.main_character)
    return MultiDiscordUser.objects.create(
        guild=server, user=user, uid=uid, activated=timezone.now()
    )


@pytest.fixture
def guild(seller, buyer, importer):
    server = DiscordManagedServer(guild_id=GUILD, server_name="Demo")
    DiscordManagedServer.objects.bulk_create([server])
    link(server, seller, SELLER)
    link(server, buyer, BUYER)
    link(server, importer, IMPORTER)
    config = MarketSettings.get_solo()
    config.discord_guild_id = GUILD
    config.save()
    return server


def checkout(buyer):
    return dict(
        recipient=buyer.profile.main_character,
        ticket=order_reference(),
        quantity=2,
        note="secret",
        title="Doctrine resupply",
        items="Damage Control II    3",
        location="Jita",
        janice_url="https://janice.e-351.com/a/secret",
    )


@pytest.fixture
def sale(guild, buyer, listing):
    return orders.place_order(buyer, checkout(buyer), listing)


def delivery(order, user, kind=Notice.PLACED):
    return DiscordDelivery.objects.get(event__order=order, user=user, kind=kind.name)


def test_group_replaces_queued_single_contract_instructions(
    guild, shared, team, buyer, seller, offline
):
    pair = [orders.place_order(buyer, checkout(buyer), shared) for _ in range(2)]
    claimed = orders.claim_orders(seller, team.pk, {o.pk: o.revision for o in pair})
    group = fulfillment.prepare(seller, team, {o.pk: o.revision for o in claimed})
    for row in claimed:
        tasks.deliver_discord(delivery(row, seller, Notice.CLAIMED).pk)
        assert delivery(row, seller, Notice.CLAIMED).state == State.SKIPPED
    source = contracts.register_source(seller, token_for(seller), False)
    contract = contract_for(source, pair[0], title=group.reference, price=float(group.total))
    assert contracts.apply_contract(source, pair[0].pk, contract)
    for row in pair:
        for user in [buyer, seller]:
            payload = str(delivery(row, user, Notice.CONTRACT).payload)
            assert group.reference in payload and "500,000,000 ISK" in payload
            assert "4100042" in payload and row.reference in payload


def test_team_invitation_claim_and_handoff(guild, shared, team, buyer, seeder, seller, offline):
    link(guild, seeder, 500000000000000005)
    order = orders.place_order(buyer, checkout(buyer), shared)
    assert DiscordDelivery.objects.count() == 3
    for member in [seller, seeder]:
        invite = delivery(order, member, Notice.TEAM_ORDER)
        assert team.name in str(invite.payload) and "Buyer Pilot" not in str(invite.payload)
        assert "secret" not in str(invite.payload) and "Assign to" not in str(invite.payload)
        assert invite.payload["components"][0]["components"][0]["url"].endswith(
            path("team", team.pk) + f"?q={order.reference}"
        )
    assert "secret" not in str(delivery(order, buyer, Notice.TEAM_ORDER).payload)
    assigned = orders.claim_order(seller, team.pk, order.pk, 1)
    for member in [seller, seeder]:
        invite = delivery(order, member, Notice.TEAM_ORDER)
        tasks.deliver_discord(invite.pk)
        invite.refresh_from_db()
        assert invite.state == State.SKIPPED
    offline[0].assert_not_called()
    first = delivery(order, seller, Notice.CLAIMED)
    assert "Assign to" in str(first.payload) and "Buyer Pilot" in str(first.payload)
    assert not DiscordDelivery.objects.filter(user=buyer, kind="CLAIMED").exists()
    returned = orders.change_order(seller, order.pk, assigned.revision, "return_to_team")
    tasks.deliver_discord(first.pk)
    first.refresh_from_db()
    assert first.state == State.SKIPPED
    handoff = delivery(order, seeder, Notice.RETURNED)
    assert not DiscordDelivery.objects.filter(user=buyer, kind="RETURNED").exists()
    tasks.deliver_discord(handoff.pk)
    handoff.refresh_from_db()
    assert handoff.state == State.SENT
    orders.claim_order(seeder, team.pk, order.pk, returned.revision)
    tasks.deliver_discord(delivery(order, seeder, Notice.CLAIMED).pk)
    assert delivery(order, seeder, Notice.CLAIMED).state == State.SENT


@pytest.mark.parametrize("kind", [Notice.CLAIMED, Notice.RETURNED])
def test_legacy_immediate_assignment_dm_is_skipped(
    guild, shared, team, buyer, seller, offline, kind
):
    NotificationPreference.objects.create(
        user=buyer,
        overrides={f"discord_buyer_{kind.name}": True, "discord_buyer_TEAM_ORDER": False},
    )
    order = orders.place_order(buyer, checkout(buyer), shared)
    row = orders.claim_order(seller, team.pk, order.pk, 1)
    if kind == Notice.RETURNED:
        row = orders.change_order(seller, row.pk, row.revision, "return_to_team")
    assert not DiscordDelivery.objects.filter(user=buyer).exists()
    legacy = DiscordDelivery.objects.create(
        user=buyer, event=row.events.first(), guild_id=GUILD, kind=kind.name, payload={"old": True}
    )
    tasks.deliver_discord(legacy.pk)
    legacy.refresh_from_db()
    assert legacy.state == State.SKIPPED and legacy.payload == {}
    offline[0].assert_not_called()


def test_muted_team_order_and_revoked_access(guild, shared, team, buyer, seeder, seller, offline):
    NotificationPreference.objects.create(
        user=seeder, overrides={"discord_seller_TEAM_ORDER": False}
    )
    order = orders.place_order(buyer, checkout(buyer), shared)
    assert not DiscordDelivery.objects.filter(user=seeder).exists()
    dm = delivery(order, seller, Notice.TEAM_ORDER)
    team.group.user_set.remove(seller)
    tasks.deliver_discord(dm.pk)
    dm.refresh_from_db()
    assert dm.state == State.SKIPPED and not dm.payload
    offline[0].assert_not_called()


@pytest.mark.parametrize("alone", [False, True])
def test_team_watch_requires_another_seeder(guild, shared, team, buyer, seller, offline, alone):
    StockWatch.objects.create(user=buyer, listing=shared)
    orders.stock_changed(shared)
    alert = DiscordDelivery.objects.get()
    buyer.user_permissions.add(seller.user_permissions.get(codename="sell"))
    team.group.user_set.add(buyer)
    if alone:
        team.group.user_set.set([buyer])
    tasks.deliver_discord(alert.pk)
    alert.refresh_from_db()
    assert alert.state == (State.SKIPPED if alone else State.SENT)
    assert offline[0].call_count == (0 if alone else 2)


def test_link_status_and_channel_settings(
    guild, client, buyer, seller, listing, django_capture_on_commit_callbacks
):
    url = path("notifications")
    client.force_login(seller)
    page = client.get(url)
    assert b"Discord linked" in page.content
    fields = checked(page) - {"discord_seller_PLACED"}
    assert "discord_buyer_PLACED" in fields and "aa_seller_PLACED" in fields
    assert client.post(url, preference_data(page, *fields)).url == url
    assert checked(client.get(url)) == fields
    assert NotificationPreference.objects.get().overrides == {"discord_seller_PLACED": False}
    with (
        patch("aamazon.orders.notify.info") as native,
        django_capture_on_commit_callbacks(execute=True),
    ):
        orders.place_order(buyer, checkout(buyer), listing)
    assert native.call_args.args[0] == seller
    assert DiscordDelivery.objects.get().user == buyer
    MultiDiscordUser.objects.filter(user=seller).update(activated=None)
    page = client.get(url)
    assert b"Check services" in page.content
    assert checked(page) == fields


def test_muting_pending_notifications_is_permanent(sale, buyer, seller, client, offline):
    client.force_login(buyer)
    url = path("notifications")
    page = client.get(url)
    original = checked(page)
    muted = original - {"discord_buyer_PLACED"}
    client.post(url, preference_data(page, *muted))
    dm = delivery(sale, buyer)
    assert dm.state == State.SKIPPED and dm.payload == {} and dm.next_attempt_at is None
    assert delivery(sale, seller).state == State.PENDING
    client.post(url, preference_data(client.get(url), *original))
    assert NotificationPreference.objects.get().overrides == {}
    tasks.deliver_discord(dm.pk)
    offline[0].assert_not_called()
    assert delivery(sale, buyer).state == State.SKIPPED


def test_worker_checks_preferences_again(sale, seller, offline):
    dm = delivery(sale, seller)
    NotificationPreference.objects.create(user=seller, overrides={"discord_seller_PLACED": False})
    tasks.deliver_discord(dm.pk)
    offline[0].assert_not_called()
    dm.refresh_from_db()
    assert dm.state == State.SKIPPED and dm.payload == {}


def test_mute_discord_alerts_only(
    guild, buyer, importer, client, listing, django_capture_on_commit_callbacks
):
    client.force_login(importer)
    ImporterRegistration.objects.create(user=importer)
    StockWatch.objects.create(user=importer, listing=listing)
    url = path("notifications")
    page = client.get(url)
    fields = checked(page) - {"discord_seller_REQUESTED", "discord_buyer_RESTOCK"}
    client.post(url, preference_data(page, *fields))
    with (
        patch("aamazon.orders.notify.info") as native,
        django_capture_on_commit_callbacks(execute=True),
    ):
        orders.place_order(buyer, checkout(buyer))
        orders.stock_changed(listing)
    assert [c.args[0] for c in native.call_args_list] == [importer, importer]
    assert DiscordDelivery.objects.get().user == buyer


def test_select_server_or_turn_off(admin_client, guild):
    url = reverse("admin:aamazon_marketsettings_change")
    page = admin_client.get(url)
    assert f"Demo ({GUILD})".encode() in page.content
    for value, expected in (("", None), (GUILD, GUILD), (GUILD + 42, GUILD)):
        result = admin_client.post(
            url, {"discord_guild_id": value, "withdrawal_grace_hours": "48", "_save": "Save"}
        )
        assert result.status_code == (200 if value == GUILD + 42 else 302)
        assert MarketSettings.get_solo().discord_guild_id == expected


def test_after_commit_one_dm_each(
    guild, buyer, seller, listing, offline, django_capture_on_commit_callbacks
):
    post, delay = offline
    data = checkout(buyer)
    with (
        patch("aamazon.orders.notify.info") as native,
        django_capture_on_commit_callbacks(execute=True),
    ):
        order = orders.place_order(buyer, data, listing)
        assert orders.place_order(buyer, data, listing) == order
        discord.queue_event(order.events.get(), Notice.PLACED)
        delay.assert_not_called()
    native.assert_called_once()
    assert native.call_args.args[0] == seller
    first, second = delivery(order, buyer), delivery(order, seller)
    assert delay.call_args_list == [call(first.pk), call(second.pk)]
    assert DiscordDelivery.objects.count() == 2
    post.assert_not_called()
    for dm, uid, role in [(first, BUYER, "Purchase"), (second, SELLER, "Sale")]:
        tasks.deliver_discord(dm.pk)
        tasks.deliver_discord(dm.pk)
        dm.refresh_from_db()
        assert dm.state == State.SENT and dm.attempts == 1 and dm.delivered_at
        assert dm.payload == {} and dm.next_attempt_at is None
        channel, message = post.call_args_list
        assert channel.args == ("https://discord.com/api/v10/users/@me/channels",)
        assert channel.kwargs["json"] == {"recipient_id": str(uid)}
        assert message.args == ("https://discord.com/api/v10/channels/444/messages",)
        assert message.kwargs["headers"]["Authorization"] == "Bot test-bot-only"
        assert "AAmazon" in message.kwargs["headers"]["User-Agent"]
        assert not message.kwargs["allow_redirects"]
        payload = message.kwargs["json"]
        assert payload["enforce_nonce"] and payload["nonce"] == f"aam-{dm.pk}"
        assert "secret" not in str(payload)
        embed = payload["embeds"][0]
        assert role in embed["author"]["name"]
        assert embed["title"] == "Order placed"
        assert embed["url"] == "https://auth.example.test" + path("order", order.pk)
        assert "Buyer Pilot" in str(embed)
        post.reset_mock()


def test_rollback_prevents_dm(guild, buyer, listing, offline, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True), transaction.atomic():
        orders.place_order(buyer, checkout(buyer), listing)
        transaction.set_rollback(True)
    assert not DiscordDelivery.objects.exists()
    offline[1].assert_not_called()


def test_direct_trade_and_correct_order(sale, buyer, seller, offline):
    first = orders.change_order(seller, sale.pk, sale.revision, "request_confirmation")
    orders.change_order(buyer, first.pk, first.revision, "confirm")
    for user in [buyer, seller]:
        request = delivery(sale, user, Notice.CONFIRMATION)
        done = delivery(sale, user, Notice.CONFIRMED)
        assert "Delivery due" in str(request.payload) and "Completed" in str(done.payload)
        assert ("Review delivery" in str(request.payload)) == (user == buyer)
        tasks.deliver_discord(done.pk)
        done.refresh_from_db()
        assert done.attempts == 0
        for dm in (delivery(sale, user), request, done):
            tasks.deliver_discord(dm.pk)
    assert DiscordDelivery.objects.filter(state=State.SENT).count() == 6


def test_contract_events_replayed_only_once(sale, buyer, seller):
    source = contracts.register_source(seller, token_for(seller), False)
    contract = contract_for(source, sale)
    assert contracts.apply_contract(source, sale.pk, contract)
    assert not contracts.apply_contract(source, sale.pk, contract)
    contract.status = "rejected"
    assert contracts.apply_contract(source, sale.pk, contract)
    contract = contract_for(source, sale, status="finished", acceptor_id=sale.recipient_id)
    assert contracts.apply_contract(source, sale.pk, contract)
    assert not contracts.apply_contract(source, sale.pk, contract)
    assert DiscordDelivery.objects.count() == 8
    for user in [buyer, seller]:
        assert "Expires" in str(delivery(sale, user, Notice.CONTRACT).payload)
        assert "4100042" in str(delivery(sale, user, Notice.CONTRACT).payload)
        assert "4100042" not in str(delivery(sale, user, Notice.REOPENED).payload)
        assert "Contract completed" in str(delivery(sale, user, Notice.COMPLETED).payload)


def test_import_participants_and_quotes(guild, buyer, importer, seller):
    order = orders.place_order(buyer, checkout(buyer))
    assert DiscordDelivery.objects.get().user == buyer
    assert "secret" not in str(delivery(order, buyer, Notice.REQUESTED).payload)
    quote = orders.change_order(
        importer, order.pk, order.revision, "quote", {"price": 1250000000, "delivery_hours": 48}
    )
    orders.change_order(buyer, order.pk, quote.revision, "accept")
    for user in (buyer, importer):
        payload = delivery(order, user, Notice.QUOTED).payload
        assert "1.25 B ISK" in str(payload) and "2 days" in str(payload)
        assert ("Review quote" in str(payload)) == (user == buyer)
        assert "secret" not in str(payload)
        assert "Delivery due" in str(delivery(order, user, Notice.ACCEPTED).payload)
    assert not DiscordDelivery.objects.filter(user=seller).exists()
    assert DiscordDelivery.objects.count() == 5


def test_early_contract_instructions_expire_and_completion_sends_one_update(
    guild, buyer, importer, offline
):
    request = orders.place_order(buyer, checkout(buyer))
    quote = orders.change_order(
        importer, request.pk, request.revision, "quote", {"price": 1250000000, "delivery_hours": 48}
    )
    instructions = delivery(quote, importer, Notice.QUOTED)
    assert "Contract title" in str(instructions.payload)
    assert "1250000000" in str(instructions.payload)
    assert "Contract title" not in str(delivery(quote, buyer, Notice.QUOTED).payload)
    source = contracts.register_source(importer, token_for(importer), False)
    contract = contract_for(source, quote)
    assert contracts.apply_contract(source, quote.pk, contract)
    tasks.deliver_discord(instructions.pk)
    instructions.refresh_from_db()
    assert instructions.state == State.SKIPPED
    for user in (buyer, importer):
        dm = str(delivery(quote, user, Notice.CONTRACT).payload)
        assert "quote pending" in dm and "cannot cancel" in dm
        assert "Contract title" not in dm and "Delivery due" not in dm
    contract.status = "finished"
    contract.acceptor_id = quote.recipient_id
    assert contracts.apply_contract(source, quote.pk, contract)
    assert not contracts.apply_contract(source, quote.pk, contract)
    assert not DiscordDelivery.objects.filter(kind=Notice.ACCEPTED.name).exists()
    for user in (buyer, importer):
        dm = str(delivery(quote, user, Notice.COMPLETED).payload)
        assert "accepted automatically" in dm and "Contract title" not in dm
        assert "secret" not in dm


def test_new_request_notifies_each_registered_importer_once(
    guild, client, buyer, importer, seller, offline, django_capture_on_commit_callbacks
):
    post, delay = offline
    for user in (buyer, seller):
        user.user_permissions.add(importer.user_permissions.get(codename="import_goods"))
    for user in (buyer, importer, seller):
        client.force_login(user)
        client.post(path("importer_registration"), {"action": "register"})
        page = client.get(path("desk"))
        assert b"Unregister" in page.content and b"Discord DMs" in page.content
    data = checkout(buyer)
    with django_capture_on_commit_callbacks(execute=True):
        order = orders.place_order(buyer, data)
        assert orders.place_order(buyer, data) == order
        delay.assert_not_called()
    assert delay.call_count == DiscordDelivery.objects.count() == 3
    post.assert_not_called()
    confirmation = delivery(order, buyer, Notice.REQUESTED)
    assert "Your request" in str(confirmation.payload)
    assert "Review request" not in str(confirmation.payload)
    for user, uid in [(importer, IMPORTER), (seller, SELLER)]:
        dm = delivery(order, user, Notice.REQUESTED)
        embed = dm.payload["embeds"][0]
        assert embed["title"] == "New import request"
        assert "Doctrine resupply" in embed["description"] and "Jita" in str(embed)
        assert "Janice appraisal" in str(embed) and "secret" not in str(dm.payload)
        assert "Buyer Pilot" not in str(embed) and "Damage Control II" not in str(embed)
        assert dm.payload["allowed_mentions"] == {"parse": []}
        assert embed["url"] == "https://auth.example.test" + path("review_request", order.pk)
        button = dm.payload["components"][0]["components"][0]
        assert button["label"] == "Review request" and button["url"] == embed["url"]
        tasks.deliver_discord(dm.pk)
        tasks.deliver_discord(dm.pk)
        assert post.call_count == 2
        assert post.call_args_list[0].kwargs["json"] == {"recipient_id": str(uid)}
        post.reset_mock()
    quote = orders.change_order(
        importer, order.pk, order.revision, "quote", {"price": 25, "delivery_hours": 3}
    )
    orders.change_order(buyer, order.pk, quote.revision, "release")
    assert DiscordDelivery.objects.filter(user=seller).count() == 1
    assert DiscordDelivery.objects.filter(kind=Notice.REQUESTED.name).count() == 3


@pytest.mark.parametrize(
    "reason",
    ["unregistered", "rejoined", "permission", "buyer_inactive", "withdrawn", "quoted", "released"],
)
def test_skip_outdated_import_alert(guild, importer, buyer, offline, reason):
    registration = ImporterRegistration.objects.create(user=importer)
    order = orders.place_order(buyer, checkout(buyer) | {"janice_url": ""})
    dm = delivery(order, importer, Notice.REQUESTED)
    assert "Item list" in str(dm.payload) and "Damage Control II" not in str(dm.payload)
    match reason:
        case "unregistered" | "rejoined":
            registration.delete()
            if reason == "rejoined":
                ImporterRegistration.objects.create(user=importer)
        case "permission":
            importer.user_permissions.remove(importer.user_permissions.get(codename="import_goods"))
        case "buyer_inactive":
            buyer.is_active = False
            buyer.save()
        case "withdrawn":
            orders.change_order(buyer, order.pk, order.revision, "withdraw")
        case "quoted" | "released":
            quote = orders.change_order(
                importer, order.pk, order.revision, "quote", {"price": 10, "delivery_hours": 2}
            )
            if reason == "released":
                orders.change_order(buyer, order.pk, quote.revision, "release")
    tasks.deliver_discord(dm.pk)
    dm.refresh_from_db()
    assert dm.state == State.SKIPPED and dm.payload == {}
    offline[0].assert_not_called()


def test_no_backfill_or_alerts_for_listing_sales(guild, importer, buyer, listing):
    existing = orders.place_order(buyer, checkout(buyer))
    ImporterRegistration.objects.create(user=importer)
    assert not DiscordDelivery.objects.filter(event__order=existing, user=importer).exists()
    orders.place_order(buyer, checkout(buyer), listing)
    assert not DiscordDelivery.objects.filter(user=importer).exists()


@pytest.mark.parametrize("kind", [Notice.QUOTE_DECLINED, Notice.RETRACTED])
def test_released_importer_gets_only_their_own_update(guild, buyer, importer, kind):
    request = orders.place_order(buyer, checkout(buyer))
    quote = orders.change_order(
        importer, request.pk, request.revision, "quote", {"price": 5000000, "delivery_hours": 12}
    )
    actor = importer if kind == Notice.RETRACTED else buyer
    released = orders.change_order(actor, request.pk, quote.revision, "release")
    orders.change_order(buyer, request.pk, released.revision, "withdraw")
    previous = delivery(request, importer, Notice.QUOTED)
    current = delivery(request, importer, kind)
    assert current.payload["embeds"][0]["url"].endswith(path("desk"))
    assert "Buyer Pilot" not in str(current.payload)
    assert "Jita" not in str(current.payload)
    assert (
        delivery(request, buyer, kind)
        .payload["embeds"][0]["url"]
        .endswith(path("order", request.pk))
    )
    tasks.deliver_discord(previous.pk)
    tasks.deliver_discord(current.pk)
    previous.refresh_from_db()
    current.refresh_from_db()
    assert previous.state == State.SKIPPED and current.state == State.SENT
    assert DiscordDelivery.objects.get(kind=Notice.WITHDRAWN.name).user == buyer


@pytest.mark.parametrize("kind", [Notice.DECLINED, Notice.WITHDRAWN])
def test_cancellations(sale, buyer, seller, kind):
    Order.objects.filter(pk=sale.pk).update(withdraw_at=timezone.now())
    user, action = (seller, "decline") if kind == Notice.DECLINED else (buyer, "withdraw")
    orders.change_order(user, sale.pk, sale.revision, action)
    assert delivery(sale, buyer, kind) and delivery(sale, seller, kind)


def test_other_guild_never_receives_message(guild, buyer, sale, offline):
    other = DiscordManagedServer(guild_id=GUILD + 1, server_name="Other")
    DiscordManagedServer.objects.bulk_create([other])
    link(other, buyer, 123456)
    tasks.deliver_discord(delivery(sale, buyer).pk)
    assert offline[0].call_args_list[0].kwargs["json"] == {"recipient_id": str(BUYER)}


@pytest.mark.parametrize(
    "reason",
    [
        "unlinked",
        "other_guild",
        "unactivated",
        "new_link",
        "ambiguous",
        "disabled",
        "different_server",
        "access_lost",
        "guild_access_lost",
        "inactive",
    ],
)
def test_recheck_eligibility(guild, sale, buyer, offline, reason):
    account = MultiDiscordUser.objects.get(user=buyer)
    match reason:
        case "unlinked":
            account.delete()
        case "other_guild":
            other = DiscordManagedServer(guild_id=GUILD + 1)
            DiscordManagedServer.objects.bulk_create([other])
            account.guild = other
            account.save()
        case "unactivated" | "new_link":
            account.activated = None if reason == "unactivated" else timezone.now()
            account.save()
        case "ambiguous":
            link(guild, buyer, 55555)
        case "disabled" | "different_server":
            config = MarketSettings.get_solo()
            config.discord_guild_id = None if reason == "disabled" else GUILD + 1
            config.save()
        case "access_lost":
            buyer.user_permissions.clear()
        case "guild_access_lost":
            guild.character_access.remove(buyer.profile.main_character)
        case "inactive":
            buyer.is_active = False
            buyer.save()
    dm = delivery(sale, buyer)
    tasks.deliver_discord(dm.pk)
    dm.refresh_from_db()
    assert dm.state == State.SKIPPED and dm.payload == {}
    offline[0].assert_not_called()


def test_broker_failure_and_recovery(
    guild, buyer, listing, offline, django_capture_on_commit_callbacks
):
    post, delay = offline
    delay.side_effect = ConnectionError
    with (
        patch("aamazon.orders.notify.info") as native,
        django_capture_on_commit_callbacks(execute=True),
    ):
        sale = orders.place_order(buyer, checkout(buyer), listing)
    assert sale.pk and Order.objects.count() == 1
    native.assert_called_once()
    post.assert_not_called()
    delay.reset_mock(side_effect=True)
    tasks.dispatch_pending_discord()
    assert delay.call_count == 2


def test_limited_retry_keeps_snapshot_and_nonce(sale, buyer, seller, offline):
    post, delay = offline
    dm = delivery(sale, buyer)
    tasks.deliver_discord(delivery(sale, seller).pk)
    post.side_effect = [reply(id="444"), reply(429, retry_after=93.2)]
    now = timezone.now()
    tasks.deliver_discord(dm.pk)
    dm.refresh_from_db()
    assert dm.state == State.PENDING and dm.attempts == 1
    assert dm.next_attempt_at >= now + timedelta(seconds=94)
    assert "Order placed" in str(dm.payload)
    first = post.call_args.kwargs["json"]
    tasks.dispatch_pending_discord()
    delay.assert_not_called()
    tasks.deliver_discord(dm.pk)
    assert post.call_args.kwargs["json"] == first
    DiscordDelivery.objects.filter(pk=dm.pk).update(next_attempt_at=now)
    tasks.dispatch_pending_discord()
    delay.assert_called_once_with(dm.pk)
    post.side_effect = None
    tasks.deliver_discord(dm.pk)
    dm.refresh_from_db()
    assert dm.state == State.SENT and dm.attempts == 2 and dm.payload == {}
    assert post.call_args.kwargs["json"] == first


@pytest.mark.parametrize("error", [requests.Timeout("secret"), reply(502), reply(id="../oops")])
def test_temporary_failures_do_not_leak_and_are_bounded(sale, buyer, offline, error, caplog):
    post, _ = offline
    dm = delivery(sale, buyer)
    post.side_effect = [error] * discord.MAX_ATTEMPTS
    for _ in range(discord.MAX_ATTEMPTS):
        DiscordDelivery.objects.filter(pk=dm.pk).update(next_attempt_at=timezone.now())
        tasks.deliver_discord(dm.pk)
    dm.refresh_from_db()
    assert dm.state == State.FAILED and dm.payload == {} and dm.next_attempt_at is None
    assert dm.attempts == discord.MAX_ATTEMPTS
    assert "secret" not in dm.detail and "test-bot-only" not in caplog.text
    assert "secret" not in caplog.text


def test_dm_blocked_does_not_affect_other_user(sale, buyer, seller, offline):
    post, _ = offline
    post.side_effect = [reply(id="444"), reply(403, message="secret"), reply(id="445"), reply()]
    dm = delivery(sale, buyer)
    tasks.deliver_discord(dm.pk)
    tasks.deliver_discord(delivery(sale, seller).pk)
    dm.refresh_from_db()
    assert dm.state == State.FAILED and "403" in dm.detail and "secret" not in dm.detail
    assert delivery(sale, seller).state == State.SENT


def test_no_bot_token_no_post(sale, buyer, offline):
    with patch("aadiscordmultiverse.app_settings.DISCORD_BOT_TOKEN", ""):
        tasks.deliver_discord(delivery(sale, buyer).pk)
    assert delivery(sale, buyer).state == State.FAILED
    offline[0].assert_not_called()


def test_multiple_workers_and_recovery_from_crash(sale, buyer, offline):
    dm = delivery(sale, buyer)
    assert discord.claim(dm.pk) is not None
    tasks.deliver_discord(dm.pk)
    offline[0].assert_not_called()
    DiscordDelivery.objects.filter(pk=dm.pk).update(next_attempt_at=timezone.now())
    tasks.deliver_discord(dm.pk)
    dm.refresh_from_db()
    assert dm.state == State.SENT and dm.attempts == 2


def test_duplicate_user_id_across_aa_accounts(sale, buyer, seller, offline):
    MultiDiscordUser.objects.filter(user=seller).update(uid=BUYER)
    tasks.deliver_discord(delivery(sale, buyer).pk)
    assert delivery(sale, buyer).state == State.SKIPPED
    offline[0].assert_not_called()


def test_payload_error_rollback_only_affects_messages(
    guild, buyer, listing, offline, django_capture_on_commit_callbacks, caplog
):
    with (
        patch("aamazon.discord.message_payload", side_effect=[{}, ValueError("secret")]),
        patch("aamazon.orders.notify.info") as native,
        django_capture_on_commit_callbacks(execute=True),
    ):
        order = orders.place_order(buyer, checkout(buyer), listing)
    assert Order.objects.get() == order
    assert not DiscordDelivery.objects.exists()
    offline[1].assert_not_called()
    native.assert_called_once()
    assert "secret" not in caplog.text


def test_recovery_handles_only_next_delivery_per_recipient(sale, buyer, seller, offline):
    changed = orders.change_order(seller, sale.pk, sale.revision, "request_confirmation")
    orders.change_order(buyer, sale.pk, changed.revision, "confirm")
    tasks.dispatch_pending_discord()
    assert offline[1].call_args_list == [call(delivery(sale, user).pk) for user in [buyer, seller]]


def test_delivery_admin_is_read_only(admin_client, sale, buyer):
    dm = delivery(sale, buyer)
    response = admin_client.get(reverse("admin:aamazon_discorddelivery_changelist"))
    assert response.status_code == 200 and sale.reference.encode() in response.content
    assert b"Order placed" in response.content and b"View order" not in response.content
    change = reverse("admin:aamazon_discorddelivery_change", args=[dm.pk])
    assert admin_client.post(change, {"state": State.SENT}).status_code == 403


def test_restock_alerts_are_private_one_shot_and_recoverable(
    guild,
    buyer,
    seller,
    listing,
    importer,
    offline,
    admin_client,
    django_capture_on_commit_callbacks,
):
    post, delay = offline
    listing.stock = 0
    listing.save()
    for user in (buyer, importer):
        StockWatch.objects.create(user=user, listing=listing)
    with django_capture_on_commit_callbacks(execute=True), transaction.atomic():
        listing.stock = 5
        listing.save()
        orders.stock_changed(listing)
        transaction.set_rollback(True)
    assert not DiscordDelivery.objects.exists() and StockWatch.objects.count() == 2
    with django_capture_on_commit_callbacks(execute=True), transaction.atomic():
        listing.save()
        orders.stock_changed(listing)
        orders.stock_changed(listing)
        delay.assert_not_called()
    assert not Order.objects.exists() and not StockWatch.objects.exists()
    assert delay.call_count == DiscordDelivery.objects.count() == 2
    assert not DiscordDelivery.objects.filter(user=seller).exists()
    assert discord.ready_deliveries().count() == 2
    for user, uid in [(buyer, BUYER), (importer, IMPORTER)]:
        dm = DiscordDelivery.objects.get(user=user, kind="RESTOCK")
        embed = dm.payload["embeds"][0]
        assert embed["title"] == "Back in stock" and listing.title in embed["description"]
        assert embed["url"] == "https://auth.example.test" + path("checkout", listing.pk)
        assert dm.payload["allowed_mentions"] == {"parse": []}
        assert dm.payload["components"][0]["components"][0]["url"] == embed["url"]
        tasks.deliver_discord(dm.pk)
        tasks.deliver_discord(dm.pk)
        dm.refresh_from_db()
        assert dm.state == State.SENT and not dm.payload
        assert post.call_count == 2 and post.call_args_list[0].kwargs["json"] == {
            "recipient_id": str(uid)
        }
        post.reset_mock()
    page = admin_client.get(reverse("admin:aamazon_discorddelivery_changelist"))
    assert b"Back in stock" in page.content and listing.title.encode() in page.content


def test_delete_listing_stops_only_its_stock_dms(
    guild, client, seller, buyer, importer, listing, offline
):
    for user in (buyer, importer):
        StockWatch.objects.create(user=user, listing=listing)
    orders.stock_changed(listing)
    sent = DiscordDelivery.objects.get(user=buyer)
    tasks.deliver_discord(sent.pk)
    pending = DiscordDelivery.objects.get(user=importer)
    offline[0].reset_mock()
    client.force_login(seller)
    response = client.post(
        path("delete", listing.pk),
        {"revision": listing.revision, "open_orders": 0, "confirm": "delete"},
    )
    assert response.url == path("listings")
    tasks.deliver_discord(pending.pk)
    offline[0].assert_not_called()
    pending.refresh_from_db()
    sent.refresh_from_db()
    assert pending.state == State.SKIPPED and pending.payload == {}
    assert sent.state == State.SENT and sent.restock.title == listing.title


def test_delete_keeps_order_messages(sale, buyer, seller, client):
    client.force_login(seller)
    assert client.post(
        path("delete", sale.listing_id),
        {"revision": sale.listing.revision, "open_orders": 1, "confirm": "delete"},
    ).url == path("listings")
    for user in (buyer, seller):
        dm = delivery(sale, user)
        tasks.deliver_discord(dm.pk)
        dm.refresh_from_db()
        assert dm.state == State.SENT


@pytest.mark.parametrize("reason", ["paused", "depleted", "access", "unlinked", "repurchased"])
def test_restock_rechecks_eligibility(guild, buyer, listing, offline, reason):
    StockWatch.objects.create(user=buyer, listing=listing)
    listing.stock = 2
    listing.save()
    orders.stock_changed(listing)
    dm = DiscordDelivery.objects.get()
    if reason == "paused":
        listing.active = False
        listing.save()
    elif reason == "depleted":
        listing.stock = 0
        listing.save()
    elif reason == "access":
        buyer.user_permissions.clear()
    elif reason == "unlinked":
        MultiDiscordUser.objects.filter(user=buyer).delete()
    elif reason == "repurchased":
        orders.place_order(buyer, checkout(buyer), listing)
        listing.refresh_from_db()
        assert listing.stock == 0
        listing.stock = 3
        listing.save()
    tasks.deliver_discord(dm.pk)
    dm.refresh_from_db()
    assert dm.state == State.SKIPPED and dm.payload == {}
    offline[0].assert_not_called()


def test_superuser_can_add_an_unregistered_dm_recipient(
    admin_client, client, guild, seeder, seller, buyer, shared, offline
):
    from aamazon.models import DiscordRecipient

    uid = 500000000000000005
    link(guild, seeder, uid)
    MultiDiscordUser.objects.filter(user=seeder).delete()
    add = reverse("admin:aamazon_discordrecipient_add")
    url = reverse("admin:aamazon_discordrecipient_changelist")
    assert admin_client.get(add).status_code == 200
    assert admin_client.post(add, {"user": seeder.pk, "uid": SELLER}).status_code == 200
    assert admin_client.post(add, {"user": seller.pk, "uid": uid}).status_code == 200
    assert not DiscordRecipient.objects.exists()
    before = timezone.now()
    assert admin_client.post(add, {"user": seeder.pk, "uid": str(uid)}).status_code == 302
    route = DiscordRecipient.objects.get()
    assert route.guild_id == GUILD and route.uid == uid
    assert discord.linked_uid(seeder, GUILD, occurred_at=before) is None
    assert discord.linked_uid(seeder, GUILD) == uid
    assert discord.linked_uid(seeder, GUILD + 1) is None
    assert str(uid).encode() in admin_client.get(url).content
    seeder.is_staff = True
    seeder.save()
    client.force_login(seeder)
    assert client.get(url).status_code == 403
    assert client.post(add, {"user": seller.pk, "uid": uid}).status_code == 403
    assert b"Discord linked" in client.get(path("notifications")).content
    order = orders.place_order(buyer, checkout(buyer), shared)
    tasks.deliver_discord(delivery(order, seeder, Notice.TEAM_ORDER).pk)
    assert offline[0].call_args_list[0].kwargs["json"]["recipient_id"] == str(uid)
    assert not MultiDiscordUser.objects.filter(user=seeder).exists()
    route.delete()
    assert discord.linked_uid(seeder, GUILD) is None


def test_fallback_does_not_override_real_or_pending_registration(guild, buyer, seller):
    from aamazon.models import DiscordRecipient

    uid = 500000000000000005
    DiscordRecipient.objects.create(user=buyer, guild_id=GUILD, uid=uid)
    assert discord.linked_uid(buyer, GUILD) == BUYER
    MultiDiscordUser.objects.filter(user=buyer).update(activated=None)
    assert discord.linked_uid(buyer, GUILD) is None
    MultiDiscordUser.objects.filter(user=buyer).delete()
    MultiDiscordUser.objects.filter(user=seller).update(uid=uid)
    assert discord.linked_uid(buyer, GUILD) is None
    MultiDiscordUser.objects.filter(user=seller).update(uid=SELLER)
    assert discord.linked_uid(buyer, GUILD) == uid
    buyer.is_active = False
    assert discord.linked_uid(buyer, GUILD) is None


def test_revised_orders_override_stale_amounts(guild, shared, team, buyer, seeder, seller, offline):
    from aamazon import adjustments

    from .test_adjustments import grant, revise, tokens

    manager = grant(seeder)
    order = orders.place_order(buyer, checkout(buyer), shared)
    waiting = orders.place_order(buyer, checkout(buyer), shared)
    orders.claim_order(seller, team.pk, order.pk, 1)
    revise(shared, price="130000000.75", fit="Updated fit")
    assert adjustments.apply(manager, team, tokens(manager, team)) == 2
    assert delivery(order, seller, Notice.CLAIMED).state == State.SKIPPED
    assert delivery(waiting, buyer, Notice.TEAM_ORDER).state == State.SKIPPED
    assert DiscordDelivery.objects.filter(kind="ADJUSTED").count() == 3
    assert not DiscordDelivery.objects.filter(kind="ADJUSTED", user=manager).exists()
    for row, user in [(order, seller), (order, buyer), (waiting, buyer)]:
        dm = delivery(row, user, Notice.ADJUSTED)
        embed = dm.payload["embeds"][0]
        assert "250,000,000 ISK to 260,000,001.50 ISK" in embed["description"]
        assert "Fit updated." in embed["description"] and "secret" not in str(embed)
        assert ("260000001.50" in str(embed)) == (user == seller)
        tasks.deliver_discord(dm.pk)
        dm.refresh_from_db()
        assert dm.state == State.SENT
    invite = delivery(waiting, seller, Notice.TEAM_ORDER)
    assert "260,000,001.50 ISK" in str(invite.payload) and "Buyer Pilot" not in str(invite.payload)
    tasks.deliver_discord(invite.pk)
    invite.refresh_from_db()
    assert invite.state == State.SENT


def test_revised_group_cannot_send_outdated_instructions(
    guild, shared, team, buyer, seeder, seller, offline
):
    from aamazon import adjustments

    from .test_adjustments import grant, revise, tokens
    from .test_fulfillment import sale as assigned

    manager = grant(seeder)
    a, b = [assigned(seller, buyer, shared) for _ in range(2)]
    NotificationPreference.objects.create(user=buyer, overrides={"discord_buyer_ADJUSTED": False})
    revise(shared, price="138000000")
    adjustments.apply(manager, team, tokens(manager, team))
    assert not DiscordDelivery.objects.filter(user=buyer, kind="ADJUSTED").exists()
    fulfillment.prepare(seller, team, {o.pk: o.revision + 1 for o in (a, b)})
    for row in (a, b):
        dm = delivery(row, seller, Notice.ADJUSTED)
        tasks.deliver_discord(dm.pk)
        dm.refresh_from_db()
        assert dm.state == State.SKIPPED
    offline[0].assert_not_called()
