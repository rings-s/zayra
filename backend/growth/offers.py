"""Prices in quiet hours (GROW-3). The server decides the price; apps only show it."""

from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from billing.plans import has_feature
from bookings.availability import _shifts
from bookings.models import Appointment
from bookings.search import PARTS
from common.exceptions import DomainError
from django.db.models import Q
from django.utils import timezone
from finance import ledger, reports
from staff.models import Staff, StaffSchedule, TimeOff

from .models import Offer

QUIET_PERCENT = 40
LOOK_BACK_DAYS = 28


def live(business):
    """Offers a client can still book, with their services loaded."""
    if not has_feature(business, "offers"):
        return []
    today = timezone.now().astimezone(business.zone).date()
    return list(
        Offer.objects.filter(business=business, stopped_at=None, end_on__gte=today)
        .select_related("branch")
        .prefetch_related("services")
        .order_by("-percent", "pk")
    )


def is_live(offer):
    today = timezone.now().astimezone(offer.business.zone).date()
    return (
        offer.stopped_at is None and offer.end_on >= today and has_feature(offer.business, "offers")
    )


def _fits_time(offer, branch, start_at):
    local = start_at.astimezone(branch.zone)
    return (
        offer.branch_id in (None, branch.pk)
        and offer.start_on <= local.date() <= offer.end_on
        and local.weekday() in offer.days
        and (offer.from_time is None or offer.from_time <= local.time() < offer.to_time)
    )


def covers(offer, visit):
    """Does a visit that already has this price keep it at its new time? Also after a stop."""
    return _fits_time(offer, visit.branch, visit.start_at)


def discounted(price, percent):
    return ledger.to_money(price * (100 - percent) / Decimal(100))


def best(offers, service, branch, start_at):
    """(price, offer). `offers` comes from `live`, best percent first. Offers never add up."""
    for offer in offers:
        if service in offer.services.all() and _fits_time(offer, branch, start_at):
            return discounted(service.price, offer.percent), offer
    return service.price, None


def price_at(service, branch, start_at):
    return best(live(branch.business), service, branch, start_at)


def stop(offer):
    """Visits already booked keep their price."""
    if offer.stopped_at is None:
        offer.stopped_at = timezone.now()
        offer.save(update_fields=["stopped_at"])
    return offer


def check(access, services, percent):
    """What one visit leaves before and after the discount, so nobody sells at a loss by accident.

    Rent and salaries are left out: they are paid in a quiet hour either way.
    """
    today = ledger.local_today(access.business)
    scope = reports.Scope(access, "money.view", today, today)
    rows = {row["service"]: row for row in reports.services(scope)[1]}
    answer = []
    for service in services:
        row = rows.get(service.pk)
        if row is None:
            raise DomainError("service_unavailable", "This service is turned off.", status=400)
        share = (100 - percent) / Decimal(100)
        kept = row["price"] - row["products_used"] - row["commission"]
        after = (row["price"] - row["commission"]) * share - row["products_used"]
        answer.append(
            {
                "service": service.pk,
                "name": service.name,
                "price": service.price,
                "offer_price": discounted(service.price, percent),
                "kept": ledger.to_money(kept),
                "kept_with_offer": ledger.to_money(after),
                "loses_money": after <= 0,
            }
        )
    return answer


# --- Working time against booked time (GROW-3, STAFF-3) ---------------------------------


def _minutes(delta):
    return int(delta.total_seconds() // 60)


def working_blocks(people, first, last):
    """(staff, branch, start, end) for every shift that starts on these days, without time off.

    Uses today's schedules: we do not keep old ones.
    """
    people = list(people.select_related("branch"))
    rows, away = defaultdict(list), defaultdict(list)
    for row in StaffSchedule.objects.filter(staff__in=people):
        rows[row.staff_id].append(row)
    for off in TimeOff.objects.filter(
        staff__in=people,
        start_at__date__lte=last + timedelta(days=2),
        end_at__date__gte=first - timedelta(days=1),
    ).order_by("start_at"):
        away[off.staff_id].append((off.start_at, off.end_at))
    for member in people:
        zone = member.branch.zone
        # Someone who joined last week did not have free time before that.
        day = max(first, member.created_at.astimezone(zone).date())
        while day <= last:
            for shift in _shifts(rows[member.pk], day, zone):
                if shift.start.astimezone(zone).date() != day:
                    continue
                start = shift.start
                for off_start, off_end in away[member.pk]:
                    if off_start < shift.end and off_end > start:
                        if off_start > start:
                            yield member, start, off_start
                        start = max(start, off_end)
                if start < shift.end:
                    yield member, start, shift.end
            day += timedelta(days=1)


def _by_part(start, end, zone):
    """Split a block into (weekday, part of the day, minutes) in local time."""
    start, end = start.astimezone(zone), end.astimezone(zone)
    while start < end:
        midnight = datetime.combine(start.date(), datetime.min.time(), tzinfo=zone)
        for part, (_, until) in PARTS.items():
            if start.hour < until:
                stop_at = min(end, midnight + timedelta(hours=until))
                yield start.weekday(), part, _minutes(stop_at - start)
                start = stop_at
                break


def quiet_hours(access):
    """The emptiest times of the last four weeks, with no offer yet. At most three."""
    business = access.business
    today = ledger.local_today(business)
    first, last = today - timedelta(days=LOOK_BACK_DAYS), today - timedelta(days=1)
    people = Staff.objects.bookable().filter(business=business, branch__is_paused=False)
    open_minutes, booked = defaultdict(int), defaultdict(int)
    branches = {}
    for member, start, end in working_blocks(people, first, last):
        branches[member.branch_id] = member.branch
        for weekday, part, minutes in _by_part(start, end, member.branch.zone):
            open_minutes[member.branch_id, weekday, part] += minutes
    visits = Appointment.objects.filter(
        Q(start_at__date__gte=first - timedelta(days=1)),
        business=business,
        staff__in=people,
        status__in=["completed", "checked_in", "in_progress", "confirmed"],
        start_at__lt=timezone.now(),
    ).select_related("branch")
    for visit in visits:
        zone = visit.branch.zone
        if not first <= visit.start_at.astimezone(zone).date() <= last:
            continue
        for weekday, part, minutes in _by_part(visit.start_at, visit.end_at, zone):
            booked[visit.branch_id, weekday, part] += minutes
    if not booked:
        return []  # a new shop is not quiet, it is new
    running = live(business)
    found = []
    for (branch_id, weekday, part), minutes in open_minutes.items():
        percent = round(100 * booked[branch_id, weekday, part] / minutes)
        has_offer = any(
            offer.branch_id in (None, branch_id) and weekday in offer.days for offer in running
        )
        if minutes >= 4 * 60 and percent < QUIET_PERCENT and not has_offer:
            found.append(
                {
                    "branch": branch_id,
                    "branch_name": branches[branch_id].name,
                    "day": weekday,
                    "part": part,
                    "booked_percent": percent,
                }
            )
    found.sort(key=lambda row: (row["booked_percent"], row["day"]))
    return found[:3]
