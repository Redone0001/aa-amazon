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


def candidates(team):
    if not team.group_id:
        return get_user_model().objects.none()
    return (
        get_user_model()
        .objects.filter(groups=team.group_id, is_active=True, profile__main_character__isnull=False)
        .select_related("profile__state", "profile__main_character")
    )


def members(team):
    return [person for person in candidates(team) if eligible(person)]


def trading_ids():
    """Hide offers from teams with no eligible seller. Recheck when reserving stock."""
    listed = SeedingTeam.objects.filter(
        listing__active=True, listing__deleted_at__isnull=True, group__isnull=False
    ).distinct()
    return [team.pk for team in listed if any(eligible(person) for person in candidates(team))]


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


def manages(listing, user):
    if listing.team_id:
        return for_user(user).filter(pk=listing.team_id).exists()
    return listing.seller_id == user.pk


def available(listing):
    if listing.team_id:
        return any(eligible(person) for person in candidates(listing.team))
    return eligible(listing.seller)
