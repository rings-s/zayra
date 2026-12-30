"""When a shop has more branches or staff than its plan, the extra ones are paused.

Paused means read-only: nothing new starts, but visits already booked are finished and paid as
usual. We pick first, so nobody waits for the owner; the owner may then choose differently.
"""

from audit.services import record
from bookings.models import Appointment
from businesses.models import Branch
from common.exceptions import DomainError
from common.locks import lock_name
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone
from staff.models import Staff

from .models import Subscription
from .plans import PLANS


def _with_visits(queryset):
    upcoming = Q(appointments__status__in=Appointment.BUSY, appointments__end_at__gt=timezone.now())
    return queryset.annotate(upcoming_visits=Count("appointments", filter=upcoming))


def team_and_branches(business):
    """Everyone the plan counts, kept ones first, then those with the most booked visits."""

    def order(row):
        return (row.is_paused, -row.upcoming_visits, row.created_at)

    branches = _with_visits(Branch.objects.filter(business=business))
    staff = _with_visits(Staff.objects.filter(business=business, is_active=True))
    return sorted(branches, key=order), sorted(staff, key=order)


def _lock(business):
    # The same locks as `check_limit`, so nobody is added while we count.
    lock_name(f"branches:{business.pk}")
    lock_name(f"staff:{business.pk}")


def _apply(rows, kept):
    """Save who is paused. True if someone was working until now."""
    pause = [row.pk for row in rows if row.pk not in kept and not row.is_paused]
    resume = [row.pk for row in rows if row.pk in kept and row.is_paused]
    if rows:
        model = type(rows[0])
        model.objects.filter(pk__in=pause).update(is_paused=True)
        model.objects.filter(pk__in=resume).update(is_paused=False)
    return bool(pause)


@transaction.atomic
def fit_to_plan(subscription, *, plan_changed):
    """Pause what does not fit. A new plan also brings back whatever fits again.

    Without a new plan, free places stay free: the owner may have left them on purpose.
    Returns True when something was paused.
    """
    _lock(subscription.business)
    limits = PLANS[subscription.plan]
    branches, staff = team_and_branches(subscription.business)

    def pick(rows, limit):
        rows = rows if plan_changed else [row for row in rows if not row.is_paused]
        return {row.pk for row in rows[:limit]}

    kept_branches = pick(branches, limits["branches"])
    kept_staff = pick([s for s in staff if s.branch_id in kept_branches], limits["staff"])
    paused = [_apply(branches, kept_branches), _apply(staff, kept_staff)]
    return any(paused)


@transaction.atomic
def choose(*, access, branches, staff):
    """The owner says which branches and people keep working. Everything else is paused."""
    _lock(access.business)
    subscription = Subscription.objects.get(business=access.business)
    all_branches, all_staff = team_and_branches(access.business)
    branches, staff = set(branches), set(staff)
    for name, wanted, rows in (("branches", branches, all_branches), ("staff", staff, all_staff)):
        if wanted - {row.pk for row in rows}:
            raise DomainError(
                "invalid", "Some of these are not yours.", status=400, fields={name: ["Not found."]}
            )
        limit = PLANS[subscription.plan][name]
        if len(wanted) > limit:
            raise DomainError(
                "plan_limit",
                f"Your plan includes {limit} {name}.",
                status=403,
                fields={"limit": limit, "name": name},
            )
    if any(row.pk in staff and row.branch_id not in branches for row in all_staff):
        raise DomainError(
            "staff_in_paused_branch", "Move this person to a branch you keep first.", status=400
        )
    before = _kept(all_branches, all_staff)
    _apply(all_branches, branches)
    _apply(all_staff, staff)
    Subscription.objects.filter(pk=subscription.pk).update(keep_chosen_at=timezone.now())
    after = _kept(*team_and_branches(access.business))
    record(access, "plan.kept_changed", subscription, before=before, after=after)


def _kept(branches, staff):
    return {
        "branches": [row.pk for row in branches if not row.is_paused],
        "staff": [row.pk for row in staff if not row.is_paused],
    }


def needs_choice(subscription):
    """We picked for the owner, and they have not looked yet."""
    if subscription.keep_chosen_at:
        return False
    paused = {"business": subscription.business_id, "is_paused": True}
    return Branch.objects.filter(**paused).exists() or Staff.objects.filter(**paused).exists()
