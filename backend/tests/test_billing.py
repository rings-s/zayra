import base64
import hashlib
import hmac
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from billing import services
from billing.models import PolarEvent, Subscription
from billing.tasks import sync_all_subscriptions
from django.utils import timezone
from polar.v2026_10.webhooks import PolarWebhookVerificationError, validate_event
from rest_framework.test import APIClient

from .conftest import member, url

SECRET = "polar_whs_test"
SAMPLES = Path(__file__).parent / "fixtures" / "polar"


@pytest.fixture(autouse=True)
def polar_settings(settings):
    settings.POLAR_WEBHOOK_SECRET = SECRET
    settings.POLAR_PRODUCTS = {"prod_1": ("starter", "month"), "prod_2": ("pro", "month")}


def polar_says(status, **extra):
    now = timezone.now()
    fields = {
        "id": "sub_1",
        "status": status,
        "product_id": "prod_1",
        "current_period_end": (now + timedelta(days=30)).isoformat(),
        "cancel_at_period_end": False,
        "past_due_at": None,
        "ended_at": None,
        **extra,
    }
    return patch(
        "billing.polar_api.current_subscription",
        return_value=("cus_1", SimpleNamespace(**fields)),
    )


def signed(body, webhook_id="wh_1", secret=SECRET):
    timestamp = str(int(timezone.now().timestamp()))
    content = f"{webhook_id}.{timestamp}.".encode() + body
    signature = base64.b64encode(hmac.new(secret.encode(), content, hashlib.sha256).digest())
    return {
        "webhook-id": webhook_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": f"v1,{signature.decode()}",
    }


def deliver(shop, capture, webhook_id="wh_1", secret=SECRET, encoding="utf-8"):
    event = {
        "type": "customer.state_changed",
        "timestamp": timezone.now().isoformat(),
        "data": {"id": "cus_1", "external_id": str(shop.business.pk)},
    }
    body = json.dumps(event).encode(encoding)
    with capture(execute=True):
        return APIClient().post(
            "/v1/webhooks/polar",
            body,
            content_type="application/json",
            headers=signed(body, webhook_id, secret),
        )


@pytest.fixture
def capture(django_capture_on_commit_callbacks):
    return django_capture_on_commit_callbacks


def test_our_signature_matches_the_sdk():
    body = b'{"type": "x"}'
    with pytest.raises(Exception) as error:
        validate_event(body, signed(body), SECRET)
    assert not isinstance(error.value, PolarWebhookVerificationError)


def test_same_webhook_twice(shop, capture):
    with polar_says("active") as asked:
        assert deliver(shop, capture).status_code == 202
        assert deliver(shop, capture).status_code == 202
    assert asked.call_count == 1 and PolarEvent.objects.count() == 1
    found = Subscription.objects.get()
    assert (found.status, found.polar_subscription_id) == ("active", "sub_1")


@pytest.mark.parametrize("path", sorted(SAMPLES.glob("*.json")), ids=lambda path: path.stem)
def test_real_samples_find_the_shop(shop, capture, path):
    """Made with `polar webhook trigger <event> --dry-run --json --seed 1`."""
    event = json.loads(path.read_text())
    owner = event["data"].get("customer", event["data"])
    assert "external_id" in owner
    owner["external_id"] = str(shop.business.pk)
    body = json.dumps(event).encode()
    with polar_says("active") as asked, capture(execute=True):
        answer = APIClient().post(
            "/v1/webhooks/polar", body, content_type="application/json", headers=signed(body)
        )
    assert answer.status_code == 202
    assert asked.call_args.args[0] == shop.business.pk


def test_other_events_are_accepted_and_ignored(shop):
    body = b'{"type": "order.paid", "data": {}}'
    answer = APIClient().post(
        "/v1/webhooks/polar", body, content_type="application/json", headers=signed(body)
    )
    assert answer.status_code == 202 and not PolarEvent.objects.exists()


def test_bad_signature_changes_nothing(shop, capture):
    with polar_says("active") as asked:
        assert deliver(shop, capture, secret="wrong").status_code == 403
        # Unreadable text must not slip past the signature check.
        assert deliver(shop, capture, secret="wrong", encoding="utf-16").status_code == 403
    assert not asked.called and Subscription.objects.get().status == "trialing"


