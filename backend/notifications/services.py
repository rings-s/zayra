"""Save messages in the same transaction as the change they describe, then send them in a job."""

import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from billing.access import has_access
from billing.notices import MARKETING_WEIGHT, messages_left
from billing.plans import has_feature
from common.phone import phone_hash
from django.db import transaction
from django.utils import timezone

from . import content, sender
from .models import ClientDevice, MessagePreference, Notification

logger = logging.getLogger(__name__)

Kind, Channel, Status = Notification.Kind, Notification.Channel, Notification.Status

MAX_ATTEMPTS = 5
PUSH_WAIT = timedelta(minutes=10)
POLITE_HOURS = (10, 21)


# --- Called by bookings -----------------------------------------------------------------


def visit_booked(appointment, kind=Kind.BOOKING_CONFIRMED):
    """The visit has a new time: drop old messages, tell the client, and plan the reminders."""
    if kind is None:
        return
    _drop_queued(appointment)
    _queue(appointment, kind)
    now = timezone.now()
    for reminder, hours in ((Kind.VISIT_REMINDER, 24), (Kind.VISIT_TODAY, 2)):
        send_after = appointment.start_at - timedelta(hours=hours)
        if send_after > now:  # skip a reminder whose time has already passed
            _queue(appointment, reminder, send_after=send_after)


def visit_ended(appointment, *, tell_client):
    _drop_queued(appointment)
    if tell_client:
        _queue(appointment, Kind.VISIT_CANCELLED)


def visit_completed(appointment):
    _drop_queued(appointment)
    _queue(appointment, Kind.REVIEW_REQUEST, send_after=timezone.now() + timedelta(hours=1))


def visit_reversed(appointment):
    """Free the review request too, so finishing the visit again asks for one."""
    appointment.notifications.filter(kind=Kind.REVIEW_REQUEST, sent_at=None).delete()


def time_offered(appointment):
    _queue(appointment, Kind.TIME_OFFERED)


def request_declined(request):
    notification = Notification.objects.create(
        business=request.business, client=request.client, kind=Kind.REQUEST_DECLINED
    )
    _send_soon(notification)


def campaign_started(campaign, client_ids):
    """One message per client. The every-minute job sends them, in polite hours only."""
    kind = Kind.OFFER if campaign.offer_id else Kind.WIN_BACK
    send_after = polite_time(campaign.business)
    Notification.objects.bulk_create(
        Notification(
            business=campaign.business,
            client_id=client_id,
            campaign=campaign,
            kind=kind,
            send_after=send_after,
        )
        for client_id in client_ids
    )


def polite_time(business):
    """Now, or the next 10:00 when it is late. Promotions go out from 10:00 to 21:00 only."""
    local = timezone.now().astimezone(business.zone)
    if POLITE_HOURS[0] <= local.hour < POLITE_HOURS[1]:
        return local
    day = local if local.hour < POLITE_HOURS[0] else local + timedelta(days=1)
    return day.replace(hour=POLITE_HOURS[0], minute=0, second=0, microsecond=0)


def stop_marketing(phone):
    """The client answered STOP. One number sends for every shop, so it stops for all of them."""
    MessagePreference.objects.filter(client__phone=phone).update(
        marketing_allowed=False, updated_at=timezone.now()
    )


def _drop_queued(appointment):
    appointment.notifications.filter(status=Status.QUEUED).update(status=Status.SKIPPED)


def _queue(appointment, kind, *, send_after=None, channel=Channel.PUSH):
    notification, created = Notification.objects.get_or_create(
        appointment=appointment,
        kind=kind,
        channel=channel,
        version=appointment.ticket_version,
        defaults={
            "business_id": appointment.business_id,
            "client_id": appointment.client_id,
            "send_after": send_after or timezone.now(),
        },
    )
    if created and send_after is None:
        _send_soon(notification)
    return notification


def _send_soon(notification):
    from .tasks import send_notification

    def enqueue():
        try:
            send_notification.delay(str(notification.pk))
        except Exception:  # the broker is down; the every-minute job will send it
            logger.exception("Could not queue a message")

    transaction.on_commit(enqueue)


# --- Called by jobs ---------------------------------------------------------------------


def _still_true(notification):
    """Never remind someone about a cancelled visit."""
    appointment = notification.appointment
    if notification.client is None or notification.client.deleted_at:
        return False
    if notification.kind in Notification.MARKETING:
        return _still_wanted(notification)
    if appointment is None:
        return True
    current = notification.version == appointment.ticket_version
    if notification.kind == Kind.VISIT_CANCELLED:
        return appointment.status == "cancelled"
    if notification.kind == Kind.REVIEW_REQUEST:
        return appointment.status == "completed" and not hasattr(appointment, "review")
    if notification.kind == Kind.TIME_OFFERED:
        return appointment.is_held
    upcoming = appointment.start_at > timezone.now() - timedelta(minutes=5)
    return current and upcoming and appointment.status == "confirmed"


def _still_wanted(notification):
    """Consent, the plan, the offer and the client's bookings can all change while it waits."""
    from bookings.models import Appointment
    from growth.offers import is_live

    business, offer = notification.business, notification.campaign.offer
    agreed = MessagePreference.objects.filter(
        business=business, client=notification.client, marketing_allowed=True
    )
    coming = Appointment.objects.filter(
        business=business,
        client=notification.client,
        status__in=["pending", "confirmed", "checked_in", "in_progress"],
        start_at__gt=timezone.now() - timedelta(days=1),
    )
    return (
        agreed.exists()
        and has_access(business)
        and has_feature(business, "offers")
        and (is_live(offer) if offer else not coming.exists())
    )


