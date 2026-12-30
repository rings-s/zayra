import logging
from datetime import timedelta

from common.exceptions import DomainError
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import polar_api
from .keep import fit_to_plan
from .models import Subscription
from .notices import email_owners

logger = logging.getLogger(__name__)

TRIAL = timedelta(days=14)
TRIAL_PLAN = "pro"  # owners try money and stock before they pay
Status = Subscription.Status


def start_trial(business):
    return Subscription.objects.create(
        business=business, plan=TRIAL_PLAN, trial_ends_at=timezone.now() + TRIAL
    )


def _unavailable():
    return DomainError(
        "billing_unavailable", "We can't open billing right now. Try again soon.", status=503
    )


def start_checkout(*, business, user, plan, interval, ip_address=None):
    if plan not in settings.SELLABLE_PLANS:
        raise DomainError("plan_not_sold", "This plan is not available yet.", status=400)
    product_id = polar_api.product_for(plan, interval)
    if product_id is None:
        logger.error("No Polar product is set for %s per %s", plan, interval)
        raise _unavailable()
    try:
        # Ask Polar first: a payment made a minute ago may not have reached us yet.
        subscription = sync_subscription(business.pk)
        if subscription.status in (Status.ACTIVE, Status.PAST_DUE):
            raise DomainError("already_subscribed", "Change your plan from the billing page.")
        customer_id = polar_api.ensure_customer(business=business, user=user)
        # Saved now, so the nightly job finds this shop even if every webhook is lost.
        Subscription.objects.filter(pk=subscription.pk).update(polar_customer_id=customer_id)
        return polar_api.create_checkout(
            business=business, product_id=product_id, ip_address=ip_address
        )
    except polar_api.EmailRefused as error:
        raise DomainError(
            "email_not_accepted",
            "Our payment partner can't use your email address. Contact us to change it.",
            status=400,
        ) from error
    except polar_api.PolarError as error:
        logger.exception("Polar checkout failed")
        raise _unavailable() from error


def open_portal(business):
    if not business.subscription.polar_subscription_id:
        raise DomainError("not_subscribed", "Choose a plan first.")
    try:
        return polar_api.create_portal(business)
    except polar_api.PolarError as error:
        logger.exception("Polar portal failed")
        raise _unavailable() from error


def sync_subscription(business_id):
    """Copy the current state from Polar. Events can arrive late, so we never replay them."""
    with transaction.atomic():
        # Held while we ask Polar, so an older answer can never overwrite a newer one.
        subscription = (
            Subscription.objects.select_for_update(of=("self",))
            .select_related("business")
            .filter(business=business_id)
            .first()
        )
        if subscription is None:
            logger.warning("Polar knows a business we do not have")
            return None
        known_id = subscription.polar_subscription_id
        customer_id, found = polar_api.current_subscription(business_id, known_id)
        before, plan_before = subscription.status, subscription.plan
        subscription.synced_at = timezone.now()
        subscription.polar_customer_id = customer_id or subscription.polar_customer_id
        if found is not None:
            _copy(subscription, found)
        elif known_id:
            # Most likely the token of another organization. Closing shops would be worse.
            logger.error("Polar no longer has subscription %s", known_id)
        # With no subscription in Polar, our own trial keeps running.
        subscription.save()
        if fit_to_plan(subscription, plan_changed=subscription.plan != plan_before):
            subscription.keep_chosen_at = None
            subscription.save(update_fields=["keep_chosen_at"])
            _email_later(subscription, "paused")
        if before != subscription.status:
            if subscription.status == Status.PAST_DUE:
                _email_later(subscription, "past_due")
            elif subscription.status == Status.CANCELED and not subscription.has_access:
                _email_later(subscription, "ended")
    return subscription


def _email_later(subscription, kind):
    # `robust`: a broken mail server must not fail a checkout or a webhook job.
    transaction.on_commit(lambda: email_owners(subscription, kind), robust=True)


def _copy(subscription, found):
    sold = settings.POLAR_PRODUCTS.get(found.product_id)
    if sold:
        subscription.plan, subscription.interval = sold
    else:
        logger.error("Polar product %s is not in our settings", found.product_id)
    subscription.polar_subscription_id = found.id
    subscription.cancel_at_period_end = found.cancel_at_period_end
    subscription.current_period_end = polar_api.moment(found.current_period_end)
    late_since = None
    match found.status:
        case "active" | "trialing":
            subscription.status = Status.ACTIVE
        case "past_due":
            subscription.status = Status.PAST_DUE
            late_since = (
                polar_api.moment(found.past_due_at) or subscription.past_due_since or timezone.now()
            )
        case "canceled":
            subscription.status = Status.CANCELED
            subscription.current_period_end = (
                polar_api.moment(found.ended_at) or subscription.current_period_end
            )
        case _:  # unpaid, paused, trial_ended: access ends now, whatever the period says
            subscription.status = Status.CANCELED
            subscription.current_period_end = polar_api.moment(found.ended_at) or timezone.now()
    subscription.past_due_since = late_since
