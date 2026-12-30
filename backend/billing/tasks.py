from celery import shared_task
from celery.utils.time import get_exponential_backoff_interval
from django.utils import timezone

from . import notices, services
from .models import PolarEvent, Subscription
from .polar_api import TEMPORARY_ERRORS

MAX_WAIT = 30 * 60


def _sync(task, business_id):
    """Sync, and try again later when Polar is busy or unreachable."""
    try:
        services.sync_subscription(business_id)
    except TEMPORARY_ERRORS as error:
        backoff = get_exponential_backoff_interval(
            30, task.request.retries, MAX_WAIT, full_jitter=True
        )
        wait = max(backoff, getattr(error, "retry_after", None) or 0)
        raise task.retry(exc=error, countdown=wait) from error


@shared_task(bind=True, max_retries=8)
def process_polar_event(self, webhook_id):
    event = PolarEvent.objects.filter(webhook_id=webhook_id, processed_at=None).first()
    if event is None:
        return
    if event.business_id:
        _sync(self, event.business_id)
    event.processed_at = timezone.now()
    event.save(update_fields=["processed_at"])


# Polar allows 100 requests a minute in the sandbox, and one sync can use three.
@shared_task(bind=True, max_retries=5, rate_limit="30/m")
def sync_business(self, business_id):
    _sync(self, business_id)


@shared_task
def send_billing_notices():
    notices.send_trial_notices()
    notices.warn_about_messages()


@shared_task
def sync_all_subscriptions():
    """Every night, repair anything a lost webhook left behind.

    Ended shops are included, because they can come back.
    """
    known = Subscription.objects.exclude(polar_customer_id="", polar_subscription_id="")
    for business_id in known.values_list("business_id", flat=True).iterator():
        sync_business.delay(str(business_id))
