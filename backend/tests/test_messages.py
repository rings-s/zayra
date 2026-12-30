import base64
import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from bookings import services as bookings
from django.utils import timezone
from nacl.signing import SigningKey
from notifications import sender
from notifications.models import ClientDevice, MessagePreference, Notification, TelnyxEvent
from notifications.services import check_push_delivery, send
from notifications.tasks import send_due
from rest_framework.test import APIClient

from .conftest import at, make_visit


@pytest.fixture
def telnyx(settings):
    settings.MESSAGES_LIVE = True
    settings.TELNYX_WHATSAPP_FROM = "+15550001111"
    api = MagicMock()
    api.messages.whatsapp.return_value.data.id = "msg_1"
    with patch("notifications.sender.telnyx_client", return_value=api):
        yield api.messages.whatsapp


@pytest.fixture
def phone(client):
    return ClientDevice.objects.create(
        client=client, push_token="ExponentPushToken[a]", platform="ios"
    )


def row(kind="booking_confirmed", channel="push"):
    return Notification.objects.get(kind=kind, channel=channel)


def test_no_push_goes_to_whatsapp_once(shop, client, telnyx):
    visit = make_visit(shop, client)
    send(row().pk)
    assert row().error_code == "no_device"
    whatsapp = row(channel="whatsapp")
    send(whatsapp.pk)
    send(whatsapp.pk)
    assert telnyx.call_count == 1
    sent = telnyx.call_args.kwargs
    template = sent["whatsapp_message"]["template"]
    assert (sent["to"], template["name"]) == (client.phone, "booking_confirmed")
    assert template["language"] == {"code": "ar"}
    assert template["components"][0]["parameters"][0]["text"] == "Lamsa"
    assert template["components"][1]["parameters"][0]["text"] == str(visit.pk)
    assert row(channel="whatsapp").telnyx_message_id == "msg_1"


def test_push_first_and_dead_devices_removed(shop, client, phone, telnyx):
    make_visit(shop, client)
    ClientDevice.objects.create(client=client, push_token="ExponentPushToken[b]", platform="ios")
    answer = [
        {"status": "ok", "id": "t1"},
        {"status": "error", "details": {"error": "DeviceNotRegistered"}},
    ]
    with patch("notifications.sender._expo", return_value=answer):
        send(row().pk)
    assert row().status == "sent" and not telnyx.called
    assert client.devices.count() == 1

    Notification.objects.filter(status="sent").update(
        sent_at=timezone.now() - timedelta(minutes=11)
    )
    with patch("notifications.sender._expo", return_value={"t1": {"status": "error"}}):
        check_push_delivery()
    assert row(channel="whatsapp").status == "queued"


def test_cancelled_visit_is_never_reminded(shop, client, telnyx):
    visit = make_visit(shop, client, at(10, days=3))
    reminder = row("visit_reminder")
    bookings.cancel(visit)
    # Even if the row was somehow still waiting, the last check stops it.
    Notification.objects.filter(pk=reminder.pk).update(status="queued", send_after=timezone.now())
    send(reminder.pk)
    reminder.refresh_from_db()
    assert reminder.status == "skipped"
    assert row("visit_cancelled").status == "queued"


def test_moved_visit_gets_new_reminders(shop, client):
    visit = make_visit(shop, client, at(10, days=3))
    bookings.reschedule(visit, start_at=at(12, days=4))
    reminders = Notification.objects.filter(kind="visit_reminder").order_by("version")
    assert [(r.version, r.status) for r in reminders] == [(1, "skipped"), (2, "queued")]
    assert reminders[1].send_after == at(12, days=3)
    assert row("visit_changed").status == "queued"


def test_busy_telnyx_is_retried_later(shop, client, telnyx):
    make_visit(shop, client)
    send(row().pk)
    with patch(
        "notifications.services.sender.send_whatsapp",
        side_effect=sender.MessageError("telnyx_unavailable", retry=True),
    ):
        send(row(channel="whatsapp").pk)
    waiting = row(channel="whatsapp")
    assert waiting.status == "queued" and waiting.send_after > timezone.now()


def test_minute_job_sends_what_is_due(shop, client, telnyx):
    make_visit(shop, client)
    send_due()
    send_due()
    assert telnyx.call_count == 1


