"""Keeping chairs full (GROW-2, GROW-3, CLIENT-10). `growth.loyalty` is the only code that writes
stamps and rewards; `growth.campaigns` the only code that starts a message to many clients."""

from bookings.models import Service
from businesses.models import new_code
from common.models import BusinessModel
from django.contrib.postgres.fields import ArrayField
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q


def one_per_business(name):
    return models.UniqueConstraint(fields=["business"], name=name)


class LoyaltyProgram(BusinessModel):
    """One stamp card per shop: so many visits, then one free service."""

    is_active = models.BooleanField(default=True)
    visits_needed = models.PositiveSmallIntegerField(
        default=10, validators=[MinValueValidator(2), MaxValueValidator(50)]
    )
    reward_service = models.ForeignKey(Service, on_delete=models.PROTECT, related_name="+")
    ends_after_months = models.PositiveSmallIntegerField(
        default=12,
        validators=[MinValueValidator(1), MaxValueValidator(36)],
        help_text="Stamps end after this many months without a visit.",
    )
    friend_stamp = models.BooleanField(
        default=False, help_text="A client gets one more stamp when a friend they sent has visited."
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [one_per_business("one_loyalty_program")]

    def __str__(self):
        return f"{self.visits_needed} visits"


class RewardRedemption(BusinessModel):
    """A free visit paid with stamps. Cancelling the visit deletes this and frees the stamps."""

    client = models.ForeignKey("accounts.Client", on_delete=models.CASCADE, related_name="+")
    appointment = models.OneToOneField(
        "bookings.Appointment", on_delete=models.CASCADE, related_name="redemption"
    )

    def __str__(self):
        return f"Reward {self.appointment_id}"


class LoyaltyStamp(BusinessModel):
    class Reason(models.TextChoices):
        VISIT = "visit"
        FRIEND = "friend"

    client = models.ForeignKey("accounts.Client", on_delete=models.CASCADE, related_name="+")
    appointment = models.ForeignKey(
        "bookings.Appointment", on_delete=models.CASCADE, related_name="stamps"
    )
    reason = models.CharField(max_length=10, choices=Reason, default=Reason.VISIT)
    # The visit was reversed. Finishing it again brings the same stamp back, never a second one.
    is_void = models.BooleanField(default=False)
    ended_at = models.DateTimeField(null=True, blank=True)
    redemption = models.ForeignKey(
        RewardRedemption, on_delete=models.SET_NULL, null=True, blank=True, related_name="stamps"
    )

    class Meta:
        indexes = [models.Index(fields=["business", "client"])]
        constraints = [
            models.UniqueConstraint(fields=["appointment", "reason"], name="one_stamp_per_visit")
        ]

    def __str__(self):
        return f"Stamp {self.appointment_id}"


class Offer(BusinessModel):
    """A percent off for visits that start in chosen quiet hours (GROW-3).

    To change one, stop it and make another, so clients never see a price move under them.
    """

    name = models.CharField(max_length=80, help_text="Only the shop sees this.")
    percent = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(90)]
    )
    services = models.ManyToManyField(Service, related_name="+")
    branch = models.ForeignKey(
        "businesses.Branch", on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    days = ArrayField(models.PositiveSmallIntegerField(), help_text="0 is Monday, 6 is Sunday.")
    from_time = models.TimeField(null=True, blank=True)
    to_time = models.TimeField(null=True, blank=True)
    # The days of the visits, not of the booking. Both included.
    start_on = models.DateField()
    end_on = models.DateField()
    stopped_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["business", "end_on"])]
        constraints = [
            models.CheckConstraint(
                condition=Q(end_on__gte=F("start_on")), name="offer_dates_in_order"
            ),
            models.CheckConstraint(
                condition=Q(from_time=None, to_time=None)
                | Q(from_time__isnull=False, to_time__gt=F("from_time")),
                name="offer_hours_in_order",
            ),
        ]

    def __str__(self):
        return self.name


class WinBackSettings(BusinessModel):
    """Writes by itself to clients who stopped coming. Off until the owner turns it on."""

    is_on = models.BooleanField(default=False)
    inactive_days = models.PositiveSmallIntegerField(
        default=45, validators=[MinValueValidator(30), MaxValueValidator(60)]
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "win-back settings"
        constraints = [one_per_business("one_win_back_settings")]

    def __str__(self):
        return f"{self.inactive_days} days"


class Campaign(BusinessModel):
    """One message to many clients, so its bookings can be counted."""

    class Kind(models.TextChoices):
        WIN_BACK = "win_back"
        OFFER = "offer"

    kind = models.CharField(max_length=10, choices=Kind)
    offer = models.ForeignKey(
        Offer, on_delete=models.CASCADE, null=True, blank=True, related_name="campaigns"
    )
    inactive_days = models.PositiveSmallIntegerField(null=True, blank=True)
    # The automatic win-backs of one month share a campaign.
    automatic_month = models.DateField(null=True, blank=True)
    created_by = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["business", "automatic_month"], name="one_automatic_campaign_per_month"
            ),
            models.CheckConstraint(
                condition=Q(kind="offer", offer__isnull=False) | Q(kind="win_back", offer=None),
                name="campaign_offer_matches_kind",
            ),
        ]

    def __str__(self):
        return self.kind


def referral_code():
    return new_code() + new_code()[:2]


class ReferralCode(BusinessModel):
    """What a client shares: zayra.app/<shop>?from=<code>."""

    client = models.ForeignKey("accounts.Client", on_delete=models.CASCADE, related_name="+")
    code = models.CharField(max_length=8, unique=True, default=referral_code, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["business", "client"], name="one_code_per_client")
        ]

    def __str__(self):
        return self.code


class Referral(BusinessModel):
    """A new client who came through a friend. It counts once their first visit is finished."""

    referrer = models.ForeignKey("accounts.Client", on_delete=models.CASCADE, related_name="+")
    referred = models.ForeignKey("accounts.Client", on_delete=models.CASCADE, related_name="+")
    appointment = models.OneToOneField(
        "bookings.Appointment", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["business", "referred"], name="referred_once"),
            models.CheckConstraint(
                condition=~Q(referrer=F("referred")), name="cannot_refer_yourself"
            ),
        ]

    def __str__(self):
        return f"{self.referrer_id} {self.referred_id}"
