"""What each plan includes (docs/marketing/pricing.md). The dashboard reads the same table."""

from common.exceptions import DomainError
from common.locks import lock_name

from .models import Subscription

_STARTER = {"booking", "rooms", "reminders", "reviews", "page", "export"}
_PRO = _STARTER | {"payments", "commission", "stock", "loyalty", "offers"}

PLANS = {
    "starter": {"branches": 1, "staff": 5, "messages": 500, "features": _STARTER},
    "pro": {"branches": 1, "staff": 15, "messages": 1500, "features": _PRO},
    "business": {
        "branches": 3,
        "staff": 45,
        "messages": 3000,
        "features": _PRO | {"branch_reports", "transfers"},
    },
}


def has_feature(business, name):
    return name in PLANS[business.subscription.plan]["features"]


def check_limit(business, name, count):
    """Raise `plan_limit` when one more would not fit. Call inside a transaction."""
    # Two people adding the last one at once must not both succeed. The plan is read after the
    # lock, because a downgrade holds it too.
    lock_name(f"{name}:{business.pk}")
    plan = Subscription.objects.values_list("plan", flat=True).get(business=business)
    limit = PLANS[plan][name]
    if count() >= limit:
        raise DomainError(
            "plan_limit",
            f"Your plan includes {limit} {name}.",
            status=403,
            fields={"limit": limit, "name": name},
        )
