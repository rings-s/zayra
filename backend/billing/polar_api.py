"""The only code that talks to Polar."""

from datetime import datetime
from functools import lru_cache

from django.conf import settings
from polar import PolarError, PolarNetworkError, PolarRateLimitError, PolarServerError
from polar.v2026_10 import Polar
from polar.v2026_10.errors import HTTPValidationError, ResourceNotFound

__all__ = ["PolarError"]

# Worth trying again. A bad token or a refused request will not fix itself.
TEMPORARY_ERRORS = (PolarNetworkError, PolarRateLimitError, PolarServerError)


class EmailRefused(Exception):
    """Polar checks that the owner's address can receive email. Trying again will not help."""


NEVER_STARTED = ("incomplete", "incomplete_expired")


@lru_cache
def client():
    return Polar(settings.POLAR_ACCESS_TOKEN, environment=settings.POLAR_ENVIRONMENT, timeout=10)


def product_for(plan, interval):
    return next(
        (product for product, sold in settings.POLAR_PRODUCTS.items() if sold == (plan, interval)),
        None,
    )


def ensure_customer(*, business, user):
    """The shop's Polar customer ID, creating the customer the first time.

    Emails are unique in Polar, and a checkout with a known email is linked to that customer.
    So the shop is a "team" customer without an email, and the owner is its member. Otherwise
    an owner's second shop would pay for the first one.
    """
    external_id = str(business.pk)
    try:
        return client().customers.get_external(external_id).id
    except ResourceNotFound:
        pass
    try:
        customer = client().customers.create(
            type="team",
            external_id=external_id,
            name=business.name,
            owner={"email": user.email, "name": user.name, "external_id": str(user.pk)},
        )
    except HTTPValidationError as error:
        if any("email" in item.loc for item in error.error.detail or []):
            raise EmailRefused from error
        # Two clicks at once: the other request created it first.
        customer = client().customers.get_external(external_id)
    return customer.id


def create_checkout(*, business, product_id, ip_address=None):
    """Call `ensure_customer` first, so Polar links the payment to this shop."""
    return_to = f"{settings.DASHBOARD_URL}/settings/subscription"
    checkout = client().checkouts.create(
        products=[product_id],
        external_customer_id=str(business.pk),
        customer_ip_address=ip_address,  # picks the currency and the billing country
        allow_trial=False,  # the 14-day trial is ours, without a card
        success_url=f"{return_to}?checkout=done",
        return_url=return_to,
    )
    return checkout.url


def create_portal(business):
    session = client().customer_sessions.create(
        external_customer_id=str(business.pk),
        return_url=f"{settings.DASHBOARD_URL}/settings/subscription",
    )
    return session.customer_portal_url


def current_subscription(business_id, known_id=""):
    """The subscription that matters now, as (customer ID, subscription or None).

    Customer state lists only active subscriptions. A late payment is missing from it, so
    without an active one we look at the full list. A deleted customer keeps its subscriptions
    but loses our ID, so the last resort is the subscription we already know.
    """
    customer_id, found = "", None
    try:
        state = client().customers.get_state_external(str(business_id))
    except ResourceNotFound:
        pass
    else:
        customer_id = state.id
        if state.active_subscriptions:
            return customer_id, max(state.active_subscriptions, key=lambda item: item.created_at)
        items = client().subscriptions.list(external_customer_id=str(business_id), limit=100).items
        # A first payment that never went through is not a subscription yet.
        started = [item for item in items if item.status not in NEVER_STARTED]
        late = [item for item in started if item.status == "past_due"]
        found = max(late or started, key=lambda item: item.created_at, default=None)
    if found is None and known_id:
        try:
            found = client().subscriptions.get(known_id)
        except ResourceNotFound:
            pass
    return customer_id, found


def moment(value):
    return datetime.fromisoformat(value) if value else None
