from datetime import timedelta

from common.models import BusinessModel
from common.uploads import RandomName, validate_image
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateTimeRangeField, RangeBoundary, RangeOperators
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Func, Q
from django.utils import timezone


class TsTzRange(Func):
    function = "TSTZRANGE"
    output_field = DateTimeRangeField()


class Service(BusinessModel):
    name = models.CharField(max_length=120)
    description = models.TextField(max_length=1000, blank=True)
    photo = models.ImageField(
        upload_to=RandomName("services"), blank=True, validators=[validate_image]
    )
    duration_minutes = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(5), MaxValueValidator(720)]
    )
    price = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    needs_room = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    staff = models.ManyToManyField("staff.Staff", through="StaffService", related_name="services")
    rooms = models.ManyToManyField(
        "businesses.Room", through="RoomService", related_name="services"
    )

    def __str__(self):
        return self.name


class StaffService(BusinessModel):
    staff = models.ForeignKey("staff.Staff", on_delete=models.CASCADE, related_name="+")
    service = models.ForeignKey(Service, on_delete=models.CASCADE, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["staff", "service"], name="unique_staff_service")
        ]

    def __str__(self):
        return f"{self.staff_id} {self.service_id}"


class RoomService(BusinessModel):
    room = models.ForeignKey("businesses.Room", on_delete=models.CASCADE, related_name="+")
    service = models.ForeignKey(Service, on_delete=models.CASCADE, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["room", "service"], name="unique_room_service")
        ]

    def __str__(self):
        return f"{self.room_id} {self.service_id}"


