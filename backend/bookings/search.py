"""Find a salon (docs/development/client-app.md). Nobody can pay for a higher place."""

from datetime import timedelta

from billing.models import access_rule
from businesses.models import Branch
from django.db.models import (
    Exists,
    F,
    FloatField,
    Min,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
)
from django.db.models.functions import ACos, Cast, Cos, Greatest, Least, Radians, Sin
from django.utils import timezone
from staff.models import StaffSchedule

from .availability import Calendar, is_open_now, local_day
from .models import Service

MAX_RESULTS = 50
# Working out free times is the slow part, so only this many shops are checked.
MAX_CHECKED = 30
FAIR_REVIEWS = 10
PARTS = {"morning": (0, 12), "afternoon": (12, 17), "evening": (17, 24)}


def _distance(lat, lng):
    latitude = Radians(Cast("latitude", FloatField()))
    longitude = Radians(Cast("longitude", FloatField()))
    here_lat, here_lng = Radians(Value(lat)), Radians(Value(lng))
    cosine = Sin(here_lat) * Sin(latitude) + Cos(here_lat) * Cos(latitude) * Cos(
        longitude - here_lng
    )
    # Rounding can push the value just past 1, which ACos refuses.
    return Value(6371.0) * ACos(Least(Greatest(cosine, Value(-1.0)), Value(1.0)))


def search(filters):
    services = Service.objects.filter(is_active=True)
    text = filters.get("q")
    offered = services.filter(business=OuterRef("business"))
    if text:
        offered = offered.filter(Q(name__icontains=text) | Q(business__name__icontains=text))
    if "max_price" in filters:
        offered = offered.filter(price__lte=filters["max_price"])

    branches = (
        Branch.objects.filter(
            access_rule("business__subscription__"), business__is_listed=True, is_paused=False
        )
        .filter(Exists(offered))
        .select_related("business")
        .annotate(
            price_from=Subquery(offered.values("business").annotate(low=Min("price")).values("low"))
        )
    )
    if "type" in filters:
        branches = branches.filter(business__category__contains=[filters["type"]])
    if "for" in filters:
        branches = branches.filter(business__serves__contains=[filters["for"]])
    if "min_rating" in filters:
        branches = branches.filter(
            business__avg_rating__gte=filters["min_rating"],
            business__total_reviews__gte=max(filters.get("min_reviews", 0), FAIR_REVIEWS),
        )
    elif "min_reviews" in filters:
        branches = branches.filter(business__total_reviews__gte=filters["min_reviews"])
    if "lat" in filters:
        branches = branches.annotate(distance_km=_distance(filters["lat"], filters["lng"]))
        if "radius" in filters:
            branches = branches.filter(distance_km__lte=filters["radius"])
    else:
        branches = branches.annotate(distance_km=Value(None, output_field=FloatField()))

    sort = filters.get("sort") or ("nearest" if "lat" in filters else "soonest")
    by_rating = (F("business__avg_rating").desc(), F("business__total_reviews").desc(), "pk")
    if sort == "best_rated" or "lat" not in filters:
        branches = branches.order_by(*by_rating)
    else:
        branches = branches.order_by(F("distance_km").asc(nulls_last=True), "pk")

    if filters.get("open_now"):
        branches = branches.prefetch_related(
            Prefetch(
                "staff__schedule",
                queryset=StaffSchedule.objects.filter(
                    staff__is_active=True, staff__is_paused=False
                ),
            )
        )
        branches = [
            branch
            for branch in branches[:200]
            if is_open_now(branch, [row for s in branch.staff.all() for row in s.schedule.all()])
        ]

    needs_times = sort == "soonest" or "date" in filters or "part" in filters
    if not needs_times:
        found = list(branches[:MAX_RESULTS])
        for branch in found:
            branch.next_free_at = None
        return found
    found = list(branches[:MAX_CHECKED])
    for branch in found:
        branch.next_free_at = _next_free(branch, services, filters)
    if "date" in filters or "part" in filters:
        found = [branch for branch in found if branch.next_free_at]
    if sort == "soonest":
        found.sort(key=lambda branch: (branch.next_free_at is None, branch.next_free_at or 0))
    return found


def _next_free(branch, services, filters):
    """The first free time for the cheapest matching service, on the chosen day or this week."""
    matching = services.filter(business=branch.business_id, staff__branch=branch)
    if text := filters.get("q"):
        matching = matching.filter(name__icontains=text) or matching
    if "max_price" in filters:
        matching = matching.filter(price__lte=filters["max_price"])
    service = matching.order_by("price", "duration_minutes", "pk").first()
    if service is None:
        return None
    today = local_day(branch, timezone.now())
    days = [filters["date"]] if "date" in filters else [today + timedelta(n) for n in range(3)]
    first, last = PARTS.get(filters.get("part"), (0, 24))
    for day in days:
        for start in Calendar(branch, service, day).slots():
            if first <= start.astimezone(branch.zone).hour < last:
                return start
    return None
