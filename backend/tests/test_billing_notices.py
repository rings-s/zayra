"""Emails about the plan: each one once, and only while it is true."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from billing import polar_api, services
from billing.checks import polar_is_ready
from billing.models import Subscription
from billing.tasks import send_billing_notices
from django.utils import timezone
from notifications.models import Notification
from polar.v2026_10.errors import HTTPValidationError, ResourceNotFound

from .conftest import url


def trial_ends(**delta):
    Subscription.objects.update(trial_ends_at=timezone.now() + timedelta(**delta))


@pytest.fixture(autouse=True)
def english(shop):
    shop.owner.language = "en"
    shop.owner.save()


def test_trial_emails_come_once_each(shop, mailoutbox):
    trial_ends(days=4)
    send_billing_notices()
    assert mailoutbox == []
    trial_ends(days=2)
    send_billing_notices()
    send_billing_notices()
    trial_ends(minutes=-1)
    send_billing_notices()
    send_billing_notices()
    assert [mail.subject[:14] for mail in mailoutbox] == ["Your trial end", "Your trial has"]
    assert "/settings/subscription" in mailoutbox[0].body


@pytest.mark.parametrize("status", ["active", "past_due", "canceled"])
def test_no_trial_email_after_choosing_a_plan(shop, mailoutbox, status):
    trial_ends(days=2)
    Subscription.objects.update(status=status)
    send_billing_notices()
    trial_ends(minutes=-1)
    send_billing_notices()
    assert mailoutbox == []


def test_no_email_about_a_trial_that_ended_long_ago(shop, mailoutbox):
    trial_ends(days=-30)
    send_billing_notices()
    assert mailoutbox == []


def test_a_failed_email_is_tried_again(shop, mailoutbox):
    trial_ends(days=2)
    with patch("billing.notices.send_mail", side_effect=OSError("mail is down")):
        send_billing_notices()
    assert Subscription.objects.get().trial_ending_sent_at is None
    send_billing_notices()
    assert len(mailoutbox) == 1


def sent(shop, number, **extra):
    fields = {"channel": "whatsapp", "sent_at": timezone.now(), **extra}
    Notification.objects.bulk_create(
        Notification(business=shop.business, kind="visit_today", **fields) for _ in range(number)
    )


def test_messages_warning_at_80_percent_once_a_month(shop, other_shop, mailoutbox):
    Subscription.objects.update(plan="starter")
    sent(shop, 399)
    sent(shop, 50, channel="push")
    sent(shop, 50, sent_at=timezone.now() - timedelta(days=32))
    sent(other_shop, 50)
    send_billing_notices()
    assert mailoutbox == []
    sent(shop, 1)
    send_billing_notices()
    send_billing_notices()
    [mail] = mailoutbox
    assert mail.to == [shop.owner.email] and "400 of 500" in mail.body
    # Next month it may be sent again.
    Subscription.objects.update(messages_warned_at=timezone.now() - timedelta(days=32))
    send_billing_notices()
    assert len(mailoutbox) == 2


def test_a_bigger_plan_has_a_bigger_allowance(shop, mailoutbox):
    Subscription.objects.update(plan="pro", status="active")
    sent(shop, 400)
    send_billing_notices()
    assert mailoutbox == []


# --- Problems the real sandbox showed us ------------------------------------------------


def refused_by_polar(location):
    def missing(*_, **__):
        raise ResourceNotFound(404, "not found")

    def refuse(**_):
        problem = SimpleNamespace(loc=["body", "team", *location], msg="not valid")
        raise HTTPValidationError(422, SimpleNamespace(detail=[problem]))

    customers = SimpleNamespace(get_external=missing, get_state_external=missing, create=refuse)
    return patch("billing.polar_api.client", return_value=SimpleNamespace(customers=customers))


@pytest.mark.parametrize(
    ("location", "status", "code"),
    [
        (["owner", "email"], 400, "email_not_accepted"),
        (["name"], 503, "billing_unavailable"),
    ],
)
def test_a_refused_email_is_explained(shop, owner_api, settings, location, status, code):
    settings.POLAR_PRODUCTS = {"prod_1": ("starter", "month")}
    with refused_by_polar(location):
        answer = owner_api.post(url(shop, "billing/checkout"), {"plan": "starter"})
    assert (answer.status_code, answer.data["code"]) == (status, code)


def test_a_broken_mail_server_does_not_stop_billing(
    shop, settings, django_capture_on_commit_callbacks
):
    settings.POLAR_PRODUCTS = {"prod_1": ("starter", "month")}
    late = SimpleNamespace(
        id="sub_1",
        status="past_due",
        product_id="prod_1",
        current_period_end=None,
        cancel_at_period_end=False,
        past_due_at=None,
        ended_at=None,
    )
    with (
        patch.object(polar_api, "current_subscription", return_value=("cus_1", late)),
        patch("billing.notices.send_mail", side_effect=OSError("mail is down")) as mail,
        django_capture_on_commit_callbacks(execute=True),
    ):
        services.sync_subscription(shop.business.pk)
    assert mail.called and Subscription.objects.get().status == "past_due"


def test_deploy_check_wants_everything_an_owner_needs_to_pay(settings):
    settings.POLAR_ENVIRONMENT, settings.SELLABLE_PLANS = "live", ["starter"]
    settings.POLAR_ACCESS_TOKEN = settings.POLAR_WEBHOOK_SECRET = ""
    settings.POLAR_PRODUCTS = {"prod_1": ("starter", "month")}
    found = [error.id for error in polar_is_ready(None)]
    assert found == [f"billing.E00{number}" for number in (1, 2, 3, 4)]
    settings.POLAR_ENVIRONMENT = "sandbox"
    settings.POLAR_ACCESS_TOKEN = settings.POLAR_WEBHOOK_SECRET = "x"
    settings.POLAR_PRODUCTS["prod_2"] = ("starter", "year")
    assert polar_is_ready(None) == []
