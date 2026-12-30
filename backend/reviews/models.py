from common.models import BusinessModel
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

STARS = [MinValueValidator(1), MaxValueValidator(5)]


class Review(BusinessModel):
    """One per visit, and only for a visit that was checked in and completed (GROW-4)."""

    appointment = models.OneToOneField(
        "bookings.Appointment", on_delete=models.CASCADE, related_name="review"
    )
    client = models.ForeignKey("accounts.Client", on_delete=models.CASCADE, related_name="+")
    staff = models.ForeignKey("staff.Staff", on_delete=models.CASCADE, related_name="reviews")
    business_rating = models.PositiveSmallIntegerField(validators=STARS)
    staff_rating = models.PositiveSmallIntegerField(validators=STARS)
    comment = models.TextField(max_length=1000, blank=True)

    class Meta:
        indexes = [models.Index(fields=["business", "-created_at"])]

    def __str__(self):
        return f"{self.business_rating} stars"
