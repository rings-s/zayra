"""The only code that talks to Telnyx and Expo."""

import logging
from datetime import timedelta
from functools import lru_cache

import httpx
import telnyx
from common.phone import phone_hash
from django.conf import settings
from django.utils import timezone

from .content import whatsapp_template
from .models import Notification

logger = logging.getLogger(__name__)

EXPO_URL = "https://exp.host/--/api/v2/push"


class MessageError(Exception):
    """Sending failed. `retry` means the same channel may work again shortly."""

    def __init__(self, code, *, retry=False):
        super().__init__(code)
        self.code = code
        self.retry = retry


@lru_cache
def telnyx_client():
    return telnyx.Telnyx(
        api_key=settings.TELNYX_API_KEY,
        public_key=settings.TELNYX_PUBLIC_KEY,
        timeout=10,
        max_retries=1,
    )


def send_whatsapp(phone, message, *, idempotency_key):
    """Returns the Telnyx message ID. Never logs the number or the content."""
    if not settings.MESSAGES_LIVE:
        if settings.DEBUG:
            print(f"[WhatsApp, not sent] {phone}: {message}")
        return f"local-{idempotency_key}"
    optional = {}
    if settings.TELNYX_MESSAGING_PROFILE_ID:
        optional["messaging_profile_id"] = settings.TELNYX_MESSAGING_PROFILE_ID
    try:
        response = telnyx_client().messages.whatsapp(
            from_=settings.TELNYX_WHATSAPP_FROM,
            to=phone,
            type="WHATSAPP",
            whatsapp_message=message,
            idempotency_key=str(idempotency_key),
            **optional,
        )
    except (telnyx.RateLimitError, telnyx.APIConnectionError, telnyx.InternalServerError) as error:
        raise MessageError("telnyx_unavailable", retry=True) from error
    except telnyx.APIStatusError as error:
        logger.error("Telnyx refused a message with status %s", error.status_code)
        raise MessageError(f"telnyx_{error.status_code}") from error
    if not response.data or not response.data.id:
        raise MessageError("telnyx_no_id")
    return response.data.id


def send_sign_in_code(phone, code, language):
    """Sent at once, so the app can say when codes do not work. The code itself is not stored."""
    notification = Notification.objects.create(
        kind=Notification.Kind.SIGN_IN_CODE,
        channel=Notification.Channel.WHATSAPP,
        status=Notification.Status.SENDING,
        recipient_hash=phone_hash(phone),
    )
    # Meta's authentication templates take the code in the text and in the "copy code" button.
    message = whatsapp_template("sign_in_code", language, [code], button=code)
    try:
        message_id = send_whatsapp(phone, message, idempotency_key=notification.pk)
    except MessageError as error:
        notification.status = Notification.Status.FAILED
        notification.error_code = error.code
        notification.save()
        raise
    mark_sent(notification, telnyx_message_id=message_id)
    warn_about_daily_people()


def mark_sent(notification, **fields):
    for name, value in fields.items():
        setattr(notification, name, value)
    notification.status = Notification.Status.SENT
    notification.sent_at = timezone.now()
    notification.save()


def warn_about_daily_people():
    """Without Meta verification, WhatsApp reaches about 250 different people a day."""
    people = (
        Notification.objects.filter(
            channel=Notification.Channel.WHATSAPP,
            sent_at__gt=timezone.now() - timedelta(days=1),
        )
        .values("recipient_hash")
        .distinct()
        .count()
    )
    if people >= settings.WHATSAPP_DAILY_PEOPLE_ALERT:
        logger.error("WhatsApp reached %s different people in 24 hours", people)


def _expo(path, payload):
    try:
        response = httpx.post(f"{EXPO_URL}/{path}", json=payload, timeout=10)
        response.raise_for_status()
        return response.json()["data"]
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        raise MessageError(f"expo_{status}", retry=status == 429 or status >= 500) from error
    except (httpx.HTTPError, ValueError, KeyError) as error:
        raise MessageError("expo_unavailable", retry=True) from error


def send_push(tokens, *, title, body, data):
    """Returns (ticket IDs, tokens that no longer work)."""
    if not settings.MESSAGES_LIVE:
        if settings.DEBUG:
            print(f"[Push, not sent] {title}: {body}")
        return [f"local-{number}" for number, _ in enumerate(tokens)], []
    results = _expo(
        "send",
        [
            {"to": token, "title": title, "body": body, "data": data, "sound": "default"}
            for token in tokens
        ],
    )
    tickets, gone = [], []
    for token, result in zip(tokens, results, strict=True):
        if result.get("status") == "ok":
            tickets.append(result["id"])
        elif result.get("details", {}).get("error") == "DeviceNotRegistered":
            gone.append(token)
    return tickets, gone


def push_receipts(ticket_ids):
    """Expo's answer per ticket: True for delivered. Unknown tickets are missing."""
    if not settings.MESSAGES_LIVE:
        return dict.fromkeys(ticket_ids, True)
    receipts = _expo("getReceipts", {"ids": ticket_ids})
    return {ticket: receipt.get("status") == "ok" for ticket, receipt in receipts.items()}
