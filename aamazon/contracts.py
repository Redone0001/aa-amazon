"""Match only outgoing contracts for a seller's explicitly authorized ESI identities."""

import logging
from decimal import Decimal

from allianceauth.authentication.models import CharacterOwnership
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from esi.openapi_clients import ESIClientProvider

from . import __version__
from .embeds import Notice
from .models import ContractSource, Order, Status
from .orders import can_fulfill, record

logger = logging.getLogger(__name__)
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
    issuer = contract.issuer_corporation_id if source.corporate else contract.issuer_id
    return (
        contract.for_corporation == source.corporate
        and issuer == source.entity_id
        and contract.type == "item_exchange"
        and contract.availability == "personal"
        and contract.assignee_id == order.recipient_id
        and (contract.title or "").strip().upper() == order.reference
        and contract.price is not None
        and Decimal(str(contract.price)) == order.total
        and not contract.reward
        and contract.date_issued >= order.committed_at.replace(microsecond=0)
        and (order.contract_id is None or order.contract_id == contract.contract_id)
    )


@transaction.atomic
def apply_contract(source, pk, contract):
    # Recheck after the network round trip. A buyer may already have confirmed or withdrawn.
    order = (
        Order.objects.select_for_update()
        .filter(pk=pk, seller_id=source.seller_id, status__in=(Status.OPEN, Status.SENT))
        .first()
    )
    if not order or not matches(source, order, contract):
        return False

    now = timezone.now()
    if contract.status == "finished" and contract.acceptor_id == order.recipient_id:
        order.status = Status.COMPLETED
        order.completed_at = contract.date_completed or now
        message = f"Contract {contract.contract_id} completed."
        kind = Notice.COMPLETED
    elif contract.status == "outstanding" and contract.date_expired > now:
        if order.status == Status.SENT:
            return False
        order.status = Status.SENT
        message = f"Contract {contract.contract_id} issued."
        kind = Notice.CONTRACT
    elif order.status == Status.SENT and (
        contract.status in {"cancelled", "rejected", "failed", "deleted", "reversed"}
        or (contract.status == "outstanding" and contract.date_expired <= now)
    ):
        order.status = Status.OPEN
        message = f"Contract {contract.contract_id} expired or was cancelled. Order reopened."
        kind = Notice.REOPENED
    else:
        return False

    order.contract_id = contract.contract_id if order.status != Status.OPEN else None
    order.contract_expiry = contract.date_expired if order.contract_id else None
    order.revision += 1
    order.save()
    record(order, "EVE ESI", message, order.buyer, order.seller, kind=kind)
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
        pending = dict(
            Order.objects.filter(
                seller_id=source.seller_id, status__in=(Status.OPEN, Status.SENT)
            ).values_list("reference", "pk")
        )
        for contract in contracts:
            order_pk = pending.get((contract.title or "").strip().upper())
            if order_pk and apply_contract(source, order_pk, contract):
                changed += 1
    ContractSource.objects.filter(pk=pk, token_id=source.token_id).update(
        last_checked=timezone.now(), error=error
    )
    return changed
