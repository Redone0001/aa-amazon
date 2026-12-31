"""An importer can contract before commitment. Only acceptance completes a quote."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from aamazon import contracts, orders, sales, tasks
from aamazon.embeds import Notice, message_payload
from aamazon.models import Status, order_reference

from .helpers import add_character, contract_for, path, token_for

TERMS = {"price": Decimal("186000000.05"), "delivery_hours": 24}


@pytest.fixture
def quote(buyer, importer):
    request = orders.place_order(
        buyer,
        dict(
            recipient=add_character(buyer, "Receiver Alt", 99199101),
            title="Resupply",
            items="Damage Control II  2",
            note="Private note",
            ticket=order_reference(),
            location="Jita",
        ),
    )
    return orders.change_order(importer, request.pk, request.revision, "quote", TERMS)


@pytest.fixture
def source(importer):
    return contracts.register_source(importer, token_for(importer), False)


def finished(source, order, **changes):
    return contract_for(
        source,
        order,
        **(
            {
                "status": "finished",
                "acceptor_id": order.recipient_id,
                "date_completed": timezone.now(),
            }
            | changes
        ),
    )


def test_quote_copy_values_and_warnings_only_for_participants(
    client, buyer, importer, seller, quote
):
    url = path("order", quote.pk)
    client.force_login(importer)
    html = client.get(url).content.decode()
    for value in ["Receiver Alt", "186000000.05", quote.reference]:
        assert f'data-copy="{value}"' in html
    assert "AAmazon cannot cancel an EVE contract" in html and "Retract quote" in html
    assert "Contract sync" in html and "Request buyer confirmation" not in html
    client.force_login(buyer)
    html = client.get(url).content.decode()
    assert "AAmazon cannot cancel an EVE contract" in html and "Accept quote" in html
    assert "Copy contract title" not in html and "Decline quote" in html
    client.force_login(seller)
    assert client.get(url).status_code == 404


@pytest.mark.parametrize("corporate", [False, True])
@pytest.mark.parametrize("outstanding_first", [False, True])
def test_scheduled_quote_sync_and_completion(buyer, importer, quote, corporate, outstanding_first):
    source = contracts.register_source(
        importer, token_for(importer, corporate=corporate), corporate
    )
    with patch("aamazon.tasks.check_source.delay") as enqueue:
        tasks.check_contracts()
        enqueue.assert_called_once_with(source.pk)
    contract = contract_for(source, quote)
    if corporate:
        contract.issuer_id = 102030
        contract.issuer_corporation_id = source.entity_id
    with patch.object(contracts, "fetch_contracts", return_value=[contract]):
        if outstanding_first:
            assert contracts.sync_source(source.pk) == 1
            assert contracts.sync_source(source.pk) == 0
            quote.refresh_from_db()
            assert quote.pending_quote and quote.contract_id == contract.contract_id
            assert quote.can_withdraw and not quote.committed_at and not quote.due_at
            assert not quote.withdraw_at and not quote.is_live
            assert sales.purchase_totals(buyer)[0]["total"] == 0
            with pytest.raises(PermissionDenied):
                orders.change_order(buyer, quote.pk, quote.revision, "confirm")
        contract.status = "finished"
        contract.acceptor_id = quote.recipient_id
        contract.date_completed = timezone.now()
        assert contracts.sync_source(source.pk) == 1
        assert contracts.sync_source(source.pk) == 0
    quote.refresh_from_db()
    assert quote.status == Status.COMPLETED
    assert quote.committed_at == quote.completed_at == contract.date_completed
    assert quote.due_at == quote.committed_at + timedelta(hours=24)
    assert quote.contract_id == contract.contract_id and not quote.can_withdraw
    assert sales.purchase_totals(buyer)[0]["total"] == 0
    assert quote.events.filter(message__contains="accepted automatically").count() == 1
    with patch("aamazon.tasks.check_source.delay") as enqueue:
        tasks.check_contracts()
        enqueue.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"title": "not the quote"},
        {"assignee_id": 99000002},
        {"acceptor_id": 99000002},
        {"price": 186000000},
        {"reward": 1},
        {"issuer_id": 123},
        {"availability": "public"},
        {"type": "courier"},
        {"for_corporation": True},
        {"status": "deleted"},
        {"date_issued": timezone.now() - timedelta(days=1)},
    ],
)
def test_mismatching_contract_cannot_commit_quote(quote, source, change):
    assert not contracts.apply_contract(source, quote.pk, finished(source, quote, **change))
    quote.refresh_from_db()
    assert quote.pending_quote and quote.contract_id is None and not quote.committed_at


@pytest.mark.parametrize(
    "status", ["deleted", "cancelled", "failed", "rejected", "outstanding", "reversed"]
)
def test_early_contract_closes_without_accepting_quote(quote, source, status):
    c = contract_for(source, quote)
    assert contracts.apply_contract(source, quote.pk, c)
    assert not contracts.apply_contract(source, quote.pk, finished(source, quote, contract_id=42))
    c.status = status
    c.date_expired = timezone.now() - timedelta(minutes=1)
    assert contracts.apply_contract(source, quote.pk, c)
    assert not contracts.apply_contract(source, quote.pk, c)
    quote.refresh_from_db()
    assert quote.pending_quote and quote.can_withdraw and quote.committed_at is None
    assert quote.contract_id is None and quote.contract_expiry is None
    assert contracts.apply_contract(source, quote.pk, finished(source, quote, contract_id=100))


@pytest.mark.parametrize(
    "action,by_buyer", [("release", True), ("release", False), ("withdraw", True)]
)
def test_ending_pending_quote_stops_tracking_old_contract(
    quote, source, buyer, importer, action, by_buyer
):
    contract = contract_for(source, quote)
    assert contracts.apply_contract(source, quote.pk, contract)
    quote.refresh_from_db()
    result = orders.change_order(buyer if by_buyer else importer, quote.pk, quote.revision, action)
    assert result.status == (Status.REQUESTED if action == "release" else Status.WITHDRAWN)
    assert result.contract_id is None and result.contract_expiry is None
    contract.status = "finished"
    contract.acceptor_id = quote.recipient_id
    assert not contracts.apply_contract(source, quote.pk, contract)
    if action == "release":
        new = orders.change_order(importer, result.pk, result.revision, "quote", TERMS)
        assert not contracts.apply_contract(source, new.pk, contract)
        assert contracts.apply_contract(source, new.pk, finished(source, new, contract_id=47))


@pytest.mark.parametrize("tracked", [False, True])
def test_aa_acceptance_keeps_contract_issued_before_click(quote, source, buyer, tracked):
    # An unaccepted quote created before early contracting was supported.
    quote.claimed_at = None
    quote.save(update_fields=["claimed_at"])
    start = quote.updated_at
    c = contract_for(source, quote)
    if tracked:
        assert contracts.apply_contract(source, quote.pk, c)
        quote.refresh_from_db()
    result = orders.change_order(buyer, quote.pk, quote.revision, "accept")
    assert result.status == (Status.SENT if tracked else Status.OPEN)
    assert result.claimed_at == start and result.committed_at >= c.date_issued
    assert sales.purchase_totals(buyer)[0]["total"] == result.total
    if tracked:
        assert result.contract_id == c.contract_id
        assert "Contract title" not in str(
            message_payload(result.events.first(), Notice.ACCEPTED, buyer=False)
        )
    c.status = "finished"
    c.acceptor_id = quote.recipient_id
    assert contracts.apply_contract(source, quote.pk, c)
    result.refresh_from_db()
    assert result.status == Status.COMPLETED


def test_stale_decline_and_importer_permission_loss(quote, source, buyer, importer, seller):
    other = contracts.register_source(seller, token_for(seller), False)
    assert not contracts.apply_contract(other, quote.pk, finished(other, quote))
    assert contracts.apply_contract(source, quote.pk, contract_for(source, quote))
    with pytest.raises(ValidationError):
        orders.change_order(buyer, quote.pk, quote.revision, "release")
    importer.user_permissions.remove(importer.user_permissions.get(codename="import_goods"))
    source.refresh_from_db()
    assert not contracts.apply_contract(source, quote.pk, finished(source, quote))
