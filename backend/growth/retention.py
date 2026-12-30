"""Who comes back, and who stopped (GROW-6). "Come back" means a new visit within 60 days."""

from datetime import timedelta

from bookings.models import Appointment
from businesses.models import BusinessClient
from django.db.models import Count, Exists, Max, Min, OuterRef, Q, Subquery
from django.utils import timezone
from notifications.models import MessagePreference

COME_BACK = timedelta(days=60)
NEW = timedelta(days=30)
QUIET_DAYS = 45
SCORE_AFTER = 3

COMPLETED = Appointment.Status.COMPLETED
HERE = [Appointment.Status.CHECKED_IN, Appointment.Status.IN_PROGRESS]
REGULAR_VISITS = 5


def _visits(**where):
    return Appointment.objects.filter(
        business=OuterRef("business"), client=OuterRef("client"), **where
    )


def percent(part, whole):
    return round(100 * part / whole) if whole else None


def come_back(visits, start, end, by=None):
    """Share of clients who came again within 60 days, to anyone in the shop.

    A visit from yesterday cannot count yet, so this looks at visits made 60 days before the
    period: each had its full 60 days. Returns {group: (clients, came back)}.
    """
    again = Appointment.objects.filter(
        business=OuterRef("business"),
        client=OuterRef("client"),
        status=COMPLETED,
        completed_at__gt=OuterRef("completed_at"),
        completed_at__lte=OuterRef("completed_at") + COME_BACK,
    )
    cohort = visits.filter(
        status=COMPLETED,
        completed_at__gte=start - COME_BACK,
        completed_at__lt=min(end, timezone.now()) - COME_BACK,
    ).annotate(returned=Exists(again))
    counts = {
        "clients": Count("client", distinct=True),
        "came_back": Count("client", distinct=True, filter=Q(returned=True)),
    }
    rows = cohort.order_by().values(by).annotate(**counts) if by else [cohort.aggregate(**counts)]
    return {row[by] if by else None: (row["clients"], row["came_back"]) for row in rows}


def clients(business):
    """Clients of one shop, with what the list shows about each."""
    usual = (
        _visits(status=COMPLETED)
        .order_by()
        .values("staff", "staff__name")
        .annotate(n=Count("pk"), first=Min("completed_at"))
        .order_by("-n", "first")
    )
    now = timezone.now()
    return (
        BusinessClient.objects.filter(business=business, client__deleted_at=None)
        .select_related("client", "noted_by")
        .annotate(
            usual_staff=Subquery(usual.values("staff")[:1]),
            usual_staff_name=Subquery(usual.values("staff__name")[:1]),
            is_here=Exists(_visits(status__in=HERE, start_at__gt=now - timedelta(days=1))),
            next_visit_at=Subquery(
                _visits(status="confirmed", start_at__gt=now - timedelta(hours=3))
                .order_by("start_at")
                .values("start_at")[:1]
            ),
            agreed=Exists(
                MessagePreference.objects.filter(
                    business=OuterRef("business"),
                    client=OuterRef("client"),
                    marketing_allowed=True,
                )
            ),
        )
    )


def quiet(queryset, days):
    """They came before, not lately, and have nothing booked."""
    return queryset.filter(
        visits__gt=0,
        last_visit_at__lt=timezone.now() - timedelta(days=days),
        next_visit_at=None,
        is_here=False,
    )


def attendance(known):
    """Percent of visits they came to. Internal, shown after three, never blocks a booking."""
    total = known.visits + known.no_shows
    return percent(known.visits, total) if total >= SCORE_AFTER else None


def weeks_apart(business, client):
    span = Appointment.objects.filter(business=business, client=client, status=COMPLETED).aggregate(
        first=Min("completed_at"), last=Max("completed_at"), number=Count("pk")
    )
    if span["number"] < 2:
        return None
    return round((span["last"] - span["first"]).days / 7 / (span["number"] - 1), 1)
