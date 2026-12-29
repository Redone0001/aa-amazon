from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from allianceauth.authentication.models import CharacterOwnership
from allianceauth.eveonline.models import EveCharacter
from django.contrib.auth.models import Permission, User
from django.urls import reverse
from django.utils import timezone
from esi.models import Scope, Token

from aamazon import contracts


def path(name, *args):
    return reverse(f"aamazon:{name}", args=args)


def pilot(name, number, *permissions):
    user = User.objects.create_user(username=name)
    char = add_character(user, name, number)
    user.profile.main_character = char
    user.profile.save()
    user.user_permissions.add(
        *Permission.objects.filter(content_type__app_label="aamazon", codename__in=permissions)
    )
    return user


def add_character(user, name, number):
    char = EveCharacter.objects.create(
        character_id=number,
        character_name=name,
        corporation_name="Aurora Logistics",
        corporation_id=98000123,
    )
    CharacterOwnership.objects.create(user=user, character=char, owner_hash=f"owner{number}")
    return char


def token_for(user, char=None, corporate=False):
    char = char or user.profile.main_character
    with patch.object(EveCharacter.objects, "get_or_create_esi", return_value=char):
        token = Token.objects.create(
            user=user,
            character_id=char.character_id,
            character_name=char.character_name,
            character_owner_hash=char.character_ownership.owner_hash,
            access_token="test-only",
            refresh_token="test-only",
        )
    scope_name = contracts.CORPORATION_SCOPE if corporate else contracts.CHARACTER_SCOPE
    token.scopes.add(Scope.objects.get_or_create(name=scope_name)[0])
    return token


def contract_for(source, order, **changes):
    values = dict(
        issuer_id=source.token.character_id,
        issuer_corporation_id=98000123,
        assignee_id=order.recipient_id,
        title=order.reference,
        price=float(order.total),
        availability="personal",
        date_issued=timezone.now(),
        type="item_exchange",
        reward=0,
        acceptor_id=0,
        status="outstanding",
        contract_id=4100042,
        date_completed=None,
        for_corporation=source.corporate,
        date_expired=timezone.now() + timedelta(days=7),
    )
    return SimpleNamespace(**(values | changes))
