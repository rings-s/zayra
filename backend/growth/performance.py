"""How each person's month went (STAFF-3, STAFF-4). No ranking: rows are in name order."""

from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from bookings.models import Appointment
from django.db.models import Avg, Count, F, Q, Sum
from django.db.models.functions import Greatest
from django.utils import timezone
from finance.models import LedgerEntry
from inventory.models import ProductSale
from reviews.models import Review

from . import retention
from .offers import working_blocks

LATE_AFTER = timedelta(minutes=10)
HELD = ["confirmed", "checked_in", "in_progress", "completed"]


def _by_staff(queryset, field="staff", **values):
    rows = queryset.order_by().values(field).annotate(**values)
    return {row[field]: row for row in rows}


def _minutes(delta):
    return int(delta.total_seconds() // 60) if delta else 0


def performance(business, people, start, end, zone, *, with_money):
    """`people` is a Staff queryset the reader may see. `start` and `end` are days, included."""
    today = timezone.now().astimezone(zone).date()
    first = datetime.combine(start, datetime.min.time(), tzinfo=zone)
    after = first + timedelta(days=(end - start).days + 1)
    visits = Appointment.objects.filter(business=business, staff__in=people)
    in_period = visits.filter(start_at__gte=first, start_at__lt=after)
    done = Q(status="completed")
    # A visit finished without pressing Start has no real start time, so it is never "late".
    # Waiting for a client who came late is not the staff member's delay either.
    timed = done & Q(started_at__lt=F("completed_at"))
    late = timed & Q(started_at__gt=Greatest("start_at", "checked_in_at") + LATE_AFTER)
    counts = _by_staff(
        in_period,
        visits=Count("pk", filter=done),
        sales=Sum("price", filter=done, default=Decimal(0)),
        no_shows=Count("pk", filter=Q(status="no_show")),
        timed_visits=Count("pk", filter=timed),
        late_starts=Count("pk", filter=late),
        booked=Sum(
            F("end_at") - F("start_at"), filter=Q(status__in=HELD, start_at__lt=timezone.now())
        ),
    )
    earned = _by_staff(
        LedgerEntry.objects.filter(
            business=business, staff__in=people, type="commission", date__range=(start, end)
        ),
        n=Sum("amount"),
    )
    sold = _by_staff(
        ProductSale.objects.filter(
            business=business,
            appointment__staff__in=people,
            reversed_at=None,
            created_at__gte=first,
            created_at__lt=after,
        ),
        "appointment__staff",
        n=Sum("total"),
    )
    ratings = _by_staff(
        Review.objects.filter(
            business=business, staff__in=people, created_at__gte=first, created_at__lt=after
        ),
        average=Avg("staff_rating"),
        number=Count("pk"),
    )
    returned = retention.come_back(visits, first, after, by="staff")
    working = defaultdict(int)
    now = timezone.now()
    for member, begins, ends in working_blocks(people, start, min(end, today)):
        if begins < now:
            working[member.pk] += _minutes(min(ends, now) - begins)

    rows = []
    for member in people.order_by("name", "pk"):
        found = counts.get(member.pk, {})
        if not member.is_active and not found.get("visits"):
            continue
        rating = ratings.get(member.pk)
        booked = _minutes(found.get("booked"))
        rows.append(
            {
                "staff": member.pk,
                "name": member.name,
                "visits": found.get("visits", 0),
                "sales": found.get("sales", Decimal(0)) if with_money else None,
                "commission": earned.get(member.pk, {}).get("n") or Decimal(0),
                "product_sales": sold.get(member.pk, {}).get("n") or Decimal(0),
                "rating": round(rating["average"], 1) if rating else None,
                "reviews": rating["number"] if rating else 0,
                "come_back_percent": retention.percent(*returned.get(member.pk, (0, 0))[::-1]),
                "timed_visits": found.get("timed_visits", 0),
                "late_starts": found.get("late_starts", 0),
                "no_shows": found.get("no_shows", 0),
                "working_minutes": working[member.pk],
                "booked_minutes": booked,
                "booked_percent": retention.percent(booked, working[member.pk]),
            }
        )
    return rows


def team(rows, returned):
    """The whole team in one line, with the gap between the busiest and the quietest."""
    shares = [row["booked_percent"] for row in rows if row["booked_percent"] is not None]
    reviews = sum(row["reviews"] for row in rows)
    stars = sum(row["rating"] * row["reviews"] for row in rows if row["reviews"])
    names = ("visits", "timed_visits", "late_starts", "no_shows")
    clients, came_back = returned
    return {
        **{name: sum(row[name] for row in rows) for name in names},
        "reviews": reviews,
        "rating": round(stars / reviews, 1) if reviews else None,
        "come_back_percent": retention.percent(came_back, clients),
        "booked_percent": retention.percent(
            sum(row["booked_minutes"] for row in rows), sum(row["working_minutes"] for row in rows)
        ),
        "workload_gap": max(shares) - min(shares) if len(shares) > 1 else None,
    }
