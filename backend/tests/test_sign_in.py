from datetime import timedelta
from unittest.mock import patch

import pytest
from accounts.models import Client, ClientSession, PhoneCode
from bookings.models import Appointment
from django.utils import timezone
from notifications.sender import MessageError
from rest_framework.test import APIClient

from .conftest import at

PHONE = "0500000001"


@pytest.fixture
def codes():
    """Catches the code instead of sending it."""
    sent = []
    with patch("accounts.services.send_sign_in_code", lambda phone, code, lang: sent.append(code)):
        yield sent


@pytest.fixture
def api(db):
    return APIClient()


def first_booking(api, shop, **extra):
    body = {
        "branch": shop.branch.pk,
        "service": shop.service.pk,
        "start_at": at(10),
        "phone": PHONE,
        "name": "Noura Ali",
        **extra,
    }
    return api.post("/v1/me/appointments", body)


def test_first_booking_is_held_then_confirmed_by_the_code(api, shop, codes):
    held = first_booking(api, shop)
    assert held.status_code == 202, held.data
    assert set(held.data) == {"id", "status", "start_at", "hold_expires_at"}
    done = api.post("/v1/auth/otp/verify", {"phone": PHONE, "code": codes[0]})
    assert done.status_code == 200 and done.data["client"]["name"] == "Noura Ali"
    assert Appointment.objects.get().status == "confirmed"
    api.credentials(HTTP_AUTHORIZATION=f"Bearer {done.data['access']}")
    [visit] = api.get("/v1/me/appointments").data["results"]
    assert visit["ticket"]
    # Signed in now, so the next one is confirmed at once.
    body = {"branch": shop.branch.pk, "service": shop.service.pk, "start_at": at(12)}
    assert api.post("/v1/me/appointments", body).status_code == 201


def test_one_hold_per_phone(api, shop, codes):
    first_booking(api, shop)
    assert first_booking(api, shop, start_at=at(12)).status_code == 202
    assert Appointment.objects.filter(status="pending").count() == 1
    assert len(codes) == 1


def test_hold_is_released_when_codes_do_not_work(api, shop):
    with patch("accounts.services.send_sign_in_code", side_effect=MessageError("down")):
        response = first_booking(api, shop)
    assert (response.status_code, response.data["code"]) == (503, "codes_unavailable")
    assert not Appointment.objects.filter(status="pending").exists()


def test_five_wrong_codes_lock_even_the_right_one(api, codes):
    api.post("/v1/auth/otp/request", {"phone": PHONE})
    wrong = "000000" if codes[0] != "000000" else "111111"
    for _ in range(5):
        assert api.post("/v1/auth/otp/verify", {"phone": PHONE, "code": wrong}).status_code == 400
    right = api.post("/v1/auth/otp/verify", {"phone": PHONE, "code": codes[0]})
    assert right.data["code"] == "wrong_code"
    assert Client.objects.count() == 0


def test_code_limits_and_storage(api, codes, settings):
    assert api.post("/v1/auth/otp/request", {"phone": "+12025550123"}).status_code == 400
    assert api.post("/v1/auth/otp/request", {"phone": PHONE}).status_code == 202
    assert codes[0] not in PhoneCode.objects.get().code_hash
    again = api.post("/v1/auth/otp/request", {"phone": PHONE})
    assert again.data["code"] == "code_just_sent" and again.data["fields"]["retry_after"] > 0
    settings.OTP_DAILY_LIMIT = 1
    limited = api.post("/v1/auth/otp/request", {"phone": "0500000002"})
    assert limited.data["code"] == "codes_unavailable"


def test_expired_code(api, codes):
    api.post("/v1/auth/otp/request", {"phone": PHONE})
    PhoneCode.objects.update(expires_at=timezone.now())
    late = api.post("/v1/auth/otp/verify", {"phone": PHONE, "code": codes[0]})
    assert late.data["code"] == "wrong_code"


def test_refresh_rotates_and_reuse_signs_out(api, codes):
    api.post("/v1/auth/otp/request", {"phone": PHONE})
    first = api.post("/v1/auth/otp/verify", {"phone": PHONE, "code": codes[0]}).data["refresh"]
    second = api.post("/v1/auth/refresh", {"refresh": first}).data["refresh"]
    assert second != first
    # The answer was lost on weak internet: the old token still works for a minute.
    third = api.post("/v1/auth/refresh", {"refresh": first})
    assert third.status_code == 200
    ClientSession.objects.update(rotated_at=timezone.now() - timedelta(minutes=5))
    assert api.post("/v1/auth/refresh", {"refresh": first}).status_code == 401
    # Someone else had a copy, so the whole session is closed.
    assert api.post("/v1/auth/refresh", {"refresh": third.data["refresh"]}).status_code == 401
    assert api.post("/v1/auth/refresh", {"refresh": "rubbish"}).status_code == 401


def test_sign_out_everywhere(client_api):
    assert client_api.get("/v1/me").status_code == 200
    client_api.post("/v1/me/sign-out")
    assert client_api.get("/v1/me").status_code == 401
