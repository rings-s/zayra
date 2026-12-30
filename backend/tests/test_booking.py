from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import patch

import pytest
from bookings.availability import Calendar
from bookings.models import Appointment, Service
from bookings.services import book, expire_holds
from common.exceptions import DomainError
from django.db import IntegrityError, connection, transaction
from staff.models import StaffSchedule, TimeOff

from .conftest import RIYADH, at, make_client, make_room, make_shop, make_staff, make_visit


def run_together(jobs):
    def run(job):
        try:
            return job()
        except DomainError as error:
            return error.code
        finally:
            connection.close()

    with ThreadPoolExecutor(len(jobs)) as pool:
        return list(pool.map(run, jobs))


def starts(shop, day=None, **kwargs):
    calendar = Calendar(shop.branch, shop.service, day or at(0).date(), **kwargs)
    return [start.astimezone(shop.branch.zone).strftime("%H:%M") for start in calendar.slots()]


@pytest.mark.django_db(transaction=True)
def test_fifty_people_one_slot():
    shop = make_shop()
    clients = [make_client(f"+9665000001{n:02}") for n in range(50)]
    results = run_together([lambda c=c: make_visit(shop, c) for c in clients])
    assert results.count("slot_taken") == 49
    assert Appointment.objects.count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("rooms", "booked"), [(1, 1), (2, 2)])
def test_two_therapists_share_rooms(rooms, booked):
    shop = make_shop()
    Service.objects.update(needs_room=True)
    shop.service.refresh_from_db()
    team = [shop.staff, make_staff(shop, "Huda")]
    for n in range(rooms):
        make_room(shop, f"Room {n}")
    clients = [make_client(f"+96650000020{n}") for n in range(2)]
    run_together(
        [lambda c=c, s=s: make_visit(shop, c, staff=s) for c, s in zip(clients, team, strict=True)]
    )
    visits = Appointment.objects.all()
    assert len(visits) == booked
    assert len({visit.room_id for visit in visits}) == booked


@pytest.mark.django_db(transaction=True)
def test_any_staff_race_fills_everyone_without_deadlock():
    shop = make_shop()
    for name in ("Huda", "Mona", "Reem"):
        make_staff(shop, name)
    clients = [make_client(f"+9665000003{n:02}") for n in range(20)]
    results = run_together([lambda c=c: make_visit(shop, c) for c in clients])
    assert results.count("slot_taken") == 16
    assert Appointment.objects.values("staff").distinct().count() == 4


def test_database_refuses_overlap_even_without_our_checks(shop, client):
    visit = make_visit(shop, client)
    visit.pk, visit.idempotency_key, visit._state.adding = None, None, True
    visit.id = make_client("+966500000009").pk
    visit.start_at += timedelta(minutes=30)
    visit.end_at += timedelta(minutes=30)
    visit.blocked_until += timedelta(minutes=30)
    with pytest.raises(IntegrityError, match="no_staff_overlap"), transaction.atomic():
        visit.save()


def test_buffer_counts_before_next_visit_and_shift_end(shop, client):
    StaffSchedule.objects.update(buffer_minutes=15)
    make_visit(shop, client, at(12))
    free = starts(shop)
    assert "10:45" in free and "11:00" not in free  # 11:00 + 60 + 15 runs into 12:00
    assert "13:00" not in free and "13:15" in free
    assert free[-1] == "15:45"  # and not 16:00


def test_split_shift_and_time_off(shop):
    StaffSchedule.objects.update(end_time=time(12))
    for day in range(7):
        StaffSchedule.objects.create(
            business=shop.business,
            staff=shop.staff,
            day_of_week=day,
            start_time=time(16),
            end_time=time(18),
        )
    TimeOff.objects.create(business=shop.business, staff=shop.staff, start_at=at(9), end_at=at(10))
    assert starts(shop) == [
        *("10:00", "10:15", "10:30", "10:45", "11:00"),
        *("16:00", "16:15", "16:30", "16:45", "17:00"),
    ]


def test_shift_past_midnight_belongs_to_both_days(shop, client):
    StaffSchedule.objects.update(start_time=time(22), end_time=time(1))
    assert starts(shop) == [
        "00:00",
        "22:00",
        "22:15",
        "22:30",
        "22:45",
        "23:00",
        "23:15",
        "23:30",
        "23:45",
    ]
    visit = make_visit(shop, client, at(0))
    assert visit.status == "confirmed"


@pytest.mark.parametrize(("day", "first_utc"), [(date(2027, 3, 27), 8), (date(2027, 3, 29), 7)])
def test_clock_change_keeps_local_hours(shop, day, first_utc):
    shop.branch.timezone = "Europe/Paris"  # clocks move on 28 March 2027
    shop.branch.save()
    with patch("django.utils.timezone.now", return_value=datetime(2027, 3, 20, tzinfo=UTC)):
        slots = list(Calendar(shop.branch, shop.service, day).slots())
    assert slots[0] == datetime(day.year, day.month, day.day, first_utc, tzinfo=UTC)


def test_any_staff_picks_least_busy(shop, client):
    huda = make_staff(shop, "Huda")
    make_visit(shop, client, at(9), staff=shop.staff)
    assert make_visit(shop, make_client("+966500000002"), at(14)).staff == huda


def test_price_and_commission_are_copied(shop, client):
    visit = make_visit(shop, client)
    shop.service.price = 999
    shop.service.save()
    shop.staff.commission_rate = 50
    shop.staff.save()
    visit.refresh_from_db()
    assert (visit.price, visit.commission_rate) == (200, 20)


def test_slot_taken_offers_nearest_times(shop, client):
    make_visit(shop, client, at(10))
    with pytest.raises(DomainError) as error:
        make_visit(shop, make_client("+966500000002"), at(10))
    assert error.value.code == "slot_taken"
    assert error.value.fields["nearest"][:2] == [at(9), at(11)]


def test_app_bookings_stay_on_the_quarter_hour(shop, client):
    with pytest.raises(DomainError):
        make_visit(shop, client, at(10, 7))
    assert make_visit(shop, client, at(10, 7), source="reception")


def test_retry_with_same_key_books_once(shop, client):
    first = make_visit(shop, client, idempotency_key="client:x:1")
    assert make_visit(shop, client, idempotency_key="client:x:1") == first
    assert Appointment.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_simultaneous_retry_books_once():
    shop, person = make_shop(), make_client()
    results = run_together([lambda: make_visit(shop, person, idempotency_key="k")] * 5)
    assert len({visit.pk for visit in results}) == 1


def test_expired_hold_frees_the_slot(shop, client):
    held = make_visit(shop, client, hold_for=timedelta(minutes=5))
    with pytest.raises(DomainError):
        make_visit(shop, make_client("+966500000002"))
    Appointment.objects.filter(pk=held.pk).update(hold_expires_at=at(0, days=-1))
    assert make_visit(shop, make_client("+966500000003")).status == "confirmed"
    held.refresh_from_db()
    assert held.status == "cancelled"
    assert expire_holds() == 0


def test_ended_plan_takes_no_bookings(shop, client):
    shop.business.subscription.trial_ends_at = at(0, days=-1)
    shop.business.subscription.save()
    with pytest.raises(DomainError) as error:
        book(branch=shop.branch, service=shop.service, client=client, start_at=at(10), source="app")
    assert error.value.code == "not_taking_bookings"


def test_riyadh_is_the_default_zone(shop):
    assert shop.branch.zone == RIYADH
