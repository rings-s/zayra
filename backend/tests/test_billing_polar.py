"""What we ask Polar, and what we do with its answers. No request leaves this machine."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import httpx2
import pytest
from billing import polar_api, services
from billing.models import PolarEvent, Subscription
from billing.tasks import process_polar_event, sync_all_subscriptions
from businesses.services import create_business
from celery.exceptions import Retry
from django.conf import settings as django_settings
from django.utils import timezone
from polar import PolarNetworkError, PolarRateLimitError
from polar.v2026_10 import Polar
from polar.v2026_10.errors import ResourceNotFound

from .conftest import url

PAST = "2020-01-01T00:00:00Z"


@pytest.fixture(autouse=True)
def products(settings):
    settings.POLAR_PRODUCTS = {"prod_1": ("starter", "month")}


def sub(status, id="sub_1", created_at="2026-01-01T00:00:00Z", **extra):
    fields = {
        "product_id": "prod_1",
        "current_period_end": (timezone.now() + timedelta(days=30)).isoformat(),
        "cancel_at_period_end": False,
        "past_due_at": None,
        "ended_at": None,
        **extra,
    }
    return SimpleNamespace(id=id, status=status, created_at=created_at, **fields)


class FakePolar:
    """Polar's own rules, as its docs state them: one customer per email and per external ID."""

    def __init__(self):
        self.known = {}  # external ID -> customer
        self.subscriptions_by_customer = {}
        self.checkouts_made = []
        self.customers = SimpleNamespace(
            get_external=self._get,
            get_state_external=self._state,
            create=self._create,
        )
        self.subscriptions = SimpleNamespace(list=self._list, get=self._get_subscription)
        self.checkouts = SimpleNamespace(create=self._checkout)

    def has(self, business, *subscriptions):
        external_id = str(business.pk)
        self.known[external_id] = SimpleNamespace(id=f"cus_{external_id}", email=None)
        self.subscriptions_by_customer[external_id] = list(subscriptions)

    def _missing(self):
        raise ResourceNotFound(404, "not found")

    def _get(self, external_id):
        return self.known.get(external_id) or self._missing()

    def _state(self, external_id):
        customer = self._get(external_id)
        found = self.subscriptions_by_customer.get(external_id, [])
        active = [item for item in found if item.status in ("active", "trialing")]
        return SimpleNamespace(id=customer.id, active_subscriptions=active)

    def _create(self, *, external_id, email=None, **_):
        customer = SimpleNamespace(id=f"cus_{external_id}", email=email)
        self.known[external_id] = customer
        return customer

    def _list(self, *, external_customer_id, **_):
        return SimpleNamespace(items=self.subscriptions_by_customer.get(external_customer_id, []))

    def _get_subscription(self, id):
        everything = [s for group in self.subscriptions_by_customer.values() for s in group]
        return next((s for s in everything if s.id == id), None) or self._missing()

    def _checkout(self, *, external_customer_id=None, customer_email=None, **_):
        """Paying links the order to the external ID, else to whoever has that email."""
        payer = external_customer_id
        if payer not in self.known:
            same = [k for k, c in self.known.items() if c.email == customer_email]
            payer = same[0] if same else payer
            self.known.setdefault(payer, SimpleNamespace(id=f"cus_{payer}", email=customer_email))
        self.checkouts_made.append(payer)
        return SimpleNamespace(url="https://polar.test/checkout")


@pytest.fixture
def polar():
    fake = FakePolar()
    with patch("billing.polar_api.client", return_value=fake):
        yield fake


def ours(shop):
    return Subscription.objects.get(business=shop.business)


def was(shop, status, **extra):
    Subscription.objects.filter(business=shop.business).update(
        status=status, polar_subscription_id="sub_1", **extra
    )


def test_two_salons_of_one_owner_pay_separately(shop, owner_api, polar):
    second = create_business(
        owner=shop.owner,
        name="Second",
        branch={"name": "Malaz"},
        category=["hair"],
        serves=["women"],
    )
    for business in (shop.business, second):
        made = owner_api.post(f"/v1/businesses/{business.pk}/billing/checkout", {"plan": "starter"})
        assert made.status_code == 200, made.data
    assert polar.checkouts_made == [str(shop.business.pk), str(second.pk)]


def test_a_new_unpaid_attempt_does_not_hide_an_ended_plan(shop, polar):
    was(shop, "active")
    polar.has(
        shop.business,
        sub("incomplete", id="sub_2", created_at="2026-02-01T00:00:00Z"),
        sub("canceled", ended_at=PAST),
    )
    services.sync_subscription(shop.business.pk)
    assert not ours(shop).has_access


def test_a_first_unpaid_attempt_keeps_the_trial(shop, polar):
    polar.has(shop.business, sub("incomplete"))
    services.sync_subscription(shop.business.pk)
    assert (ours(shop).status, ours(shop).has_access) == ("trialing", True)
    assert ours(shop).polar_subscription_id == ""


