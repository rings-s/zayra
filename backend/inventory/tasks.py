"""One email a day at most, and only when something needs a person (STOCK-2, 11, MONEY-8, 9)."""

import logging
from datetime import timedelta

from accounts.models import Membership
from billing.models import Subscription
from billing.plans import PLANS
from businesses.models import Business
from celery import shared_task
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone
from finance import ledger
from finance.models import RecurringExpense
from finance.services import bills_to_confirm

from .models import BranchStock, Purchase
from .services import EXPIRY_WARNING_DAYS, expiring

logger = logging.getLogger(__name__)

TEXT = {
    "en": {
        "subject": "{shop}: a few things need you today",
        "low": "Running low: {name}, {branch}",
        "expiring": "Check the shelf: {name} expires {date}, {branch}",
        "due": "Bill due {date}: {name}, {amount} {currency}",
        "bill": "Monthly bill to confirm: {name}, {amount} {currency}",
        "somewhere": "purchase",
    },
    "ar": {
        "subject": "{shop}: أمور تحتاجك اليوم",
        "low": "أوشك على النفاد: {name}، {branch}",
        "expiring": "راجع الرف: {name} تنتهي صلاحيته في {date}، {branch}",
        "due": "فاتورة تستحق في {date}: {name}، {amount} {currency}",
        "bill": "فاتورة شهرية تنتظر تأكيدك: {name}، {amount} {currency}",
        "somewhere": "مشتريات",
    },
}


def _news(business, low):
    """(kind, values) for each thing worth telling, each on one day only."""
    today = ledger.local_today(business)
    for shelf in low:
        yield "low", {"name": shelf.product.name, "branch": shelf.branch.name}
    shelves = BranchStock.objects.filter(
        business=business, units__gt=0, product__is_active=True, branch__is_paused=False
    )
    for shelf, day, _ in expiring(shelves.select_related("product", "branch__business")):
        if day == today + timedelta(days=EXPIRY_WARNING_DAYS):
            yield (
                "expiring",
                {"name": shelf.product.name, "branch": shelf.branch.name, "date": day},
            )
    purchases = Purchase.objects.filter(
        business=business, due_date__in=[today, today + timedelta(days=3)]
    ).exclude(status=Purchase.Status.CANCELLED)
    for purchase in purchases.select_related("supplier").prefetch_related("items", "payments"):
        if purchase.owed:
            name = purchase.supplier.name if purchase.supplier else None
            yield "due", {"name": name, "date": purchase.due_date, "amount": purchase.owed}
    for bill, day in bills_to_confirm(RecurringExpense.objects.filter(business=business), today):
        if day == today:
            yield "bill", {"name": bill.name, "amount": bill.amount}


@shared_task
def send_shop_alerts():
    plans = [name for name, plan in PLANS.items() if "stock" in plan["features"]]
    active = Subscription.objects.with_access().filter(plan__in=plans)
    for pk in active.values_list("business_id", flat=True).iterator():
        send_shop_alert.delay(str(pk))


@shared_task
def send_shop_alert(business_id):
    business = Business.objects.get(pk=business_id)
    with transaction.atomic():
        low = list(
            BranchStock.objects.select_for_update(of=("self",), skip_locked=True)
            .filter(
                business=business,
                low_alerted_at=None,
                product__is_active=True,
                branch__is_paused=False,
            )
            .exclude(low_since=None)
            .select_related("product", "branch")
        )
        news = list(_news(business, low))
        if not news:
            return
        owners = Membership.objects.filter(business=business, role=Membership.Role.OWNER)
        for owner in owners.select_related("user"):
            text = TEXT[owner.user.language]
            lines = [
                text[kind].format(
                    **{**values, "name": values["name"] or text["somewhere"]},
                    currency=business.currency,
                )
                for kind, values in news
            ]
            subject = " ".join(text["subject"].format(shop=business.name).split())
            body = "\n".join([*lines, "", settings.DASHBOARD_URL])
            send_mail(subject, body, None, [owner.user.email])
        BranchStock.objects.filter(pk__in=[shelf.pk for shelf in low]).update(
            low_alerted_at=timezone.now()
        )