def webhook(capture, key, status="delivered", event_id="ev_1", errors=(), signer=None):
    body = json.dumps(
        {
            "data": {
                "id": event_id,
                "event_type": "message.finalized",
                "payload": {
                    "id": "msg_1",
                    "to": [{"phone_number": "+966500000001", "status": status}],
                    "cost": {"amount": "0.0150", "currency": "USD"},
                    "errors": list(errors),
                },
            }
        }
    )
    stamp = str(int(timezone.now().timestamp()))
    signature = (signer or key).sign(f"{stamp}|{body}".encode()).signature
    with capture(execute=True):
        return APIClient().post(
            "/v1/webhooks/telnyx",
            body,
            content_type="application/json",
            headers={
                "telnyx-signature-ed25519": base64.b64encode(signature).decode(),
                "telnyx-timestamp": stamp,
            },
        )


@pytest.fixture
def key(settings):
    key = SigningKey.generate()
    settings.TELNYX_PUBLIC_KEY = base64.b64encode(bytes(key.verify_key)).decode()
    settings.TELNYX_API_KEY = "test"
    sender.telnyx_client.cache_clear()
    yield key
    sender.telnyx_client.cache_clear()


@pytest.fixture
def sent(shop, client):
    return Notification.objects.create(
        client=client,
        business=shop.business,
        appointment=make_visit(shop, client),
        kind="booking_confirmed",
        channel="whatsapp",
        status="sent",
        telnyx_message_id="msg_1",
        sent_at=timezone.now(),
    )


def test_delivery_update_once(sent, key, django_capture_on_commit_callbacks):
    for _ in range(2):
        assert webhook(django_capture_on_commit_callbacks, key).status_code == 202
    sent.refresh_from_db()
    assert sent.status == "delivered" and float(sent.cost) == 0.015
    assert TelnyxEvent.objects.count() == 1
    assert "966500000001" not in json.dumps(TelnyxEvent.objects.get().data)


def test_forged_update_is_refused(sent, key, django_capture_on_commit_callbacks):
    forged = webhook(django_capture_on_commit_callbacks, key, signer=SigningKey.generate())
    assert forged.status_code == 403 and TelnyxEvent.objects.count() == 0


def test_number_without_whatsapp_is_remembered(
    sent, client, key, django_capture_on_commit_callbacks
):
    webhook(
        django_capture_on_commit_callbacks,
        key,
        status="delivery_failed",
        errors=[{"code": "40008", "title": "Meta error", "detail": "131026 undeliverable"}],
    )
    sent.refresh_from_db()
    client.refresh_from_db()
    assert sent.status == "failed" and client.whatsapp_unavailable_at


def test_real_telnyx_call_has_the_right_shape(settings, key):
    """Runs the real SDK against a fake network, so a renamed argument fails here."""
    import httpx
    import telnyx as sdk

    settings.MESSAGES_LIVE = True
    settings.TELNYX_WHATSAPP_FROM = "+15550001111"
    seen = {}

    def answer(request):
        seen.update(path=request.url.path, body=json.loads(request.content))
        return httpx.Response(200, json={"data": {"id": "msg_9"}})

    fake = sdk.Telnyx(
        api_key="test", http_client=httpx.Client(transport=httpx.MockTransport(answer))
    )
    with patch("notifications.sender.telnyx_client", return_value=fake):
        message = sender.whatsapp_template("sign_in_code", "ar", ["123456"], button="123456")
        assert sender.send_whatsapp("+966500000001", message, idempotency_key="k") == "msg_9"
    assert seen["path"].endswith("/messages/whatsapp")
    assert seen["body"]["from"] == "+15550001111"
    assert seen["body"]["whatsapp_message"]["template"]["name"] == "sign_in_code"


@pytest.mark.parametrize(
    ("text", "still_agrees"),
    [("STOP", False), (" stop. ", False), ("إيقاف", False), ("When do you stop work?", True)],
)
def test_stop_on_whatsapp(shop, client, key, text, still_agrees):
    preference = MessagePreference.objects.create(
        business=shop.business, client=client, marketing_allowed=True
    )
    body = json.dumps(
        {
            "data": {
                "id": "evt_in",
                "event_type": "message.received",
                "payload": {
                    "id": "msg_in",
                    "from": {"phone_number": client.phone},
                    "body": {"type": "text", "text": {"body": text}},
                },
            }
        }
    )
    stamp = str(int(timezone.now().timestamp()))
    signature = key.sign(f"{stamp}|{body}".encode()).signature
    answer = APIClient().post(
        "/v1/webhooks/telnyx",
        body,
        content_type="application/json",
        headers={
            "telnyx-signature-ed25519": base64.b64encode(signature).decode(),
            "telnyx-timestamp": stamp,
        },
    )
    preference.refresh_from_db()
    assert answer.status_code == 202 and preference.marketing_allowed == still_agrees
    assert not TelnyxEvent.objects.exists()