def test_a_deleted_customer_loses_access(shop, polar):
    """Polar clears our ID when a customer is deleted, but keeps the ended subscription."""
    was(shop, "active")
    polar.subscriptions_by_customer["gone"] = [sub("canceled", ended_at=PAST)]
    services.sync_subscription(shop.business.pk)
    assert not ours(shop).has_access


def test_a_wrong_token_does_not_close_shops(shop, polar, caplog):
    """A token for another organization answers "not found" for everyone."""
    was(shop, "active")
    services.sync_subscription(shop.business.pk)
    assert ours(shop).has_access
    assert "no longer has" in caplog.text


def test_a_lost_webhook_is_repaired_at_night(shop, owner_api, polar):
    Subscription.objects.update(trial_ends_at=timezone.now())
    owner_api.post(url(shop, "billing/checkout"), {"plan": "starter"})
    polar.has(shop.business, sub("active"))
    sync_all_subscriptions()
    assert ours(shop).status == "active"


def test_a_returning_shop_is_repaired_at_night(shop, polar):
    was(shop, "canceled", polar_customer_id="cus_1", current_period_end=timezone.now())
    polar.has(shop.business, sub("active", id="sub_2"))
    sync_all_subscriptions()
    assert ours(shop).status == "active"


def test_no_second_checkout_before_the_webhook_lands(shop, owner_api, polar):
    polar.has(shop.business, sub("active"))
    again = owner_api.post(url(shop, "billing/checkout"), {"plan": "starter"})
    assert again.data["code"] == "already_subscribed"
    assert polar.checkouts_made == []
    assert ours(shop).status == "active"


def test_starting_a_checkout_does_not_open_the_portal(shop, owner_api, polar):
    owner_api.post(url(shop, "billing/checkout"), {"plan": "starter"})
    assert owner_api.post(url(shop, "billing/portal")).data["code"] == "not_subscribed"


@pytest.mark.parametrize(
    ("error", "retries"),
    [
        (PolarNetworkError("down"), True),
        (PolarRateLimitError(429, retry_after=900), True),
        (ResourceNotFound(401, "bad token"), False),
    ],
)
def test_only_passing_problems_are_retried(shop, error, retries):
    PolarEvent.objects.create(
        webhook_id="wh_1", type="customer.state_changed", business_id=shop.business.pk
    )
    with (
        patch("billing.services.sync_subscription", side_effect=error),
        patch.object(process_polar_event, "retry", side_effect=Retry()) as retry,
        pytest.raises(Retry if retries else ResourceNotFound),
    ):
        process_polar_event("wh_1")
    assert retry.called is retries
    if isinstance(error, PolarRateLimitError):
        assert retry.call_args.kwargs["countdown"] >= 900
    assert PolarEvent.objects.get().processed_at is None


def test_an_unreachable_queue_fails_fast():
    """Polar stops waiting after 10 seconds."""
    options = django_settings.CELERY_BROKER_TRANSPORT_OPTIONS
    assert options["socket_connect_timeout"] <= 1


def test_requests_match_the_real_sdk(shop, settings):
    """The real client builds the requests; only the network is replaced."""
    import json

    sent = []

    def answer(request):
        sent.append((request.method, request.url.path, json.loads(request.content or "null")))
        if request.method == "GET":
            return httpx2.Response(404, json={"error": "ResourceNotFound", "detail": "no"})
        now = "2026-01-01T00:00:00Z"
        customer = dict.fromkeys(
            ["modified_at", "billing_name", "billing_address", "tax_id", "deleted_at"]
        ) | {
            "id": "cus_1",
            "created_at": now,
            "metadata": {},
            "email_verified": False,
            "type": "team",
            "name": "Lamsa",
            "organization_id": "org_1",
            "first_user_event_at": None,
            "avatar_url": None,
        }
        if request.url.path == "/v1/customers/":
            return httpx2.Response(201, json=customer)
        return httpx2.Response(503, text="stop here")

    real = Polar("token", environment="sandbox")
    real._client._client = httpx2.Client(
        base_url="https://sandbox-api.polar.sh", transport=httpx2.MockTransport(answer)
    )
    with patch("billing.polar_api.client", return_value=real):
        assert polar_api.ensure_customer(business=shop.business, user=shop.owner) == "cus_1"
        with pytest.raises(polar_api.PolarError):
            polar_api.create_checkout(
                business=shop.business, product_id="prod_1", ip_address="5.5.5.5"
            )
    external_id = str(shop.business.pk)
    created = next(body for method, path, body in sent if path == "/v1/customers/")
    assert created == {
        "type": "team",
        "external_id": external_id,
        "name": "Lamsa",
        "owner": {
            "email": shop.owner.email,
            "name": shop.owner.name,
            "external_id": str(shop.owner.pk),
        },
    }
    checkout = next(body for _, path, body in sent if path == "/v1/checkouts/")
    assert checkout["external_customer_id"] == external_id
    assert checkout["customer_ip_address"] == "5.5.5.5"
    assert checkout["allow_trial"] is False
    assert "customer_email" not in checkout