class Appointment(BusinessModel):
    """One visit. Change it only through `bookings.services`, never by writing `status`."""

    class Status(models.TextChoices):
        PENDING = "pending"
        CONFIRMED = "confirmed"
        CHECKED_IN = "checked_in"
        IN_PROGRESS = "in_progress"
        COMPLETED = "completed"
        CANCELLED = "cancelled"
        NO_SHOW = "no_show"

    class PaymentStatus(models.TextChoices):
        UNPAID = "unpaid"
        PARTIALLY_PAID = "partially_paid"
        PAID = "paid"
        REFUNDED = "refunded"

    class Source(models.TextChoices):
        APP = "app"
        RECEPTION = "reception"

    # These hold their time in the calendar.
    BUSY = [
        Status.PENDING,
        Status.CONFIRMED,
        Status.CHECKED_IN,
        Status.IN_PROGRESS,
        Status.COMPLETED,
    ]

    branch = models.ForeignKey(
        "businesses.Branch", on_delete=models.PROTECT, related_name="appointments"
    )
    client = models.ForeignKey(
        "accounts.Client", on_delete=models.PROTECT, related_name="appointments"
    )
    staff = models.ForeignKey("staff.Staff", on_delete=models.PROTECT, related_name="appointments")
    service = models.ForeignKey(Service, on_delete=models.PROTECT, related_name="+")
    room = models.ForeignKey(
        "businesses.Room", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    blocked_until = models.DateTimeField(help_text="End plus buffer.")
    status = models.CharField(max_length=12, choices=Status)
    source = models.CharField(max_length=10, choices=Source)
    hold_expires_at = models.DateTimeField(null=True, blank=True)
    ticket_version = models.PositiveIntegerField(default=1)
    cancel_reason = models.CharField(max_length=200, blank=True)

    # Copied at booking, so a later change never rewrites history (MONEY-5).
    price = models.DecimalField(max_digits=10, decimal_places=2)
    full_price = models.DecimalField(
        max_digits=10, decimal_places=2, help_text="Before an offer or a reward."
    )
    offer = models.ForeignKey(
        "growth.Offer", on_delete=models.SET_NULL, null=True, blank=True, related_name="visits"
    )
    # Paid with stamps (CLIENT-10). Written only by growth/loyalty.py.
    is_reward = models.BooleanField(default=False, editable=False)
    currency = models.CharField(max_length=3)
    commission_rate = models.DecimalField(max_digits=5, decimal_places=2)
    # Written by recorded payments in phase 2 (MONEY-2).
    payment_status = models.CharField(
        max_length=15, choices=PaymentStatus, default=PaymentStatus.UNPAID
    )

    client_confirmed_at = models.DateTimeField(null=True, blank=True)
    checked_in_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # "who:key" from the Idempotency-Key header, so a retry never books twice.
    idempotency_key = models.CharField(
        max_length=200, unique=True, null=True, blank=True, editable=False
    )

    class Meta:
        indexes = [
            models.Index(fields=["business", "start_at"]),
            models.Index(fields=["branch", "start_at"]),
            models.Index(fields=["client", "-start_at"]),
            models.Index(
                fields=["hold_expires_at"], condition=Q(status="pending"), name="live_holds"
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(end_at__gt=F("start_at")) & Q(blocked_until__gte=F("end_at")),
                name="appointment_times_in_order",
            ),
            models.CheckConstraint(
                condition=~Q(status="pending") | Q(hold_expires_at__isnull=False),
                name="pending_needs_expiry",
            ),
            *(
                ExclusionConstraint(
                    name=f"no_{resource}_overlap",
                    expressions=[
                        (
                            TsTzRange("start_at", "blocked_until", RangeBoundary()),
                            RangeOperators.OVERLAPS,
                        ),
                        (resource, RangeOperators.EQUAL),
                    ],
                    condition=Q(
                        status__in=[
                            "pending",
                            "confirmed",
                            "checked_in",
                            "in_progress",
                            "completed",
                        ]
                    ),
                )
                for resource in ("staff", "room")
            ),
        ]

    def __str__(self):
        return f"{self.start_at:%Y-%m-%d %H:%M} {self.status}"

    @property
    def commission_base(self):
        """The price after an offer. Staff are still paid for a visit the shop gives for free."""
        return self.full_price if self.is_reward else self.price

    @property
    def is_held(self):
        return self.status == self.Status.PENDING and self.hold_expires_at > timezone.now()

    @property
    def suggest_no_show(self):
        """We only suggest it. A person confirms, because late is not absent."""
        late = timezone.now() - timedelta(minutes=15)
        return self.status == self.Status.CONFIRMED and self.start_at < late


class QrTicket(BusinessModel):
    """When a visit was checked in, and by whom. The QR value itself is signed, never stored."""

    appointment = models.OneToOneField(Appointment, on_delete=models.CASCADE, related_name="ticket")
    scanned_at = models.DateTimeField(null=True, blank=True)
    scanned_by = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    is_manual = models.BooleanField(default=False)

    def __str__(self):
        return f"Ticket {self.appointment_id}"


class BookingRequest(BusinessModel):
    """Work that needs a person (DESK-6). Sending one never frees or takes a slot."""

    class Kind(models.TextChoices):
        MOVE = "move"
        CANCEL = "cancel"
        GROUP = "group"
        OUTSIDE_HOURS = "outside_hours"

    class Status(models.TextChoices):
        OPEN = "open"
        ACCEPTED = "accepted"
        DECLINED = "declined"
        EXPIRED = "expired"

    branch = models.ForeignKey("businesses.Branch", on_delete=models.CASCADE, related_name="+")
    client = models.ForeignKey("accounts.Client", on_delete=models.CASCADE, related_name="requests")
    appointment = models.ForeignKey(
        Appointment, on_delete=models.CASCADE, null=True, blank=True, related_name="requests"
    )
    service = models.ForeignKey(Service, on_delete=models.CASCADE, related_name="+")
    staff = models.ForeignKey(
        "staff.Staff", on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    kind = models.CharField(max_length=15, choices=Kind)
    people = models.PositiveSmallIntegerField(default=1, validators=[MaxValueValidator(10)])
    wanted_from = models.DateTimeField(null=True, blank=True)
    wanted_to = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=300, blank=True)
    status = models.CharField(max_length=10, choices=Status, default=Status.OPEN)
    # Another time the shop offered, held for a few minutes.
    offered_appointment = models.ForeignKey(
        Appointment, on_delete=models.SET_NULL, null=True, blank=True, related_name="request_offers"
    )
    answer = models.CharField(max_length=300, blank=True)
    answered_by = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    answered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["business", "status", "created_at"])]
        constraints = [
            models.UniqueConstraint(
                fields=["appointment", "kind"],
                condition=Q(status="open"),
                name="one_open_request_per_visit",
            )
        ]

    def __str__(self):
        return f"{self.kind} {self.status}"


class WaitlistEntry(BusinessModel):
    """Tell me if a time opens (DESK-7)."""

    class Status(models.TextChoices):
        WAITING = "waiting"
        OFFERED = "offered"
        BOOKED = "booked"
        REMOVED = "removed"

    branch = models.ForeignKey("businesses.Branch", on_delete=models.CASCADE, related_name="+")
    client = models.ForeignKey("accounts.Client", on_delete=models.CASCADE, related_name="waitlist")
    service = models.ForeignKey(Service, on_delete=models.CASCADE, related_name="+")
    staff = models.ForeignKey(
        "staff.Staff", on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    wanted_from = models.DateTimeField()
    wanted_to = models.DateTimeField()
    status = models.CharField(max_length=10, choices=Status, default=Status.WAITING)
    offered_appointment = models.ForeignKey(
        Appointment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="waitlist_offers",
    )

    class Meta:
        verbose_name_plural = "waitlist entries"
        indexes = [models.Index(fields=["branch", "status", "created_at"])]
        constraints = [
            models.CheckConstraint(
                condition=Q(wanted_to__gt=F("wanted_from")), name="waitlist_window_in_order"
            )
        ]

    def __str__(self):
        return f"{self.client_id} {self.status}"
