"""Messages to many clients: win-backs and offers (GROW-2, GROW-3).

Only to people who agreed, at most one a month from each shop, and never with a false promise.
"""

from datetime import timedelta

from audit.services import record
from billing.notices import MARKETING_WEIGHT, messages_left
from bookings.availability import Calendar, local_day
from bookings.models import Appointment, Service
from common.exceptions import DomainError
from common.locks import lock_name
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.utils import timezone
from finance import ledger
from finance.models import LedgerEntry
from notifications.models import Notification
from notifications.services import campaign_started

from . import offers, retention
from .models import Campaign, WinBackSettings

GAP = timedelta(days=30)
COUNTS_FOR = timedelta(days=30)
SENT = [Notification.Status.SENT, Notification.Status.DELIVERED]
NOT_SENT = [Notification.Status.FAILED, Notification.Status.SKIPPED]


def _messages(**where):
    return Notification.objects.filter(
        business=OuterRef("business"),
        client=OuterRef("client"),
        kind__in=Notification.MARKETING,
        **where,
    )


def _asked_for(business, inactive_days, clients):
    found = retention.clients(business)
    if inactive_days:
        found = retention.quiet(found, inactive_days)
    if clients:
        found = found.filter(client__in=clients)
    return found


def ready(found):
    """Agreed, and heard nothing from this shop for a month."""
    recent = _messages(created_at__gt=timezone.now() - GAP).exclude(status__in=NOT_SENT)
    return found.filter(agreed=True).exclude(Exists(recent))


def preview(business, *, inactive_days=None, clients=()):
    found = _asked_for(business, inactive_days, clients)
    number = ready(found).count()
    return {
        "clients": found.count(),
        "agreed": found.filter(agreed=True).count(),
        "ready": number,
        # Push is free, so this is the most it can cost.
        "messages_at_most": number * MARKETING_WEIGHT,
        "messages_left": messages_left(business),
    }


def _has_free_time(business):
    """Our message says "free times this week", so check that it is true."""
    services = Service.objects.filter(business=business, is_active=True)[:20]
    for branch in business.branches.filter(is_paused=False):
        today = local_day(branch, timezone.now())
        for number in range(7):
            for service in services:
                if Calendar(branch, service, today + timedelta(days=number)).slots():
                    return True
    return False


@transaction.atomic
def start(access, *, kind, offer=None, inactive_days=None, clients=()):
    business = access.business
    # Two managers pressing Send at once must not write to the same person twice.
    lock_name(f"marketing:{business.pk}")
    if offer and not offers.is_live(offer):
        raise DomainError("offer_ended", "This offer has ended.")
    if not offer and not _has_free_time(business):
        raise DomainError("no_free_times", "There are no free times this week to invite people to.")
    ids = list(ready(_asked_for(business, inactive_days, clients)).values_list("client", flat=True))
    if not ids:
        raise DomainError(
            "nobody_to_write_to",
            "Nobody here has agreed to messages, or they already had one this month.",
        )
    campaign = Campaign.objects.create(
        business=business,
        kind=kind,
        offer=offer,
        inactive_days=inactive_days,
        created_by=access.user,
    )
    campaign_started(campaign, ids)
    record(access, "campaign.started", campaign, after={"kind": kind, "clients": len(ids)})
    return campaign


@transaction.atomic
def send_automatic(settings):
    """Once for each time a client goes quiet. Someone gone much longer is left alone."""
    business = settings.business
    lock_name(f"marketing:{business.pk}")
    settings = WinBackSettings.objects.select_related("business").get(pk=settings.pk)
    if not settings.is_on:
        return 0
    days = settings.inactive_days
    already = _messages(kind=Notification.Kind.WIN_BACK, created_at__gt=OuterRef("last_visit_at"))
    ids = list(
        ready(_asked_for(business, days, ()))
        .filter(last_visit_at__gte=timezone.now() - timedelta(days=days) - GAP)
        .exclude(Exists(already.exclude(status__in=NOT_SENT)))
        .values_list("client", flat=True)
    )
    if not ids or not _has_free_time(business):
        return 0
    month = timezone.now().astimezone(business.zone).date().replace(day=1)
    campaign, _ = Campaign.objects.get_or_create(
        business=business,
        automatic_month=month,
        defaults={"kind": Campaign.Kind.WIN_BACK, "inactive_days": days},
    )
    # A failed message this month leaves its row behind, and one campaign writes once.
    written = set(campaign.notifications.values_list("client", flat=True))
    ids = [pk for pk in ids if pk not in written]
    campaign_started(campaign, ids)
    return len(ids)


# --- What it brought --------------------------------------------------------------------


def _money(business, visits):
    """(sales, what is left after VAT, products and commission) of finished visits."""
    done = visits.filter(status=Appointment.Status.COMPLETED)
    sales = done.aggregate(n=Sum("price", default=0))["n"]
    costs = LedgerEntry.objects.filter(
        appointment__in=done.values("pk"), type__in=["commission", "consumable"]
    ).aggregate(n=Sum("amount", default=0))["n"]
    vat = ledger.vat_inside(business, sales, ledger.local_today(business)) if sales else 0
    return sales, sales - vat - costs


def _outcome(business, visits, *, with_money):
    counts = visits.aggregate(
        booked=Count("pk", filter=~Q(status__in=["cancelled", "pending"])),
        came=Count("pk", filter=Q(status="completed")),
    )
    sales, kept = _money(business, visits) if with_money else (None, None)
    return {**counts, "sales": sales, "kept": kept}


def campaign_results(campaign, *, with_money):
    """Visits booked within 30 days after the message arrived."""
    received = Notification.objects.filter(
        campaign=campaign,
        client=OuterRef("client"),
        status__in=SENT,
        sent_at__lte=OuterRef("created_at"),
        sent_at__gte=OuterRef("created_at") - COUNTS_FOR,
    )
    visits = Appointment.objects.filter(Exists(received), business=campaign.business_id)
    sent = campaign.notifications.filter(status__in=SENT)
    return {
        "chosen": campaign.notifications.aggregate(n=Count("client", distinct=True))["n"],
        "sent": sent.aggregate(n=Count("client", distinct=True))["n"],
        **_outcome(campaign.business, visits, with_money=with_money),
    }


def offer_results(offer, *, with_money):
    """Visits booked at the offer's price, whether or not a message brought them."""
    return _outcome(offer.business, offer.visits.all(), with_money=with_money)
