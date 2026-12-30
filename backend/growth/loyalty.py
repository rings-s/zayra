"""Stamps, rewards and friends (CLIENT-10, GROW-2). Nothing else writes these rows.

Stamps are counted, never stored as a total, so a reversed visit takes its stamp back exactly.
Locks: the appointment first, then the shop's record of the client.
"""

from datetime import timedelta

from billing.plans import has_feature
from businesses.models import BusinessClient
from common.exceptions import DomainError
from django.db.models import Count, IntegerField, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import LoyaltyProgram, LoyaltyStamp, Referral, ReferralCode, RewardRedemption


def program_of(business):
    """The running stamp card, or None. A smaller plan hides it and keeps the stamps."""
    if not has_feature(business, "loyalty"):
        return None
    return (
        LoyaltyProgram.objects.filter(business=business, is_active=True)
        .select_related("reward_service")
        .first()
    )


def _ends(program, last_visit_at):
    if last_visit_at is None:
        return None
    return last_visit_at + timedelta(days=365 * program.ends_after_months // 12)


def _usable(business, client):
    return LoyaltyStamp.objects.filter(
        business=business, client=client, is_void=False, ended_at=None, redemption=None
    )


def with_stamps(queryset):
    """Add `stamps` to a BusinessClient queryset. `card` also applies the end date."""
    counted = (
        _usable(OuterRef("business"), OuterRef("client"))
        .order_by()
        .values("client")
        .annotate(n=Count("pk"))
        .values("n")
    )
    return queryset.annotate(stamps=Coalesce(Subquery(counted, output_field=IntegerField()), 0))


def card(program, known):
    """One client's stamp card. `known` comes from `with_stamps`."""
    ends = _ends(program, known.last_visit_at)
    stamps = 0 if ends and ends < timezone.now() else known.stamps
    return {
        "stamps": stamps,
        "visits_needed": program.visits_needed,
        "rewards_ready": stamps // program.visits_needed,
        "reward_service": program.reward_service_id,
        "reward_name": program.reward_service.name,
        "ends_at": ends if stamps else None,
    }


def _lock_known(appointment):
    return BusinessClient.objects.select_for_update(of=("self",)).get(
        business=appointment.business_id, client=appointment.client_id
    )


# --- Visits -----------------------------------------------------------------------------


def visit_completed(appointment):
    """Inside `complete_visit`, before the client's last visit changes."""
    known = _lock_known(appointment)
    program = program_of(appointment.business)
    if program:
        ends = _ends(program, known.last_visit_at)
        now = timezone.now()
        if ends and ends < now:
            _usable(appointment.business_id, appointment.client_id).update(ended_at=now)
        if not appointment.is_reward:  # a free visit does not pay for the next one
            _stamp(appointment, appointment.client_id, LoyaltyStamp.Reason.VISIT)
    friend = (
        Referral.objects.select_for_update(of=("self",))
        .select_related("referrer")
        .filter(business=appointment.business_id, referred=appointment.client_id, appointment=None)
        .first()
    )
    if friend and known.visits == 0:
        friend.appointment = appointment
        friend.save(update_fields=["appointment"])
        if program and program.friend_stamp and friend.referrer.deleted_at is None:
            _stamp(appointment, friend.referrer_id, LoyaltyStamp.Reason.FRIEND)


def _stamp(appointment, client_id, reason):
    LoyaltyStamp.objects.update_or_create(
        appointment=appointment,
        reason=reason,
        defaults={"is_void": False},
        create_defaults={"business_id": appointment.business_id, "client_id": client_id},
    )


def visit_reversed(appointment):
    appointment.stamps.update(is_void=True)
    Referral.objects.filter(appointment=appointment).update(appointment=None)


# --- Rewards ----------------------------------------------------------------------------


def use_reward(appointment):
    """Makes this visit free and spends the stamps. The caller holds the appointment."""
    from finance.services import net_paid

    if appointment.is_reward:
        return
    program = program_of(appointment.business)
    if program is None:
        raise DomainError("no_loyalty", "This shop has no stamp card right now.")
    if appointment.service_id != program.reward_service_id:
        raise DomainError(
            "not_the_reward",
            f"The reward is {program.reward_service.name}.",
            fields={"service": str(program.reward_service_id)},
        )
    paid, refunded = net_paid(appointment)
    if paid > refunded:
        raise DomainError("already_paid", "Return the payment first, then use the reward.")
    known = _lock_known(appointment)
    ends = _ends(program, known.last_visit_at)
    usable = _usable(appointment.business_id, appointment.client_id).order_by("created_at")
    spend = [] if ends and ends < timezone.now() else list(usable[: program.visits_needed])
    if len(spend) < program.visits_needed:
        raise DomainError(
            "not_enough_stamps",
            f"{len(spend)} of {program.visits_needed} stamps.",
            fields={"stamps": len(spend), "visits_needed": program.visits_needed},
        )
    redemption = RewardRedemption.objects.create(
        business_id=appointment.business_id,
        client_id=appointment.client_id,
        appointment=appointment,
    )
    LoyaltyStamp.objects.filter(pk__in=[stamp.pk for stamp in spend]).update(redemption=redemption)
    _set_price(appointment, is_reward=True, price=0)


def release_reward(appointment):
    """The visit will not happen, or the reward was a mistake. The stamps are free again."""
    if appointment.is_reward:
        RewardRedemption.objects.filter(appointment=appointment).delete()
        _set_price(appointment, is_reward=False, price=appointment.full_price)


def _set_price(appointment, *, is_reward, price):
    from finance.services import paid_status

    appointment.is_reward, appointment.price, appointment.offer = is_reward, price, None
    appointment.payment_status = paid_status(price, 0, 0)
    appointment.save(update_fields=["is_reward", "price", "offer", "payment_status"])


# --- Friends ----------------------------------------------------------------------------


def share_code(business, client):
    if not BusinessClient.objects.filter(business=business, client=client, visits__gt=0).exists():
        raise DomainError("visit_first", "You can invite friends after your first visit.")
    code, _ = ReferralCode.objects.get_or_create(business=business, client=client)
    return code.code


def remember_friend(known, code):
    """Called while booking. A wrong or unfair code is ignored: it must never stop a booking."""
    shared = ReferralCode.objects.filter(
        business=known.business_id, code=code.strip().upper(), client__deleted_at=None
    ).first()
    if shared is None or known.visits or shared.client_id == known.client_id:
        return
    Referral.objects.get_or_create(
        business_id=known.business_id,
        referred_id=known.client_id,
        defaults={"referrer_id": shared.client_id},
    )
