"""Match only outgoing contracts for a seller's explicitly authorized ESI identities."""

import logging
from decimal import Decimal

from allianceauth.authentication.models import CharacterOwnership
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from esi.openapi_clients import ESIClientProvider

from . import __version__, fulfillment
from .embeds import Notice
from .models import CombinedContract, ContractSource, Order, Status
from .orders import can_fulfill, commit_terms, record, reopen_group

logger = logging.getLogger(__name__)
TRACKED_STATUSES = (Status.QUOTED, Status.OPEN, Status.SENT)
CHARACTER_SCOPE = "esi-contracts.read_character_contracts.v1"
CORPORATION_SCOPE = "esi-contracts.read_corporation_contracts.v1"
esi = ESIClientProvider(
    compatibility_date="2026-11-19",
    ua_appname="AAmazon",
    ua_version=__version__,
    operations=["GetCharactersCharacterIdContracts", "GetCorporationsCorporationIdContracts"],
)


def identity(user, token, corporate):
    scope = CORPORATION_SCOPE if corporate else CHARACTER_SCOPE
    if not token or token.user_id != user.pk or not token.scopes.filter(name=scope).exists():
        raise PermissionDenied
    ownership = (
        CharacterOwnership.objects.select_related("character")
        .filter(
            user=user,
            character__character_id=token.character_id,
            owner_hash=token.character_owner_hash,
        )
        .first()
    )
    if not ownership:
        raise PermissionDenied
    char = ownership.character
    if corporate:
        return char.corporation_id, char.corporation_name, char.character_name
    return char.character_id, char.character_name, char.character_name


def register_source(user, token, corporate):
    entity_id, name, pilot = identity(user, token, corporate)
    source, _ = ContractSource.objects.update_or_create(
        seller=user,
        corporate=corporate,
        entity_id=entity_id,
        defaults={
            "name": name,
            "authorized_by": pilot,
            "token": token,
            "last_checked": None,
            "error": "",
        },
    )
    return source


def fetch_contracts(source):
    user = source.seller
    if not user.has_perm("aamazon.basic_access") or not can_fulfill(user):
        raise PermissionDenied
    entity_id, _, _ = identity(user, source.token, source.corporate)
    if entity_id != source.entity_id:
        raise PermissionDenied
    client = esi.client.Contracts
    if source.corporate:
        operation = client.GetCorporationsCorporationIdContracts(
            corporation_id=entity_id, token=source.token
        )
    else:
        operation = client.GetCharactersCharacterIdContracts(
            character_id=entity_id, token=source.token
        )
    return operation.results(use_etag=False)


def matches(source, order, contract):
    delivery = order.combined or order
    if order.is_import and order.quote_started_at:
        # A previous quote may have had the same importer, reference and price.
        earliest = order.quote_started_at
    else:
        started = (
            order.combined.created_at
            if order.combined_id
            else (order.claimed_at or order.committed_at)
        )
        if not started:
            return False
        earliest = started.replace(microsecond=0)
        if order.team_id and not order.combined_id:
            # An unsynced contract for a different fit can have the same price and ID.
            revised = (
                order.events.filter(previous_unit_price__isnull=False)
                .values_list("created_at", flat=True)
                .first()
            )
            if revised:
                earliest = max(earliest, revised)
    issuer = contract.issuer_corporation_id if source.corporate else contract.issuer_id
    return (
        contract.for_corporation == source.corporate
        and issuer == source.entity_id
        and contract.type == "item_exchange"
        and contract.availability == "personal"
        and contract.assignee_id == order.recipient_id
        and (contract.title or "").strip().upper() == delivery.reference
        and contract.price is not None
        and Decimal(str(contract.price)) == delivery.total
        and not contract.reward
        and contract.date_issued >= earliest
        and (delivery.contract_id is None or delivery.contract_id == contract.contract_id)
    )


