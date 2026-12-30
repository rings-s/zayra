from common.models import BaseModel
from django.db import models
from django.utils import timezone


class Notification(BaseModel):
    """One message on one channel. If a channel fails, the next one gets its own row."""

    class Kind(models.TextChoices):
        SIGN_IN_CODE = "sign_in_code"
        BOOKING_CONFIRMED = "booking_confirmed"
        VISIT_REMINDER = "visit_reminder"
        VISIT_TODAY = "visit_today"
        VISIT_CHANGED = "visit_changed"
        VISIT_CANCELLED = "visit_cancelled"
        TIME_OFFERED = "time_offered"
        REQUEST_DECLINED = "request_declined"
        REVIEW_REQUEST = "review_request"
        WIN_BACK = "win_back"
        OFFER = "offer"

    # Need the client's consent, polite hours and room in the plan (messaging.md).
    MARKETING = [Kind.WIN_BACK, Kind.OFFER]

    class Channel(models.TextChoices):
        PUSH = "push"
        WHATSAPP = "whatsapp"

    class Status(models.TextChoices):
        QUEUED = "queued"
        SENDING = "sending"
        SENT = "sent"
        DELIVERED = "delivered"
        FAILED = "failed"
        SKIPPED = "skipped"

    business = models.ForeignKey(
        "businesses.Business", on_delete=models.CASCADE, null=True, related_name="+"
    )
    client = models.ForeignKey(
        "accounts.Client", on_delete=models.CASCADE, null=True, related_name="+"
    )
    appointment = models.ForeignKey(
        "bookings.Appointment", on_delete=models.CASCADE, null=True, related_name="notifications"
    )
    campaign = models.ForeignKey(
        "growth.Campaign", on_delete=models.CASCADE, null=True, related_name="notifications"
    )
    kind = models.CharField(max_length=20, choices=Kind)
    channel = models.CharField(max_length=10, choices=Channel, default=Channel.PUSH)
    status = models.CharField(max_length=10, choices=Status, default=Status.QUEUED)
    # A moved visit has a new ticket version, so its messages are new too.
    version = models.PositiveIntegerField(default=1)
    send_after = models.DateTimeField(default=timezone.now)
    attempts = models.PositiveSmallIntegerField(default=0)
    # Counts people per day for Meta's limit, without storing the number.
    recipient_hash = models.CharField(max_length=64, blank=True)
    telnyx_message_id = models.CharField(max_length=64, blank=True, db_index=True)
    push_ticket_ids = models.JSONField(default=list, blank=True)
    error_code = models.CharField(max_length=60, blank=True)
    cost = models.DecimalField(max_digits=10, decimal_places=5, null=True, blank=True)
    cost_currency = models.CharField(max_length=3, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["appointment", "kind", "channel", "version"],
                name="one_message_per_channel",
            ),
            models.UniqueConstraint(
                fields=["campaign", "client", "channel"], name="one_campaign_message_per_channel"
            ),
        ]
        indexes = [
            models.Index(
                fields=["send_after"], condition=models.Q(status="queued"), name="queued_messages"
            ),
            models.Index(fields=["channel", "status", "sent_at"]),
        ]

    def __str__(self):
        return f"{self.kind} {self.channel} {self.status}"


class ClientDevice(BaseModel):
    class Platform(models.TextChoices):
        IOS = "ios"
        ANDROID = "android"

    client = models.ForeignKey("accounts.Client", on_delete=models.CASCADE, related_name="devices")
    push_token = models.CharField(max_length=200, unique=True)
    platform = models.CharField(max_length=10, choices=Platform)

    def __str__(self):
        return f"{self.platform} {self.pk}"


class MessagePreference(BaseModel):
    """Consent for win-back messages and offers. Booking messages do not need it."""

    client = models.ForeignKey("accounts.Client", on_delete=models.CASCADE, related_name="+")
    business = models.ForeignKey("businesses.Business", on_delete=models.CASCADE, related_name="+")
    marketing_allowed = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["client", "business"], name="one_preference_per_business"
            )
        ]

    def __str__(self):
        return f"{self.client_id} {self.marketing_allowed}"


class TelnyxEvent(BaseModel):
    """Each delivery update, handled once. We keep no phone numbers from it."""

    event_id = models.CharField(max_length=100, unique=True)
    type = models.CharField(max_length=60)
    data = models.JSONField(default=dict)
    processed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.type