def send(notification_id):
    # Claim it first. If the process dies while sending, it is never sent twice on this channel.
    with transaction.atomic():
        notification = (
            Notification.objects.select_for_update(skip_locked=True, of=("self",))
            .select_related("business", "client", "appointment__branch", "campaign__offer")
            .filter(pk=notification_id, status=Status.QUEUED, send_after__lte=timezone.now())
            .first()
        )
        if notification is None:
            return
        if not _still_true(notification):
            notification.status = Status.SKIPPED
            notification.save(update_fields=["status", "updated_at"])
            return
        if notification.kind in Notification.MARKETING:
            polite = polite_time(notification.business)
            if polite > timezone.now():
                notification.send_after = polite
                notification.save(update_fields=["send_after", "updated_at"])
                return
        notification.status = Status.SENDING
        notification.attempts += 1
        notification.save(update_fields=["status", "attempts", "updated_at"])
    try:
        if notification.channel == Channel.PUSH:
            _send_push(notification)
        else:
            _send_whatsapp(notification)
    except sender.MessageError as error:
        if error.retry and notification.attempts < MAX_ATTEMPTS:
            notification.status = Status.QUEUED
            notification.send_after = timezone.now() + timedelta(
                seconds=30 * 2**notification.attempts
            )
            notification.error_code = error.code
            notification.save()
        else:
            fail(notification, error.code)


def _send_push(notification):
    client = notification.client
    tokens = list(client.devices.values_list("push_token", flat=True))
    if not tokens:
        raise sender.MessageError("no_device")
    tickets, gone = sender.send_push(
        tokens,
        title=notification.business.name,
        body=content.push_text(notification, client.language),
        data={
            "kind": notification.kind,
            "appointment": str(notification.appointment_id or ""),
            "business": notification.business.slug,
        },
    )
    ClientDevice.objects.filter(push_token__in=gone).delete()
    if not tickets:
        raise sender.MessageError("no_working_device")
    sender.mark_sent(notification, push_ticket_ids=tickets)


def _send_whatsapp(notification):
    client = notification.client
    if not client.phone:
        raise sender.MessageError("no_phone")
    if client.whatsapp_unavailable_at:
        raise sender.MessageError("not_on_whatsapp")
    if (
        notification.kind in Notification.MARKETING
        and messages_left(notification.business) < MARKETING_WEIGHT
    ):
        # Reminders use the same allowance, and they matter more.
        raise sender.MessageError("allowance_used")
    message = content.visit_template(notification, client.language)
    message_id = sender.send_whatsapp(client.phone, message, idempotency_key=notification.pk)
    sender.mark_sent(
        notification, telnyx_message_id=message_id, recipient_hash=phone_hash(client.phone)
    )
    sender.warn_about_daily_people()


def fail(notification, code):
    """This channel is done. Try the next one, if the message has one."""
    notification.status = Status.FAILED
    notification.error_code = code[:60]
    notification.save()
    if notification.channel == Channel.PUSH and notification.kind in content.WHATSAPP_PARAMETERS:
        if notification.campaign_id:
            following, created = Notification.objects.get_or_create(
                campaign=notification.campaign,
                client=notification.client,
                channel=Channel.WHATSAPP,
                defaults={"business": notification.business, "kind": notification.kind},
            )
            if created:
                _send_soon(following)
        else:
            _queue(notification.appointment, notification.kind, channel=Channel.WHATSAPP)


def check_push_delivery():
    """After 10 minutes without delivery, move on to WhatsApp. Also closes interrupted sends."""
    now = timezone.now()
    waiting = Notification.objects.select_related("appointment", "client").filter(
        channel=Channel.PUSH,
        status=Status.SENT,
        sent_at__range=(now - timedelta(days=1), now - PUSH_WAIT),
    )[:200]
    for notification in waiting:
        try:
            receipts = sender.push_receipts(notification.push_ticket_ids)
        except sender.MessageError:
            return  # Expo is down; ask again next time
        if any(receipts.values()):
            notification.status = Status.DELIVERED
            notification.save(update_fields=["status", "updated_at"])
        elif _still_true(notification):
            fail(notification, "push_not_delivered")
        else:
            notification.status = Status.FAILED
            notification.save(update_fields=["status", "updated_at"])
    stuck = Notification.objects.select_related("appointment", "client").filter(
        status=Status.SENDING, updated_at__lt=now - PUSH_WAIT
    )
    for notification in stuck:
        fail(notification, "interrupted")


# --- Delivery updates from Telnyx -------------------------------------------------------


def apply_delivery_update(data):
    """Returns False when we do not know the message yet, so the job can try again."""
    with transaction.atomic():
        notification = (
            Notification.objects.select_for_update(of=("self",))
            .select_related("client", "appointment")
            .filter(telnyx_message_id=data["message_id"])
            .first()
        )
        if notification is None:
            return False
        if data.get("cost"):
            try:
                notification.cost = Decimal(str(data["cost"]))
                notification.cost_currency = data.get("cost_currency") or ""
            except InvalidOperation:
                logger.warning("Telnyx sent a cost we cannot read")
        status = data["status"]
        if status in ("delivered", "read"):
            notification.status = Status.DELIVERED
            notification.save()
        elif status in ("sending_failed", "delivery_failed", "expired"):
            errors = data.get("errors", "")
            if "131026" in errors and notification.client:
                notification.client.whatsapp_unavailable_at = timezone.now()
                notification.client.save(update_fields=["whatsapp_unavailable_at"])
            if "132015" in errors or "132000" in errors:
                logger.error("WhatsApp template %s needs attention: %s", notification.kind, errors)
            fail(notification, errors or status)
        else:
            notification.save()
    return True
