from datetime import timedelta

import pytest
from bookings.models import Appointment, BookingRequest, WaitlistEntry
from bookings.services import expire_holds, expire_requests
from bookings.tickets import make_ticket
from businesses.models import BusinessClient
from django.utils import timezone
from notifications.models import Notification

from .conftest import (
    app_for,
    at,
    make_client,
    make_visit,
    member,
    signed_in,
    url,
    visit_now,
)


def scan(api, shop, visit, token=None):
    return api.post(
        url(shop, "check-ins"), {"token": token or make_ticket(visit), "branch": shop.branch.pk}
    )


def test_scan_start_complete_review(shop, owner_api, client, client_api):
    visit = visit_now(shop, client)
    review = {"business_rating": 5, "staff_rating": 4, "comment": "Lovely"}
    review_url = f"/v1/me/appointments/{visit.pk}/review"

    checked = scan(owner_api, shop, visit)
    assert checked.status_code == 200, checked.data
    assert (checked.data["status"], checked.data["payment_status"]) == ("checked_in", "unpaid")
    assert scan(owner_api, shop, visit).data["code"] == "already_checked_in"
    assert client_api.post(review_url, review).data["code"] == "visit_not_completed"

    for _ in range(2):  # the second time changes nothing
        done = owner_api.post(url(shop, f"appointments/{visit.pk}/complete"))
        assert done.data["status"] == "completed" and done.data["started_at"]
    assert BusinessClient.objects.get().visits == 1
    assert Appointment.objects.get().payment_status == "unpaid"

    assert client_api.post(review_url, review).status_code == 201
    assert client_api.post(review_url, review).data["code"] == "already_reviewed"
    public = owner_api.get(f"/v1/public/businesses/{shop.business.slug}/reviews").data["results"]
    assert public[0]["client_name"] == "Noura"
    shop.business.refresh_from_db()
    assert (shop.business.avg_rating, shop.business.total_reviews) == (5, 1)


def test_bad_tickets(shop, other_shop, owner_api, client):
    visit = visit_now(shop, client)
    old = make_ticket(visit)
    foreign = visit_now(other_shop, client)
    assert scan(owner_api, shop, visit, "nonsense").data["code"] == "invalid_ticket"
    assert scan(owner_api, shop, foreign).data["code"] == "invalid_ticket"
    Appointment.objects.filter(pk=visit.pk).update(ticket_version=2)
    assert scan(owner_api, shop, visit, old).data["code"] == "ticket_replaced"
    visit.refresh_from_db()
    owner_api.post(url(shop, f"appointments/{visit.pk}/cancel"))
    assert scan(owner_api, shop, visit).data["code"] == "wrong_status"


def test_ticket_for_another_day(shop, owner_api, client):
    visit = make_visit(shop, client, at(12, days=3))
    assert scan(owner_api, shop, visit).data["code"] == "wrong_day"


def test_no_show_and_correction(shop, owner_api, client):
    visit = make_visit(shop, client, at(12))
    path = url(shop, f"appointments/{visit.pk}/no-show")
    assert owner_api.post(path).data["code"] == "too_early"
    visit = visit_now(
        shop, make_client("+966500000002"), start_at=timezone.now() - timedelta(minutes=20)
    )
    listed = owner_api.get(url(shop, f"appointments/{visit.pk}")).data
    assert listed["suggest_no_show"] is True
    owner_api.post(url(shop, f"appointments/{visit.pk}/no-show"))
    known = BusinessClient.objects.get(client=visit.client)
    assert known.no_shows == 1
    fixed = owner_api.post(url(shop, "check-ins"), {"appointment": visit.pk})
    assert fixed.data["status"] == "checked_in" and fixed.data["checked_in_manually"]
    known.refresh_from_db()
    assert known.no_shows == 0


def test_status_cannot_be_written(shop, owner_api, client):
    visit = make_visit(shop, client)
    response = owner_api.patch(url(shop, f"appointments/{visit.pk}"), {"status": "completed"})
    assert response.status_code == 405


