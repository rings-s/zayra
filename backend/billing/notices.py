"""Emails to owners about their plan (docs/marketing/messages.md, "To owners")."""

import logging
from datetime import timedelta

from accounts.models import Membership
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Case, Q, Sum, When
from django.utils import timezone
from notifications.models import Notification

from .models import PAST_DUE_GRACE, Subscription
from .plans import PLANS

logger = logging.getLogger(__name__)

TRIAL_WARNING = timedelta(days=3)
# After an outage we still tell people, but never about a trial that ended long ago.
STILL_NEWS = timedelta(days=7)
MESSAGES_WARNING_PERCENT = 80
MARKETING_WEIGHT = 4

EMAILS = {
    "trial_ending": {
        "en": (
            "Your trial ends {date}",
            "Choose a plan to keep taking bookings. Your data stays either way.",
        ),
        "ar": (
            "تنتهي تجربتك في {date}",
            "اختر باقة لتستمر في استقبال الحجوزات. بياناتك محفوظة في كل الأحوال.",
        ),
    },
    "messages": {
        "en": (
            "Most of this month's messages are used",
            "You've used {used} of {limit} WhatsApp messages. Your reminders are still being sent.",
        ),
        "ar": (
            "استُخدمت معظم رسائل هذا الشهر",
            "استخدمت {used} من {limit} رسالة واتساب. ما زالت التذكيرات تُرسل.",
        ),
    },
    "paused": {
        "en": (
            "Your new plan is smaller, so some of your team or branches are paused",
            "Your plan includes {staff} staff and {branches}. The others take no new bookings, "
            "but visits already booked go on as planned. Nothing is deleted. "
            "We kept those with the most bookings. You can choose others.",
        ),
        "ar": (
            "باقتك الجديدة أصغر، فأوقفنا مؤقتًا بعض فريقك أو فروعك",
            "تشمل باقتك {staff} موظفين و{branches}. لا يستقبل الباقون حجوزات جديدة، "
            "والمواعيد المحجوزة مستمرة كما هي. لم يُحذف شيء. "
            "أبقينا من لديهم أكثر الحجوزات، ويمكنك اختيار غيرهم.",
        ),
    },
    "past_due": {
        "en": (
            "We couldn't renew your plan",
            "Nothing has stopped. Update your card by {date}.",
        ),
        "ar": ("لم نتمكن من تجديد باقتك", "لم يتوقف شيء. حدّث بطاقتك قبل {date}."),
    },
    "ended": {
        "en": (
            "Your plan has ended",
            "Existing tickets still work. New bookings are paused. You can export your data.",
        ),
        "ar": (
            "انتهت باقتك",
            "التذاكر الحالية ما زالت تعمل. توقفت الحجوزات الجديدة. يمكنك تصدير بياناتك.",
        ),
    },
}
EMAILS["trial_ended"] = {
    "en": ("Your trial has ended", EMAILS["ended"]["en"][1]),
    "ar": ("انتهت تجربتك", EMAILS["ended"]["ar"][1]),
}


BRANCHES = {"en": ("1 branch", "{} branches"), "ar": ("فرعًا واحدًا", "{} فروع")}


def email_owners(subscription, kind, **values):
    link = f"{settings.DASHBOARD_URL}/settings/subscription"
    if kind == "past_due":
        since = subscription.past_due_since or timezone.now()
        values["date"] = f"{since + PAST_DUE_GRACE:%Y-%m-%d}"
    limits = PLANS[subscription.plan]
    owners = Membership.objects.filter(
        business=subscription.business_id, role=Membership.Role.OWNER
    ).select_related("user")
    for owner in owners:
        language = owner.user.language
        subject, body = EMAILS[kind][language]
        if kind == "paused":
            values["staff"] = limits["staff"]
            values["branches"] = BRANCHES[language][limits["branches"] > 1].format(
                limits["branches"]
            )
        send_mail(
            subject.format(**values), f"{body.format(**values)}\n{link}", None, [owner.user.email]
        )


def _send_once(due, field, kind, values):
    """Email each shop in `due`, then remember it. A failed email is tried again next hour."""
    for pk in list(due.values_list("pk", flat=True)):
        try:
            with transaction.atomic():
                # Checked again under the lock: the owner may have paid a moment ago.
                subscription = due.select_for_update(skip_locked=True).filter(pk=pk).first()
                if subscription is None:
                    continue
                email_owners(subscription, kind, **values(subscription))
                Subscription.objects.filter(pk=pk).update(**{field: timezone.now()})
        except Exception:  # one bad address must not stop everyone else's email
            logger.exception("Could not send the %s email", kind)


def send_trial_notices():
    now = timezone.now()
    trials = Subscription.objects.filter(status=Subscription.Status.TRIALING)
    _send_once(
        trials.filter(
            trial_ends_at__gt=now,
            trial_ends_at__lte=now + TRIAL_WARNING,
            trial_ending_sent_at=None,
        ),
        "trial_ending_sent_at",
        "trial_ending",
        lambda subscription: {"date": f"{subscription.trial_ends_at:%Y-%m-%d}"},
    )
    _send_once(
        trials.filter(
            trial_ends_at__lte=now, trial_ends_at__gt=now - STILL_NEWS, trial_ended_sent_at=None
        ),
        "trial_ended_sent_at",
        "trial_ended",
        lambda subscription: {},
    )


def _month_start():
    return timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def messages_this_month():
    """WhatsApp messages that count towards the plan. Push is unlimited."""
    return Notification.objects.filter(
        channel=Notification.Channel.WHATSAPP, sent_at__gte=_month_start()
    )


# A win-back or an offer costs about four times a reminder (pricing.md).
WEIGHT = Sum(Case(When(kind__in=Notification.MARKETING, then=MARKETING_WEIGHT), default=1))


def messages_used(business_id):
    found = messages_this_month().filter(business=business_id)
    return found.aggregate(number=WEIGHT)["number"] or 0


def messages_left(business):
    return max(PLANS[business.subscription.plan]["messages"] - messages_used(business.pk), 0)


def warn_about_messages():
    """Once a month, at 80%. Nothing is ever stopped."""
    lowest = min(plan["messages"] for plan in PLANS.values()) * MESSAGES_WARNING_PERCENT // 100
    used = dict(
        messages_this_month()
        .exclude(business=None)
        .values("business")
        .annotate(number=WEIGHT)
        .filter(number__gte=lowest)
        .values_list("business", "number")
    )
    for plan, includes in PLANS.items():
        limit = includes["messages"]
        near = [
            pk for pk, number in used.items() if number * 100 >= limit * MESSAGES_WARNING_PERCENT
        ]
        _send_once(
            Subscription.objects.filter(
                Q(messages_warned_at=None) | Q(messages_warned_at__lt=_month_start()),
                plan=plan,
                business__in=near,
            ),
            "messages_warned_at",
            "messages",
            lambda subscription, limit=limit: {
                "used": used[subscription.business_id],
                "limit": limit,
            },
        )
