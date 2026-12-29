from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied
from django.utils import timezone
from esi.models import Token

from aamazon import contracts, orders
from aamazon.models import ContractSource, Status
from aamazon.tasks import check_contracts, check_source

from .helpers import add_character, contract_for, path, token_for


@pytest.fixture
def source(seller):
    return contracts.register_source(seller, token_for(seller), False)


def test_multiple_sources_registration_and_scope_checks(client, seller, buyer):
    alt = add_character(seller, "Trader", 99222222)
    first, second = token_for(seller), token_for(seller, alt)
    corp = token_for(seller, corporate=True)
    client.force_login(seller)
    for token, name in [
        (first, "add_character"),
        (second, "add_character"),
        (corp, "add_corporation"),
        (first, "add_character"),
    ]:
        with patch("esi.decorators._check_callback", return_value=token):
            assert client.get(path(name)).url == path("sources")
    assert ContractSource.objects.count() == 3
    assert b"Trader" in client.get(path("sources")).content
    with pytest.raises(PermissionDenied):
        contracts.register_source(seller, first, True)
    with pytest.raises(PermissionDenied):
        contracts.register_source(buyer, first, False)
    first.character_owner_hash = "someone-else"
    with pytest.raises(PermissionDenied):
        contracts.register_source(seller, first, False)


def test_contract_lifecycle_and_deduplication(source, order):
    contract = contract_for(source, order)
    with patch.object(contracts, "esi") as provider:
        method = provider.client.Contracts.GetCharactersCharacterIdContracts
        method.return_value.results.return_value = [
            contract_for(source, order, title="unrelated"),
            contract,
        ]
        assert check_source(source.pk) == 1
        method.assert_called_once_with(character_id=source.entity_id, token=source.token)
        method.return_value.results.assert_called_once_with(use_etag=False)
        order.refresh_from_db()
        assert order.status == Status.SENT and order.contract_id == contract.contract_id
        assert contracts.sync_source(source.pk) == 0
        order.withdraw_at = timezone.now() - timedelta(hours=4)
        assert not order.can_withdraw
        contract.status = "finished"
        contract.acceptor_id = order.recipient_id
        assert contracts.sync_source(source.pk) == 1
        assert contracts.sync_source(source.pk) == 0
        order.refresh_from_db()
        assert order.status == Status.COMPLETED and order.completed_at
        assert order.events.count() == 3


def test_corporation_matches_correct_outgoing_issuer(seller, order):
    source = contracts.register_source(seller, token_for(seller, corporate=True), True)
    contract = contract_for(source, order, issuer_id=999888, issuer_corporation_id=source.entity_id)
    with patch.object(contracts, "esi") as provider:
        method = provider.client.Contracts.GetCorporationsCorporationIdContracts
        method.return_value.results.return_value = [contract]
        assert contracts.sync_source(source.pk) == 1
        method.assert_called_once_with(corporation_id=source.entity_id, token=source.token)
        char = seller.profile.main_character
        char.corporation_id += 1
        char.save()
        assert contracts.sync_source(source.pk) == 0
        assert method.call_count == 1
        source.refresh_from_db()
        assert source.error


@pytest.mark.parametrize(
    "changes",
    [
        {"title": None},
        {"title": "AA-000"},
        {"issuer_id": 1},
        {"assignee_id": 2},
        {"availability": "public"},
        {"type": "courier"},
        {"for_corporation": True},
        {"price": 250000000.01},
        {"price": None},
        {"reward": 100},
        {"status": "cancelled"},
        {"status": "finished", "acceptor_id": 999},
        {"date_issued": timezone.now() - timedelta(days=1)},
        {"date_expired": timezone.now() - timedelta(days=1)},
    ],
)
def test_unrelated_or_invalid_contract_ignored(source, order, changes):
    assert not contracts.apply_contract(source, order.pk, contract_for(source, order, **changes))
    order.refresh_from_db()
    assert order.status == Status.OPEN and not order.contract_id


def test_rejection_reopens_order_preserves_deadline_and_allows_replacement(source, order):
    original_deadline = order.withdraw_at
    contract = contract_for(source, order)
    assert contracts.apply_contract(source, order.pk, contract)
    contract.status = "rejected"
    assert contracts.apply_contract(source, order.pk, contract)
    order.refresh_from_db()
    assert (
        order.status == Status.OPEN
        and order.withdraw_at == original_deadline
        and not order.contract_id
    )
    replacement = contract_for(
        source, order, contract_id=999, status="finished", acceptor_id=order.recipient_id
    )
    assert contracts.apply_contract(source, order.pk, replacement)
    order.refresh_from_db()
    assert order.status == Status.COMPLETED and order.contract_id == 999


def test_manual_completion_wins_over_in_flight_sync(source, buyer, order):
    contract = contract_for(source, order)
    orders.change_order(buyer, order.pk, order.revision, "confirm")
    assert not contracts.apply_contract(source, order.pk, contract)
    order.refresh_from_db()
    assert order.status == Status.COMPLETED and not order.contract_id


def test_source_privacy_and_periodic_dispatch(client, source, seller, importer, order):
    other = contracts.register_source(importer, token_for(importer), False)
    client.force_login(importer)
    url = path("source", source.pk)
    assert client.post(url, {"action": "disconnect"}).status_code == 404
    assert client.post(url, {"action": "check"}).status_code == 404
    with patch("aamazon.tasks.check_source.delay") as enqueue:
        check_contracts()
        enqueue.assert_called_once_with(source.pk)
        client.force_login(seller)
        assert client.get(url).status_code == 405
        client.post(url, {"action": "check"})
        client.post(url, {"action": "check"})
        assert enqueue.call_count == 2
        client.post(url, {"action": "disconnect"})
        assert ContractSource.objects.get() == other
        assert Token.objects.filter(pk=source.token_id).exists()
        assert not contracts.sync_source(source.pk)


def test_token_loss_and_error_redaction(source, order):
    with patch.object(contracts, "esi") as provider:
        method = provider.client.Contracts.GetCharactersCharacterIdContracts
        method.side_effect = ValueError("private ESI data")
        assert contracts.sync_source(source.pk) == 0
        source.refresh_from_db()
        assert source.last_checked and source.error and "private" not in source.error
        source.token.delete()
        assert contracts.sync_source(source.pk) == 0
        assert method.call_count == 1
    order.refresh_from_db()
    assert order.status == Status.OPEN


def test_disconnected_during_fetch(source, order):
    contract = contract_for(source, order)

    def disconnect(_source):
        _source.delete()
        return [contract]

    with patch.object(contracts, "fetch_contracts", side_effect=disconnect):
        assert contracts.sync_source(source.pk) == 0
    order.refresh_from_db()
    assert order.status == Status.OPEN


def test_broker_failure_allows_retry(client, seller, source):
    from kombu.exceptions import OperationalError

    client.force_login(seller)
    with patch("aamazon.tasks.check_source.delay", side_effect=[OperationalError(), None]) as task:
        first = client.post(path("source", source.pk), {"action": "check"}, follow=True)
        assert b"task queue is unavailable" in first.content
        client.post(path("source", source.pk), {"action": "check"})
        assert task.call_count == 2


def test_permission_loss_stops_esi_access(seller, source, order):
    seller.user_permissions.clear()
    with patch.object(contracts, "esi") as provider:
        assert contracts.sync_source(source.pk) == 0
        assert not provider.mock_calls
    source.refresh_from_db()
    assert source.error