def test_client_reschedules_and_old_ticket_dies(shop, client, client_api):
    visit = make_visit(shop, client, at(10, days=3))
    old = make_ticket(visit)
    moved = client_api.post(
        f"/v1/me/appointments/{visit.pk}/reschedule", {"start_at": at(12, days=3)}
    )
    assert moved.status_code == 200, moved.data
    assert moved.data["ticket"] and moved.data["ticket"] != old
    # Overlapping its own old time is fine.
    again = client_api.post(
        f"/v1/me/appointments/{visit.pk}/reschedule", {"start_at": at(12, 30, days=3)}
    )
    assert again.status_code == 200


def test_too_late_to_change_becomes_a_request(shop, client, client_api, owner_api):
    visit = make_visit(shop, client)
    shop.business.change_limit_hours = 168
    shop.business.save()
    late = client_api.post(f"/v1/me/appointments/{visit.pk}/cancel")
    assert late.data["code"] == "too_late_to_change"
    ask = {
        "kind": "move",
        "appointment": visit.pk,
        "wanted_from": at(13),
        "wanted_to": at(15),
    }
    assert client_api.post("/v1/me/requests", ask).status_code == 201
    assert client_api.post("/v1/me/requests", ask).data["code"] == "already_asked"
    visit.refresh_from_db()
    assert (visit.status, visit.start_at) == ("confirmed", at(10))

    [row] = owner_api.get(url(shop, "requests")).data["results"]
    answer = owner_api.post(
        url(shop, f"requests/{row['id']}/accept"), {"visits": [{"start_at": at(14)}]}
    )
    assert answer.data["status"] == "accepted", answer.data
    visit.refresh_from_db()
    assert visit.start_at == at(14)


def test_unanswered_request_leaves_the_visit(shop, client, client_api):
    visit = make_visit(shop, client)
    client_api.post("/v1/me/requests", {"kind": "cancel", "appointment": visit.pk})
    Appointment.objects.filter(pk=visit.pk).update(start_at=timezone.now() - timedelta(minutes=1))
    expire_requests()
    visit.refresh_from_db()
    assert BookingRequest.objects.get().status == "expired"
    assert visit.status == "confirmed"


def test_offered_time_moves_the_visit_when_accepted(shop, client, client_api, owner_api):
    visit = make_visit(shop, client)
    client_api.post(
        "/v1/me/requests",
        {"kind": "move", "appointment": visit.pk, "wanted_from": at(13), "wanted_to": at(15)},
    )
    found = BookingRequest.objects.get()
    offer = owner_api.post(url(shop, f"requests/{found.pk}/offer"), {"start_at": at(16)})
    assert offer.data["status"] == "open", offer.data
    held = offer.data["offered_appointment"]
    assert client_api.post(f"/v1/me/appointments/{held}/confirm").data["status"] == "confirmed"
    visit.refresh_from_db()
    found.refresh_from_db()
    assert (visit.status, found.status) == ("cancelled", "accepted")


def test_group_request_books_everyone_or_nobody(shop, client, client_api, owner_api):
    body = {
        "kind": "group",
        "people": 2,
        "branch": shop.branch.pk,
        "service": shop.service.pk,
        "wanted_from": at(9),
        "wanted_to": at(17),
    }
    assert client_api.post("/v1/me/requests", body).status_code == 201
    path = url(shop, f"requests/{BookingRequest.objects.get().pk}/accept")
    clash = owner_api.post(path, {"visits": [{"start_at": at(9)}, {"start_at": at(9)}]})
    assert clash.data["code"] == "slot_taken"
    assert Appointment.objects.count() == 0
    owner_api.post(path, {"visits": [{"start_at": at(9)}, {"start_at": at(10)}]})
    assert Appointment.objects.filter(status="confirmed").count() == 2