@transaction.atomic
def apply_contract(source, pk, contract):
    # Recheck after the network round trip. A buyer may already have confirmed or withdrawn.
    candidates = Order.objects.filter(
        pk=pk, seller_id=source.seller_id, status__in=TRACKED_STATUSES
    )
    group_id = candidates.values_list("combined_id", flat=True).first()
    if group_id:
        rows = fulfillment.lock_group(group_id)
        if not any(row.pk == pk for row in rows):
            return False
    else:
        rows = list(candidates.select_for_update().filter(combined=None))
    if not rows:
        return False
    order = rows[0]
    pending = order.pending_quote
    if pending and not source.seller.has_perms(("aamazon.basic_access", "aamazon.import_goods")):
        return False
    if (
        order.seller_id != source.seller_id
        or not (order.is_live or pending)
        or not matches(source, order, contract)
    ):
        return False
    if not order.eve_contract_id and (
        Order.objects.filter(contract_id=contract.contract_id).exists()
        or CombinedContract.objects.filter(contract_id=contract.contract_id).exists()
    ):
        return False

    now = timezone.now()
    if contract.status == "finished" and contract.acceptor_id == order.recipient_id:
        status = Status.COMPLETED
        completed_at = contract.date_completed or getattr(contract, "date_accepted", None) or now
        message = f"Contract {contract.contract_id} completed."
        if pending:
            # One atomic transition and one completion notice. Never ask the importer
            # to send another contract for goods the buyer has already received.
            commit_terms(order, accepted_at=completed_at)
            message = f"Quote accepted automatically and order completed through EVE contract {contract.contract_id}."
        kind = Notice.COMPLETED
    elif contract.status == "outstanding" and contract.date_expired > now:
        if order.eve_contract_id:
            return False
        status = Status.QUOTED if pending else Status.SENT
        message = f"Contract {contract.contract_id} issued."
        if pending:
            message += " Quote still pending. Accepting the contract in EVE also accepts the quote."
        kind = Notice.CONTRACT
    elif order.eve_contract_id and (
        contract.status in {"cancelled", "rejected", "failed", "deleted", "reversed"}
        or (contract.status == "outstanding" and contract.date_expired <= now)
    ):
        status = Status.QUOTED if pending else Status.OPEN
        message = f"Contract {contract.contract_id} is no longer available. "
        message += "Quote still pending." if pending else "Order reopened."
        kind = Notice.REOPENED
    else:
        return False

    if group_id:
        if status == Status.OPEN:
            reopen_group(rows, message)
            return True
        order.combined.contract_id = contract.contract_id
        order.combined.save(update_fields=["contract_id"])
    else:
        if pending:
            order.claimed_at = order.quote_started_at
        order.contract_id = None if kind is Notice.REOPENED else contract.contract_id
    for row in rows:
        row.status = status
        if status == Status.COMPLETED:
            row.completed_at = completed_at
        row.contract_expiry = contract.date_expired if row.eve_contract_id else None
        row.revision += 1
        row.save()
        record(row, "EVE ESI", message, kind=kind)
    return True


def sync_source(pk):
    source = ContractSource.objects.select_related("seller", "token").filter(pk=pk).first()
    if not source:
        return 0
    error = ""
    changed = 0
    try:
        contracts = fetch_contracts(source)
    except PermissionDenied:
        error = "Authorization no longer matches. Reconnect this source."
    except Exception as exc:
        # Never pass OAuth details or private contract data to logs or the marketplace.
        logger.warning("Contract check for source %s failed (%s)", pk, type(exc).__name__)
        error = "ESI check failed. Check access and corporation roles, then retry."
    else:
        # Ignore disconnected or replaced credentials, and never persist unrelated ESI rows.
        if not ContractSource.objects.filter(pk=pk, token_id=source.token_id).exists():
            return 0
        pending = {
            combined or reference: order_pk
            for reference, combined, order_pk in Order.objects.filter(
                seller_id=source.seller_id, status__in=TRACKED_STATUSES
            ).values_list("reference", "combined__reference", "pk")
        }
        for contract in contracts:
            order_pk = pending.get((contract.title or "").strip().upper())
            if order_pk and apply_contract(source, order_pk, contract):
                changed += 1
    ContractSource.objects.filter(pk=pk, token_id=source.token_id).update(
        last_checked=timezone.now(), error=error
    )
    return changed
