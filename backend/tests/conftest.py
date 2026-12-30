from datetime import datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from accounts.models import Client, Membership, User
from accounts.services import start_session
from accounts.views import make_access_token
from backend.celery import app as celery_app
from bookings.models import Appointment, RoomService, Service, StaffService
from bookings.services import book
from businesses.models import Branch, Room
from businesses.services import create_business
from django.core.cache import cache
from rest_framework.test import APIClient
from staff.models import Staff, StaffSchedule

RIYADH = ZoneInfo("Asia/Riyadh")


@pytest.fixture(autouse=True)
def isolated(settings):
    settings.CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    settings.REQUIRE_OWNER_TWO_STEP = False
    settings.MESSAGES_LIVE = False
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    settings.SECURE_SSL_REDIRECT = False
    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = True
    cache.clear()
    yield
    cache.clear()


def at(hour, minute=0, days=1):
    """A time in Riyadh, tomorrow by default."""
    day = datetime.now(RIYADH).date() + timedelta(days=days)
    return datetime.combine(day, time(hour, minute), tzinfo=RIYADH)


def make_staff(shop, name="Sara", *, start=time(9), end=time(17), buffer=0, services=(), **extra):
    staff = Staff.objects.create(
        business=shop.business, branch=extra.pop("branch", shop.branch), name=name, **extra
    )
    StaffSchedule.objects.bulk_create(
        StaffSchedule(
            business=shop.business,
            staff=staff,
            day_of_week=day,
            start_time=start,
            end_time=end,
            buffer_minutes=buffer,
        )
        for day in range(7)
    )
    for service in services or [shop.service]:
        StaffService.objects.create(business=shop.business, staff=staff, service=service)
    return staff


def make_room(shop, name="Room 1", service=None):
    room = Room.objects.create(business=shop.business, branch=shop.branch, name=name)
    RoomService.objects.create(business=shop.business, room=room, service=service or shop.service)
    return room


def make_shop(name="Lamsa"):
    slug = name.lower()
    owner = User.objects.create_user(f"owner@{slug}.test", "long-pass-123", name="Owner")
    business = create_business(
        owner=owner, name=name, branch={"name": "Olaya"}, category=["hair"], serves=["women"]
    )
    shop = SimpleNamespace(
        owner=owner, business=business, branch=Branch.objects.get(business=business)
    )
    shop.service = Service.objects.create(
        business=business, name="Haircut", duration_minutes=60, price=200
    )
    shop.staff = make_staff(shop, commission_rate=20)
    return shop


@pytest.fixture
def shop(db):
    return make_shop()


@pytest.fixture
def other_shop(db):
    return make_shop("Rival")


def signed_in(user):
    api = APIClient()
    api.force_login(user)
    return api


def make_client(phone="+966500000001", name="Noura Ali"):
    return Client.objects.create(phone=phone, name=name)


def app_for(client):
    session, _ = start_session(client)
    api = APIClient()
    api.credentials(HTTP_AUTHORIZATION=f"Bearer {make_access_token(session)}")
    return api


def member(shop, role, *, branch=None, staff=None):
    user = User.objects.create_user(
        f"{role}{User.objects.count()}@x.test", "long-pass-123", name=role
    )
    Membership.objects.create(user=user, business=shop.business, role=role, branch=branch)
    if staff:
        staff.user = user
        staff.save()
    return signed_in(user)


@pytest.fixture
def owner_api(shop):
    return signed_in(shop.owner)


@pytest.fixture
def client(db):
    return make_client()


@pytest.fixture
def client_api(client):
    return app_for(client)


def make_visit(shop, client, start_at=None, **extra):
    return book(
        branch=shop.branch,
        service=extra.pop("service", shop.service),
        client=client,
        start_at=start_at or at(10),
        source=extra.pop("source", Appointment.Source.APP),
        **extra,
    )


def visit_now(shop, client, **fields):
    """A confirmed visit that starts now, whatever the hour the tests run at."""
    visit = make_visit(shop, client)
    now = datetime.now(RIYADH)
    values = {"start_at": now, "end_at": now + timedelta(hours=1)}
    values["blocked_until"] = values["end_at"]
    Appointment.objects.filter(pk=visit.pk).update(**{**values, **fields})
    visit.refresh_from_db()
    return visit


def url(shop, path):
    return f"/v1/businesses/{shop.business.pk}/{path}"