def test_waitlist_offer_is_held_then_released(shop, client, client_api, owner_api):
    other = make_client("+966500000002")
    visit = make_visit(shop, other)
    joined = client_api.post(
        "/v1/me/waitlist",
        {
            "branch": shop.branch.pk,
            "service": shop.service.pk,
            "wanted_from": at(9),
            "wanted_to": at(12),
        },
    )
    assert joined.status_code == 201, joined.data
    owner_api.post(url(shop, f"appointments/{visit.pk}/cancel"))
    [match] = owner_api.get(url(shop, f"appointments/{visit.pk}/waitlist-matches")).data
    offer = owner_api.post(url(shop, f"waitlist/{match['id']}/offer"), {"start_at": at(10)})
    assert offer.data["status"] == "offered", offer.data
    booking = {"branch": shop.branch.pk, "service": shop.service.pk, "start_at": at(10)}
    assert app_for(other).post("/v1/me/appointments", booking).data["code"] == "slot_taken"

    Appointment.objects.filter(status="pending").update(hold_expires_at=timezone.now())
    # Even if the other booking releases the hold first, the client goes back in line.
    assert app_for(other).post("/v1/me/appointments", booking).status_code == 201
    expire_holds()
    assert WaitlistEntry.objects.get().status == "waiting"
    late = client_api.post(f"/v1/me/appointments/{offer.data['offered_appointment']}/confirm")
    assert late.status_code == 409


def test_reception_books_by_phone_and_walk_in(shop, owner_api):
    body = {
        "branch": shop.branch.pk,
        "service": shop.service.pk,
        "start_at": at(10),
        "client_name": "Reem",
        "client_phone": "0501234567",
    }
    first = owner_api.post(url(shop, "appointments"), body, headers={"Idempotency-Key": "a"})
    retry = owner_api.post(url(shop, "appointments"), body, headers={"Idempotency-Key": "a"})
    assert first.status_code == 201, first.data
    assert first.data["id"] == retry.data["id"]
    assert first.data["client"]["phone"] == "+966501234567"
    walk_in = {**body, "start_at": at(12), "client_phone": ""}
    assert owner_api.post(url(shop, "appointments"), walk_in).data["client"]["phone"] is None
    day = {"branch": shop.branch.pk, "date": at(0).date()}
    assert len(owner_api.get(url(shop, "appointments"), day).data["results"]) == 2


def test_each_shop_knows_only_its_own_name_for_a_client(shop, other_shop, owner_api):
    person = make_client(name="")
    make_visit(shop, person, client_name="Noura from work")
    body = {
        "branch": other_shop.branch.pk,
        "service": other_shop.service.pk,
        "start_at": at(12),
        "client_name": "N. Ali",
        "client_phone": person.phone,
    }
    api = signed_in(other_shop.owner)
    assert api.post(url(other_shop, "appointments"), body).data["client"]["name"] == "N. Ali"


def test_front_desk_keeps_working_after_the_plan_ends(shop, owner_api, client, client_api):
    visit = visit_now(shop, client)
    shop.business.subscription.trial_ends_at = timezone.now()
    shop.business.subscription.save()
    assert client_api.get(f"/v1/me/appointments/{visit.pk}").data["ticket"]
    assert scan(owner_api, shop, visit).status_code == 200
    assert owner_api.post(url(shop, f"appointments/{visit.pk}/complete")).status_code == 200
    blocked = owner_api.post(url(shop, "services"), {"name": "New"})
    assert blocked.data["code"] == "subscription_ended"
    assert owner_api.get(url(shop, "appointments")).status_code == 200


def test_staff_see_only_their_visits_and_no_phones(shop, client):
    from .conftest import make_staff

    huda = make_staff(shop, "Huda")
    mine = make_visit(shop, client, staff=huda)
    theirs = make_visit(shop, client, staff=shop.staff)
    api = member(shop, "staff", branch=shop.branch, staff=huda)
    [row] = api.get(url(shop, "appointments")).data["results"]
    assert row["id"] == str(mine.pk)
    assert "phone" not in row["client"]
    assert api.get(url(shop, f"appointments/{theirs.pk}")).status_code == 404
    assert api.get(url(shop, "clients")).status_code == 403
    assert "commission_rate" not in api.get(url(shop, "staff")).data["results"][0]


@pytest.mark.django_db
def test_messages_follow_the_visit(shop, client, client_api):
    visit = make_visit(shop, client, at(10, days=3))
    kinds = Notification.objects.values_list("kind", flat=True)
    assert set(kinds) == {"booking_confirmed", "visit_reminder", "visit_today"}
    client_api.post(f"/v1/me/appointments/{visit.pk}/cancel")
    assert not Notification.objects.filter(status="queued").exists()
