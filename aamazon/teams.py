"""Use the AA group as the live membership list. A team never grants permissions."""

from django.contrib.auth import get_user_model
from django.db.models import Q

from .models import Listing, SeedingTeam

SELLER_PERMS = ("aamazon.basic_access", "aamazon.sell")


def eligible(user):
    return bool(
        user.is_active
        and user.has_perms(SELLER_PERMS)
        and getattr(user, "profile", None)
        and user.profile.main_character_id
    )


def for_user(user):
    if not eligible(user):
        return SeedingTeam.objects.none()
    return SeedingTeam.objects.filter(group__user=user)


def managed_teams(user):
    """A manager must also be an eligible seeder on this particular team."""
    if not user.has_perm("aamazon.adjust_team_orders"):
        return SeedingTeam.objects.none()
    return for_user(user)


def candidates(team):
    if not team.group_id:
        return get_user_model().objects.none()
    return (
        get_user_model()
        .objects.filter(groups=team.group_id, is_active=True, profile__main_character__isnull=False)
        .select_related("profile__state", "profile__main_character")
    )


def members(team, *, buyer_id=None):
    return [person for person in candidates(team) if person.pk != buyer_id and eligible(person)]


def can_supply(team, buyer_id):
    return any(person.pk != buyer_id and eligible(person) for person in candidates(team))


def trading_ids(buyer_id):
    """Only another pilot can fulfil a purchase. Recheck when reserving stock."""
    listed = SeedingTeam.objects.filter(
        listing__active=True, listing__deleted_at__isnull=True, group__isnull=False
    ).distinct()
    return [team.pk for team in listed if can_supply(team, buyer_id)]


def matching_offer(team, fields, exclude_pk=None):
    """Stock is shared. A second quantity belongs on the existing offer."""
    return (
        Listing.objects.filter(
            team=team,
            title__iexact=fields["title"],
            category=fields["category"],
            location__iexact=fields["location"],
            description=fields["description"],
            price=fields["price"],
            delivery_hours=fields["delivery_hours"],
        )
        .exclude(pk=exclude_pk)
        .first()
    )


def managed_by(user):
    return Q(seller=user) | Q(team__in=for_user(user))


def available(listing, *, buyer_id):
    if listing.team_id:
        return can_supply(listing.team, buyer_id)
    return listing.seller_id != buyer_id and eligible(listing.seller)
