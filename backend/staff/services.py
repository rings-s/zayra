from audit.services import record
from billing.plans import check_limit
from bookings.models import StaffService
from common.exceptions import DomainError
from common.viewsets import refuse_paused as refuse_paused_branch
from django.db import transaction

from .models import Staff, StaffSchedule

WEEK = 7 * 24 * 60


def _active_count(business):
    return Staff.objects.bookable().filter(business=business).count


def _set_services(staff, services):
    StaffService.objects.filter(staff=staff).delete()
    StaffService.objects.bulk_create(
        StaffService(business=staff.business, staff=staff, service=service)
        for service in set(services)
    )


def refuse_paused(staff):
    if staff.is_paused:
        raise DomainError(
            "staff_paused", "Your plan does not include this person right now.", status=403
        )


@transaction.atomic
def add_staff(*, access, services=(), **fields):
    check_limit(access.business, "staff", _active_count(access.business))
    staff = Staff.objects.create(business=access.business, **fields)
    _set_services(staff, services)
    return staff


@transaction.atomic
def change_staff(*, access, staff, services=None, **fields):
    # Locked and read again: a plan change may pause this person at the same moment.
    staff = Staff.objects.select_for_update(of=("self",)).select_related("branch").get(pk=staff.pk)
    if staff.is_paused and (services is not None or fields.keys() - {"branch", "is_active"}):
        refuse_paused(staff)
    if fields.get("is_active") is False:
        staff.is_paused = False  # someone who left needs no place
    if fields.get("is_active") and not staff.is_active:
        refuse_paused_branch(fields.get("branch", staff.branch))
        check_limit(access.business, "staff", _active_count(access.business))
    old_rate = staff.commission_rate
    for name, value in fields.items():
        setattr(staff, name, value)
    staff.save()
    if services is not None:
        _set_services(staff, services)
    if staff.commission_rate != old_rate:
        record(
            access,
            "staff.commission_changed",
            staff,
            before={"commission_rate": old_rate},
            after={"commission_rate": staff.commission_rate},
        )
    return staff


@transaction.atomic
def set_schedule(staff, shifts):
    """Replace the weekly schedule. Existing visits are not moved."""
    minutes = []
    for shift in shifts:
        start = shift["day_of_week"] * 1440 + _minutes(shift["start_time"])
        length = _minutes(shift["end_time"]) - _minutes(shift["start_time"])
        minutes.append((start, start + (length if length > 0 else length + 1440)))
    minutes.sort()
    # Compare the last shift of the week with the first one of the next week too.
    following = [*minutes[1:], *[(s + WEEK, e + WEEK) for s, e in minutes[:1]]]
    if any(end > next_start for (_, end), (next_start, _) in zip(minutes, following, strict=True)):
        raise DomainError("shifts_overlap", "Two shifts overlap.", status=400)
    StaffSchedule.objects.filter(staff=staff).delete()
    return StaffSchedule.objects.bulk_create(
        StaffSchedule(business_id=staff.business_id, staff=staff, **shift) for shift in shifts
    )


def _minutes(time):
    return time.hour * 60 + time.minute
