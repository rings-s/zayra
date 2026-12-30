from common.models import BusinessModel
from common.uploads import RandomName, validate_image
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q


class StaffQuerySet(models.QuerySet):
    def bookable(self):
        """Who can take new visits. Everyone in a paused branch is paused too."""
        return self.filter(is_active=True, is_paused=False)


class Staff(BusinessModel):
    branch = models.ForeignKey("businesses.Branch", on_delete=models.PROTECT, related_name="staff")
    user = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=16, blank=True)
    photo = models.ImageField(
        upload_to=RandomName("staff"), blank=True, validators=[validate_image]
    )
    bio = models.CharField(max_length=300, blank=True)
    commission_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="Percent of the price after discount.",
    )
    avg_rating = models.DecimalField(max_digits=3, decimal_places=2, default=0, editable=False)
    total_reviews = models.PositiveIntegerField(default=0, editable=False)
    is_active = models.BooleanField(default=True)
    # Set by billing/keep.py when the plan has fewer places. Never set it by hand.
    is_paused = models.BooleanField(default=False, editable=False)

    objects = StaffQuerySet.as_manager()

    class Meta:
        verbose_name_plural = "staff"

    def __str__(self):
        return self.name


class StaffSchedule(BusinessModel):
    """One shift on one weekday. Two rows on a day make a split shift.

    An end time at or before the start means the shift ends the next day, such as 16:00 to 01:00.
    """

    staff = models.ForeignKey(Staff, on_delete=models.CASCADE, related_name="schedule")
    day_of_week = models.PositiveSmallIntegerField(help_text="0 is Monday, 6 is Sunday.")
    start_time = models.TimeField()
    end_time = models.TimeField()
    buffer_minutes = models.PositiveSmallIntegerField(
        default=0, validators=[MaxValueValidator(120)]
    )

    class Meta:
        ordering = ["day_of_week", "start_time"]
        constraints = [
            models.CheckConstraint(condition=Q(day_of_week__lte=6), name="schedule_day_0_to_6"),
            models.CheckConstraint(
                condition=~Q(start_time=F("end_time")), name="schedule_has_length"
            ),
        ]

    def __str__(self):
        return f"{self.day_of_week} {self.start_time}-{self.end_time}"


class TimeOff(BusinessModel):
    staff = models.ForeignKey(Staff, on_delete=models.CASCADE, related_name="time_off")
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    reason = models.CharField(max_length=200, blank=True)

    class Meta:
        verbose_name_plural = "time off"
        constraints = [
            models.CheckConstraint(
                condition=Q(end_at__gt=F("start_at")), name="time_off_ends_after_start"
            )
        ]

    def __str__(self):
        return f"{self.start_at} to {self.end_at}"
