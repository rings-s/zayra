from datetime import timedelta

from common.models import BaseModel
from django.db import models
from django.db.models import Q
from django.utils import timezone

PAST_DUE_GRACE = timedelta(days=21)


class SubscriptionQuerySet(models.QuerySet):
    def with_access(self):
        return self.filter(access_rule())


def access_rule(prefix=""):
    """The access table in docs/development/billing.md, as one filter."""
    now = timezone.now()
    status = f"{prefix}status"
    return (
        Q(**{status: "trialing", f"{prefix}trial_ends_at__gt": now})
        | Q(**{status: "active"})
        | Q(**{status: "past_due", f"{prefix}past_due_since__gt": now - PAST_DUE_GRACE})
        | Q(**{status: "canceled", f"{prefix}current_period_end__gt": now})
    )


class Subscription(BaseModel):
    """Our own record decides access. It follows Polar webhooks, never the return page."""

    class Plan(models.TextChoices):
        STARTER = "starter"
        PRO = "pro"
        BUSINESS = "business"

    class Status(models.TextChoices):
        TRIALING = "trialing"
        ACTIVE = "active"
        PAST_DUE = "past_due"
        CANCELED = "canceled"

    business = models.OneToOneField(
        "businesses.Business", on_delete=models.CASCADE, related_name="subscription"
    )
    plan = models.CharField(max_length=10, choices=Plan, default=Plan.STARTER)
    interval = models.CharField(max_length=5, blank=True)
    status = models.CharField(max_length=10, choices=Status, default=Status.TRIALING)
    trial_ends_at = models.DateTimeField(null=True, blank=True)
    current_period_end = models.DateTimeField(null=True, blank=True)
    cancel_at_period_end = models.BooleanField(default=False)
    past_due_since = models.DateTimeField(null=True, blank=True)
    polar_customer_id = models.CharField(max_length=64, blank=True)
    polar_subscription_id = models.CharField(max_length=64, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)
    # When we last emailed the owners, so each notice is sent once.
    trial_ending_sent_at = models.DateTimeField(null=True, blank=True)
    trial_ended_sent_at = models.DateTimeField(null=True, blank=True)
    messages_warned_at = models.DateTimeField(null=True, blank=True)
    # When the owner last chose who keeps working on a smaller plan (billing/keep.py).
    keep_chosen_at = models.DateTimeField(null=True, blank=True)

    objects = SubscriptionQuerySet.as_manager()

    def __str__(self):
        return f"{self.plan} {self.status}"

    @property
    def has_access(self):
        now = timezone.now()
        match self.status:
            case self.Status.TRIALING:
                return bool(self.trial_ends_at and self.trial_ends_at > now)
            case self.Status.ACTIVE:
                return True
            case self.Status.PAST_DUE:
                return bool(self.past_due_since and self.past_due_since > now - PAST_DUE_GRACE)
            case self.Status.CANCELED:
                return bool(self.current_period_end and self.current_period_end > now)
        return False


class PolarEvent(BaseModel):
    """Each webhook, handled once."""

    webhook_id = models.CharField(max_length=100, unique=True)
    type = models.CharField(max_length=60)
    business_id = models.UUIDField(null=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.type
