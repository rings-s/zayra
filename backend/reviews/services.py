from businesses.models import Business
from common.exceptions import DomainError
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count
from staff.models import Staff

from .models import Review


@transaction.atomic
def add_review(appointment, **ratings):
    if appointment.status != "completed" or appointment.checked_in_at is None:
        raise DomainError("visit_not_completed", "You can review a visit after it is finished.")
    # Lock the business so two reviews at once cannot save an old average.
    business = Business.objects.select_for_update(no_key=True).get(pk=appointment.business_id)
    try:
        with transaction.atomic():
            review = Review.objects.create(
                business=business,
                appointment=appointment,
                client=appointment.client,
                staff=appointment.staff,
                **ratings,
            )
    except IntegrityError:
        raise DomainError("already_reviewed", "You already reviewed this visit.") from None
    for model, pk, field, where in (
        (Business, business.pk, "business_rating", {"business": business}),
        (Staff, appointment.staff_id, "staff_rating", {"staff": appointment.staff_id}),
    ):
        totals = Review.objects.filter(**where).aggregate(average=Avg(field), number=Count("pk"))
        model.objects.filter(pk=pk).update(
            avg_rating=round(totals["average"], 2), total_reviews=totals["number"]
        )
    return review