def test_success_page_gives_no_access(shop, owner_api):
    Subscription.objects.update(trial_ends_at=timezone.now())
    billing = owner_api.get(url(shop, "billing"), {"checkout": "done"})
    assert billing.data["has_access"] is False


@pytest.mark.parametrize(
    ("status", "extra", "ours", "access"),
    [
        ("active", {}, "active", True),
        ("past_due", {}, "past_due", True),
        ("past_due", {"past_due_at": "2020-01-01T00:00:00Z"}, "past_due", False),
        ("canceled", {}, "canceled", True),
        ("canceled", {"ended_at": "2020-01-01T00:00:00Z"}, "canceled", False),
        ("unpaid", {}, "canceled", False),
        ("paused", {}, "canceled", False),
    ],
)
def test_access_follows_the_current_state(shop, status, extra, ours, access):
    with polar_says(status, **extra):
        services.sync_subscription(shop.business.pk)
    found = Subscription.objects.get()
    assert (found.status, found.has_access) == (ours, access)
    # The search filter and the property must agree.
    assert Subscription.objects.with_access().exists() is access


def test_no_polar_customer_keeps_our_trial(shop):
    with patch("billing.polar_api.current_subscription", return_value=("", None)):
        services.sync_subscription(shop.business.pk)
    assert Subscription.objects.get().has_access


def test_only_the_owner_opens_billing(shop, owner_api, settings):
    settings.SELLABLE_PLANS = ["starter"]
    manager = member(shop, "manager")
    for path in ("billing/checkout", "billing/portal"):
        assert manager.post(url(shop, path), {"plan": "starter"}).status_code == 403
    with (
        patch("billing.polar_api.current_subscription", return_value=("", None)),
        patch("billing.polar_api.ensure_customer", return_value="cus_1"),
        patch("billing.polar_api.create_checkout", return_value="https://polar.sh/x") as made,
    ):
        link = owner_api.post(url(shop, "billing/checkout"), {"plan": "starter"})
    assert link.data == {"url": "https://polar.sh/x"}
    assert made.call_args.kwargs["product_id"] == "prod_1"
    unsold = owner_api.post(url(shop, "billing/checkout"), {"plan": "pro"})
    assert unsold.data["code"] == "plan_not_sold"
    assert owner_api.post(url(shop, "billing/portal")).data["code"] == "not_subscribed"


def test_late_payment_emails_the_owner_once(shop, capture, mailoutbox):
    with polar_says("past_due"):
        for _ in range(2):
            with capture(execute=True):
                services.sync_subscription(shop.business.pk)
    assert len(mailoutbox) == 1


def test_nightly_repair(shop):
    Subscription.objects.update(polar_customer_id="cus_1", status="active")
    with polar_says("canceled", ended_at="2020-01-01T00:00:00Z"):
        sync_all_subscriptions()
    assert not Subscription.objects.get().has_access


def test_past_due_is_found_outside_the_customer_state():
    from billing import polar_api

    late = SimpleNamespace(status="past_due", id="late", created_at="2026-01-01")
    old = SimpleNamespace(status="canceled", id="old", created_at="2026-02-01")
    fake = SimpleNamespace(
        customers=SimpleNamespace(
            get_state_external=lambda _: SimpleNamespace(id="cus", active_subscriptions=[])
        ),
        subscriptions=SimpleNamespace(list=lambda **_: SimpleNamespace(items=[old, late])),
    )
    with patch("billing.polar_api.client", return_value=fake):
        assert polar_api.current_subscription("x") == ("cus", late)


def test_trial_includes_pro_until_the_owner_pays_for_starter(owner_api):
    body = {"name": "Noura", "slug": "noura", "branch": {"name": "Olaya"}}
    made = owner_api.post("/v1/businesses", body, format="json")
    assert made.status_code == 201, made.data
    path = f"/v1/businesses/{made.data['id']}"
    plan = owner_api.get(f"{path}/billing").data
    assert (plan["plan"], plan["status"]) == ("pro", "trialing")
    assert owner_api.post(f"{path}/products", {"name": "Shampoo"}).status_code == 201
    Subscription.objects.filter(business=made.data["id"]).update(plan="starter", status="active")
    assert owner_api.post(f"{path}/products", {"name": "Oil"}).data["code"] == "plan_feature"
    assert len(owner_api.get(f"{path}/products").data["results"]) == 1
