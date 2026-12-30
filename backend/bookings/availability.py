"""Which times are free. Read-only: the database has the final say when a time is taken."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from businesses.models import Room
from django.db.models import Q
from django.utils import timezone
from staff.models import Staff, StaffSchedule, TimeOff

from .models import Appointment

SLOT_STEP = timedelta(minutes=15)
BOOK_AHEAD = timedelta(days=90)


@dataclass(frozen=True)
class Shift:
    start: datetime
    end: datetime
    buffer: timedelta


def day_bounds(branch, day):
    """The branch's local day as two UTC moments. It lasts 23 or 25 hours when clocks change."""
    start = datetime.combine(day, datetime.min.time(), tzinfo=branch.zone)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=branch.zone)
    return start.astimezone(UTC), end.astimezone(UTC)


def _shifts(rows, day, zone):
    """Real shifts that touch this local day, including one that began the evening before."""
    for row in rows:
        for date in (day - timedelta(days=1), day):
            if row.day_of_week != date.weekday():
                continue
            crosses_midnight = row.end_time <= row.start_time
            end_date = date + timedelta(days=1) if crosses_midnight else date
            yield Shift(
                datetime.combine(date, row.start_time, tzinfo=zone).astimezone(UTC),
                datetime.combine(end_date, row.end_time, tzinfo=zone).astimezone(UTC),
                timedelta(minutes=row.buffer_minutes),
            )


def busy_appointments(now=None):
    """Everything that holds its time, without holds that have run out."""
    now = now or timezone.now()
    return Appointment.objects.filter(status__in=Appointment.BUSY).exclude(
        status=Appointment.Status.PENDING, hold_expires_at__lte=now
    )


def _overlaps(ranges, start, end):
    return any(busy_start < end and start < busy_end for busy_start, busy_end in ranges)


class Calendar:
    """Everything needed to answer "is this free?" for one branch, service and local day."""

    def __init__(self, branch, service, day, *, staff=None, ignore=None):
        self.branch, self.service, self.day = branch, service, day
        self.now = timezone.now()
        self.duration = timedelta(minutes=service.duration_minutes)
        self.day_start, self.day_end = day_bounds(branch, day)
        # Wide enough for a shift from the evening before and one that ends after midnight.
        window = (self.day_start - timedelta(days=1), self.day_end + timedelta(days=1))

        team = Staff.objects.bookable().filter(branch=branch, services=service)
        if staff is not None:
            team = team.filter(pk=staff.pk)
        self.team = {member.pk: member for member in team}

        rows = defaultdict(list)
        for row in StaffSchedule.objects.filter(staff__in=self.team):
            rows[row.staff_id].append(row)
        self.shifts = {pk: list(_shifts(rows[pk], day, branch.zone)) for pk in self.team}

        self.rooms = []
        if service.needs_room:
            self.rooms = list(
                Room.objects.filter(branch=branch, is_active=True, services=service).order_by("pk")
            )

        self.staff_busy, self.room_busy = defaultdict(list), defaultdict(list)
        self.booked = defaultdict(timedelta)
        visits = busy_appointments(self.now).filter(
            Q(staff__in=self.team) | Q(room__in=self.rooms),
            start_at__lt=window[1],
            blocked_until__gt=window[0],
        )
        if ignore is not None:
            visits = visits.exclude(pk=ignore.pk)
        for visit in visits.only("staff_id", "room_id", "start_at", "end_at", "blocked_until"):
            taken = (visit.start_at, visit.blocked_until)
            self.staff_busy[visit.staff_id].append(taken)
            self.room_busy[visit.room_id].append(taken)
            if self.day_start <= visit.start_at < self.day_end:
                self.booked[visit.staff_id] += visit.end_at - visit.start_at
        for off in TimeOff.objects.filter(
            staff__in=self.team, start_at__lt=window[1], end_at__gt=window[0]
        ):
            self.staff_busy[off.staff_id].append((off.start_at, off.end_at))

    def by_load(self):
        """Fewest booked hours first, so "any staff" shares the work fairly (STAFF-3)."""
        return sorted(self.team.values(), key=lambda member: (self.booked[member.pk], member.pk))

    def free_rooms(self, start, blocked_until):
        return [
            room
            for room in self.rooms
            if not _overlaps(self.room_busy[room.pk], start, blocked_until)
        ]

    def blocked_until(self, staff_id, start, *, on_grid=False, outside_hours=False):
        """When the staff member is free again after this visit, or None if it cannot fit."""
        end = start + self.duration
        shift = next(
            (s for s in self.shifts[staff_id] if s.start <= start and end + s.buffer <= s.end), None
        )
        if shift is None and not outside_hours:
            return None
        if shift and on_grid and (start - shift.start) % SLOT_STEP:
            return None
        blocked_until = end + (shift.buffer if shift else timedelta(0))
        if _overlaps(self.staff_busy[staff_id], start, blocked_until):
            return None
        if self.service.needs_room and not self.free_rooms(start, blocked_until):
            return None
        return blocked_until

    def slots(self, *, earliest=None):
        """Free start times of this local day: {start: [staff ids]}, in order."""
        earliest = max(earliest or self.now, self.now)
        latest = min(self.day_end, self.now + BOOK_AHEAD)
        free = defaultdict(list)
        for member in self.by_load():
            for shift in self.shifts[member.pk]:
                start = shift.start
                while start + self.duration + shift.buffer <= shift.end:
                    if (
                        max(self.day_start, earliest) <= start < latest
                        and self.blocked_until(member.pk, start) is not None
                    ):
                        free[start].append(member.pk)
                    start += SLOT_STEP
        return dict(sorted(free.items()))


def local_day(branch, moment):
    return moment.astimezone(branch.zone).date()


def nearest_free_times(branch, service, start_at, *, staff=None, limit=4):
    """What to offer when a time was just taken: closest first, from that day or the next."""
    day = local_day(branch, start_at)
    for offset in (0, 1):
        slots = Calendar(branch, service, day + timedelta(days=offset), staff=staff).slots()
        if slots:
            return sorted(sorted(slots, key=lambda start: abs(start - start_at))[:limit])
    return []


def is_open_now(branch, schedules):
    now = timezone.now()
    day = local_day(branch, now)
    return any(shift.start <= now < shift.end for shift in _shifts(schedules, day, branch.zone))
