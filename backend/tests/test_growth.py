"""Phase 3: stamps, offers, win-backs, friends, attendance and staff numbers."""

from datetime import timedelta
from decimal import Decimal
from itertools import count

import pytest
from billing.models import Subscription
from billing.notices import messages_used
from bookings.models import Appointment, Service, StaffService
from bookings.services import book, cancel, complete_visit, mark_no_show
from businesses.models import BusinessClient
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from finance.models import LedgerEntry
from growth.models import Campaign, LoyaltyProgram, LoyaltyStamp, Offer, Referral
from growth.retention import come_back
from growth.tasks import send_win_backs
from notifications.models import ClientDevice, MessagePreference, Notification
from notifications.services import polite_time
from notifications.tasks import send_due

from .conftest import (
    RIYADH,
    app_for,
    at,
    make_client,
    make_staff,
    make_visit,
    member,
    signed_in,
    url,
    visit_now,
)


def on_plan(shop, plan):
    Subscription.objects.filter(business=shop.business).update(plan=plan)


def past_visit(shop, client, days, *, staff=None, status="completed", **fields):
    """A visit some days ago, with the shop's counts kept in step."""
    visit = make_visit(shop, client, **({"staff": staff} if staff else {}))
    start = timezone.now() - timedelta(days=days)
    values = {
        "start_at": start,
        "end_at": start + timedelta(minutes=60),
        "blocked_until": start + timedelta(minutes=60),
        "status": status,
    }
    if status == "completed":
        values.update(checked_in_at=start, started_at=start, completed_at=values["end_at"])
    Appointment.objects.filter(pk=visit.pk).update(**{**values, **fields})
    visit.refresh_from_db()
    known = BusinessClient.objects.get(business=shop.business, client=client)
    if status == "completed":
        known.visits += 1
        known.last_visit_at = max(filter(None, [known.last_visit_at, visit.completed_at]))
    if status == "no_show":
        known.no_shows += 1
    known.save()
    return visit


DAYS_AGO = count(1)


def finish(shop, client):
    visit = visit_now(shop, client, status="checked_in", checked_in_at=timezone.now())
    visit = complete_visit(visit)
    # Out of the way, so the next visit can also be "now".
    away = timedelta(days=next(DAYS_AGO))
    times = {name: getattr(visit, name) - away for name in ("start_at", "end_at", "blocked_until")}
    Appointment.objects.filter(pk=visit.pk).update(**times)
    visit.refresh_from_db()
    return visit


@pytest.fixture
def program(shop):
    return LoyaltyProgram.objects.create(
        business=shop.business, visits_needed=2, reward_service=shop.service
    )


def stamps(client):
    return LoyaltyStamp.objects.filter(
        client=client, is_void=False, ended_at=None, redemption=None
    ).count()


def agree(shop, client):
    MessagePreference.objects.create(business=shop.business, client=client, marketing_allowed=True)


# --- Stamps and rewards (CLIENT-10) -----------------------------------------------------


def test_only_a_finished_visit_earns_one_stamp(shop, client, program):
    visit = visit_now(shop, client, status="checked_in", checked_in_at=timezone.now())
    assert stamps(client) == 0
    complete_visit(visit)
    complete_visit(visit)
    assert stamps(client) == 1


def test_reversing_takes_the_stamp_and_finishing_again_returns_the_same_one(
    shop, client, program, owner_api
):
    visit = finish(shop, client)
    path = url(shop, f"appointments/{visit.pk}")
    assert owner_api.post(f"{path}/reverse", {"reason": "Wrong visit"}).status_code == 200
    assert stamps(client) == 0
    assert owner_api.post(f"{path}/complete").status_code == 200
    assert stamps(client) == 1 and LoyaltyStamp.objects.count() == 1


def test_free_visit_pays_staff_but_earns_no_income_and_no_stamp(shop, client, client_api, program):
    for _ in range(2):
        finish(shop, client)
    answer = client_api.post(
        "/v1/me/appointments",
        {
            "branch": shop.branch.pk,
            "service": shop.service.pk,
            "start_at": at(12).isoformat(),
            "use_reward": True,
        },
    )
    assert answer.status_code == 201, answer.data
    assert answer.data["price"] == "0.00" and answer.data["full_price"] == "200.00"
    assert answer.data["is_reward"] and answer.data["payment_status"] == "paid"
    assert stamps(client) == 0
    visit = Appointment.objects.get(pk=answer.data["id"])
    Appointment.objects.filter(pk=visit.pk).update(
        status="checked_in", checked_in_at=timezone.now()
    )
    complete_visit(visit)
    assert stamps(client) == 0
    commission = LedgerEntry.objects.get(appointment=visit)
    assert commission.type == "commission" and commission.amount == 40


def test_reward_needs_enough_stamps_and_the_right_service(shop, client, program, owner_api):
    finish(shop, client)
    visit = make_visit(shop, client, at(14))
    path = url(shop, f"appointments/{visit.pk}/reward")
    refused = owner_api.post(path, {"use": True})
    assert refused.status_code == 409 and refused.data["code"] == "not_enough_stamps"
    finish(shop, client)
    color = Service.objects.create(
        business=shop.business, name="Color", duration_minutes=60, price=350
    )
    program.reward_service = color
    program.save()
    assert owner_api.post(path, {"use": True}).data["code"] == "not_the_reward"
    visit.refresh_from_db()
    assert visit.price == 200 and stamps(client) == 2


def test_reward_waits_until_a_payment_is_returned(shop, client, program, owner_api):
    for _ in range(2):
        finish(shop, client)
    visit = make_visit(shop, client)
    owner_api.post(
        url(shop, f"appointments/{visit.pk}/payments"), {"method": "cash", "amount": "50"}
    )
    refused = owner_api.post(url(shop, f"appointments/{visit.pk}/reward"), {"use": True})
    assert refused.data["code"] == "already_paid"


@pytest.mark.parametrize("how", ["cancel", "no_show", "undo"])
def test_stamps_come_back_when_the_free_visit_does_not_happen(
    shop, client, program, owner_api, how
):
    for _ in range(2):
        finish(shop, client)
    visit = visit_now(shop, client)
    path = url(shop, f"appointments/{visit.pk}/reward")
    assert owner_api.post(path, {"use": True}).data["is_reward"]
    assert stamps(client) == 0
    if how == "cancel":
        cancel(visit)
    elif how == "no_show":
        Appointment.objects.filter(pk=visit.pk).update(
            start_at=timezone.now() - timedelta(minutes=20)
        )
        mark_no_show(visit)
    else:
        assert owner_api.post(path, {"use": False}).data["price"] == "200.00"
    visit.refresh_from_db()
    assert stamps(client) == 2 and visit.price == 200 and not visit.is_reward


def test_two_taps_cannot_spend_the_same_stamps(shop, client, program):
    for _ in range(2):
        finish(shop, client)
    book(
        branch=shop.branch,
        service=shop.service,
        client=client,
        start_at=at(10),
        source="app",
        use_reward=True,
    )
    with pytest.raises(Exception, match="0 of 2"):
        book(
            branch=shop.branch,
            service=shop.service,
            client=client,
            start_at=at(12),
            source="app",
            use_reward=True,
        )
    # The refused booking left nothing behind.
    assert not Appointment.objects.filter(start_at=at(12)).exists()


@pytest.mark.django_db(transaction=True)
def test_the_same_reward_used_twice_at_once(shop, client, program):
    from .test_booking import run_together

    for _ in range(2):
        finish(shop, client)
    make_staff(shop, "Lina")

    def use(hour):
        def run():
            return book(
                branch=shop.branch,
                service=shop.service,
                client=client,
                start_at=at(hour),
                source="app",
                use_reward=True,
            )

        return run

    run_together([use(10), use(12)])
    assert Appointment.objects.filter(is_reward=True).count() == 1


def test_old_stamps_end_and_do_not_return_with_a_new_visit(shop, client, client_api, program):
    finish(shop, client)
    long_ago = timezone.now() - timedelta(days=400)
    BusinessClient.objects.filter(client=client).update(last_visit_at=long_ago)
    assert client_api.get("/v1/me/loyalty").data[0]["stamps"] == 0
    finish(shop, client)
    assert client_api.get("/v1/me/loyalty").data[0]["stamps"] == 1


def test_smaller_plan_hides_the_card_and_keeps_the_stamps(
    shop, client, client_api, program, owner_api
):
    finish(shop, client)
    on_plan(shop, "starter")
    assert client_api.get("/v1/me/loyalty").data == []
    finish(shop, client)
    path = url(shop, "loyalty-program")
    refused = owner_api.put(path, {"visits_needed": 5, "reward_service": shop.service.pk})
    assert refused.data["code"] == "plan_feature"
    on_plan(shop, "pro")
    assert client_api.get("/v1/me/loyalty").data[0]["stamps"] == 1


def test_owner_sets_the_card_and_sees_what_it_does(shop, client, owner_api):
    path = url(shop, "loyalty-program")
    assert owner_api.get(path).status_code == 404
    body = {"visits_needed": 2, "reward_service": shop.service.pk}
    assert owner_api.put(path, body).status_code == 200
    assert owner_api.put(path, {**body, "visits_needed": 3}).data["visits_needed"] == 3
    assert LoyaltyProgram.objects.count() == 1
    for _ in range(2):
        finish(shop, client)
    found = owner_api.get(f"{path}/summary").data
    assert (found["collecting"], found["one_visit_away"], found["rewards_ready"]) == (1, 1, 0)
    assert found["nearest"][0]["stamps"] == 2
    owner_api.put(path, body)
    visit = visit_now(shop, client)
    owner_api.post(url(shop, f"appointments/{visit.pk}/reward"), {"use": True})
    Appointment.objects.filter(pk=visit.pk).update(status="checked_in")
    complete_visit(visit)
    found = owner_api.get(f"{path}/summary").data
    assert (found["rewards_used"], found["worth"], found["cost"]) == (1, "200.00", "40.00")
    assert member(shop, "receptionist").get(path).status_code == 200
    assert member(shop, "receptionist").get(f"{path}/summary").status_code == 403


# --- Friends (GROW-2) -------------------------------------------------------------------


@pytest.fixture
def shared(shop, client, client_api, program):
    program.friend_stamp = True
    program.save()
    early = client_api.post("/v1/me/share-link", {"business": shop.business.pk})
    assert early.data["code"] == "visit_first"
    finish(shop, client)
    answer = client_api.post("/v1/me/share-link", {"business": shop.business.pk})
    assert answer.data["link"].endswith(f"/{shop.business.slug}?from={answer.data['code']}")
    return answer.data["code"]


def book_with(shop, api, code, hour=12, **extra):
    return api.post(
        "/v1/me/appointments",
        {
            "branch": shop.branch.pk,
            "service": shop.service.pk,
            "start_at": at(hour).isoformat(),
            "referral": code,
            **extra,
        },
    )


def test_friend_counts_once_after_their_first_finished_visit(shop, client, shared):
    friend = make_client("+966500000002", "Huda")
    assert book_with(shop, app_for(friend), shared.lower()).status_code == 201
    assert Referral.objects.get().appointment is None and stamps(client) == 1
    finish(shop, friend)
    assert stamps(client) == 2 and stamps(friend) == 1
    finish(shop, friend)
    assert stamps(client) == 2 and stamps(friend) == 2


@pytest.mark.parametrize("code", ["own", "NOPE1234"])
def test_bad_codes_never_stop_a_booking(shop, client, client_api, shared, code):
    new = make_client("+966500000003")
    api = client_api if code == "own" else app_for(new)
    answer = book_with(shop, api, shared if code == "own" else code)
    assert answer.status_code == 201 and not Referral.objects.exists()


def test_a_known_client_is_not_a_new_friend(shop, shared):
    known = make_client("+966500000004")
    finish(shop, known)
    book_with(shop, app_for(known), shared)
    assert not Referral.objects.exists()


# --- Offers (GROW-3) --------------------------------------------------------------------


def make_offer(shop, **extra):
    today = timezone.now().astimezone(RIYADH).date()
    values = {
        "name": "Quiet mornings",
        "percent": 10,
        "days": list(range(7)),
        "from_time": "09:00",
        "to_time": "12:00",
        "start_on": today,
        "end_on": today + timedelta(days=14),
        **extra,
    }
    offer = Offer.objects.create(business=shop.business, **values)
    offer.services.set([shop.service])
    offer.refresh_from_db()
    return offer


def test_the_offer_price_shows_before_booking_and_is_kept(shop, client_api, owner_api):
    offer = make_offer(shop)
    make_offer(shop, name="Smaller", percent=5)
    day = f"{at(10):%Y-%m-%d}"
    slots = client_api.get(
        f"/v1/public/branches/{shop.branch.pk}/availability",
        {"service": shop.service.pk, "date": day},
    ).data
    prices = {parse_datetime(slot["start_at"]): slot["price"] for slot in slots}
    assert prices[at(10)] == "180.00" and prices[at(12)] == "200.00"
    assert {slot["full_price"] for slot in slots} == {"200.00"}
    booked = book_with(shop, client_api, "", hour=10, expected_price="180.00")
    assert booked.data["price"] == "180.00" and booked.data["full_price"] == "200.00"
    assert owner_api.post(url(shop, f"offers/{offer.pk}/stop")).data["status"] == "ended"
    visit = Appointment.objects.get(pk=booked.data["id"])
    assert visit.price == 180 and visit.offer == offer
    changed = book_with(shop, client_api, "", hour=11, expected_price="180.00")
    assert changed.data["code"] == "price_changed"


@pytest.mark.parametrize(
    "extra",
    [{"from_time": "13:00", "to_time": "15:00"}, {"days": []}, {"stopped_at": at(1, days=0)}],
)
def test_other_times_pay_the_full_price(shop, client, extra):
    make_offer(shop, **extra)
    assert make_visit(shop, client).price == 200


def test_offer_edges(shop, client):
    make_offer(shop, to_time="10:00")
    assert make_visit(shop, client, at(9)).price == 180
    assert make_visit(shop, client, at(10)).price == 200


def test_starter_has_no_offers(shop, client, client_api):
    make_offer(shop)
    on_plan(shop, "starter")
    assert make_visit(shop, client).price == 200
    assert client_api.get(f"/v1/public/businesses/{shop.business.slug}/offers").data == []


def test_client_who_moves_to_a_busy_hour_pays_the_full_price(shop, client, client_api, owner_api):
    make_offer(shop)
    path = f"/v1/me/appointments/{make_visit(shop, client).pk}/reschedule"
    assert client_api.post(path, {"start_at": at(11).isoformat()}).data["price"] == "180.00"
    assert client_api.post(path, {"start_at": at(14).isoformat()}).data["price"] == "200.00"
    # When the shop moves someone, it keeps its word.
    other = make_visit(shop, make_client("+966500000005"), at(9))
    moved = owner_api.post(
        url(shop, f"appointments/{other.pk}/reschedule"), {"start_at": at(15).isoformat()}
    )
    assert moved.data["price"] == "180.00"


def test_commission_and_income_use_the_offer_price(shop, client, owner_api):
    make_offer(shop, from_time=None, to_time=None)
    visit = finish(shop, client)
    commission = LedgerEntry.objects.get(appointment=visit)
    assert commission.amount == 36
    path = url(shop, f"appointments/{visit.pk}/payments")
    assert owner_api.post(path, {"method": "card", "amount": "200"}).data["code"] == "too_much"
    assert owner_api.post(path, {"method": "card", "amount": "180"}).status_code == 201
    [offer] = owner_api.get(url(shop, "offers")).data["results"]
    assert offer["results"] == {"booked": 1, "came": 1, "sales": "180.00", "kept": "144.00"}


def test_create_offer_rules(shop, other_shop, owner_api):
    today = timezone.now().astimezone(RIYADH).date()
    body = {
        "name": "Mornings",
        "percent": 10,
        "services": [str(shop.service.pk)],
        "days": [0, 0, 1],
        "start_on": str(today),
        "end_on": str(today + timedelta(days=30)),
    }
    path = url(shop, "offers")
    made = owner_api.post(path, body, format="json")
    assert made.status_code == 201 and made.data["days"] == [0, 1]
    assert made.data["status"] == "running"
    for wrong in (
        {"services": [str(other_shop.service.pk)]},
        {"services": []},
        {"percent": 95},
        {"days": [7]},
        {"end_on": str(today - timedelta(days=1))},
        {"end_on": str(today + timedelta(days=200))},
        {"from_time": "10:00"},
        {"from_time": "12:00", "to_time": "10:00"},
    ):
        assert owner_api.post(path, {**body, **wrong}, format="json").status_code == 400, wrong
    assert member(shop, "receptionist").post(path, body, format="json").status_code == 403


def test_owner_hears_when_an_offer_loses_money(shop, owner_api):
    path = url(shop, "offers/check")
    body = {"services": [str(shop.service.pk)], "percent": 10}
    [row] = owner_api.post(path, body, format="json").data
    assert (row["offer_price"], row["kept"], row["kept_with_offer"]) == (
        "180.00",
        "160.00",
        "144.00",
    )
    assert not row["loses_money"]
    shop.staff.commission_rate = 100
    shop.staff.save()
    [row] = owner_api.post(path, body, format="json").data
    assert row["loses_money"]
    # A manager who may not see money may not learn it here either.
    assert member(shop, "manager").post(path, body, format="json").status_code == 403


def test_quiet_hours_need_history_and_skip_running_offers(shop, client, owner_api):
    path = url(shop, "offers/quiet-hours")
    assert owner_api.get(path).data == []
    type(shop.staff).objects.update(created_at=timezone.now() - timedelta(days=90))
    past_visit(shop, client, 7)
    ideas = owner_api.get(path).data
    assert len(ideas) == 3 and all(idea["booked_percent"] < 40 for idea in ideas)
    assert {idea["part"] for idea in ideas} <= {"morning", "afternoon"}  # open 09:00 to 17:00
    make_offer(shop)
    assert owner_api.get(path).data == []


# --- Win-backs and messages (GROW-2, GROW-6) --------------------------------------------


@pytest.fixture
def noon(monkeypatch):
    """Tests run at any hour, but promotions do not."""
    monkeypatch.setattr("notifications.services.polite_time", lambda _: timezone.now())


@pytest.fixture
def gone(shop, client):
    past_visit(shop, client, 50)
    return client


def start(api, shop, **body):
    return api.post(
        url(shop, "campaigns"), {"kind": "win_back", "inactive_days": 45, **body}, format="json"
    )


def test_we_never_write_to_someone_who_did_not_agree(shop, gone, owner_api, noon):
    preview = owner_api.post(url(shop, "campaigns/preview"), {"inactive_days": 45}).data
    assert (preview["clients"], preview["agreed"], preview["ready"]) == (1, 0, 0)
    assert start(owner_api, shop).data["code"] == "nobody_to_write_to"
    assert not Notification.objects.filter(kind="win_back").exists()


def test_win_back_leads_to_a_counted_visit(shop, gone, owner_api, noon):
    agree(shop, gone)
    ClientDevice.objects.create(client=gone, push_token="ExponentPushToken[a]", platform="ios")
    made = start(owner_api, shop)
    assert made.status_code == 201, made.data
    send_due()
    assert Notification.objects.get(kind="win_back").status == "sent"
    again = start(owner_api, shop)
    assert again.data["code"] == "nobody_to_write_to"  # one a month
    finish(shop, gone)
    results = owner_api.get(url(shop, f"campaigns/{made.data['id']}")).data["results"]
    assert (results["chosen"], results["sent"], results["booked"], results["came"]) == (1, 1, 1, 1)
    assert results["sales"] == "200.00"


@pytest.mark.parametrize("change", ["says_stop", "books", "plan_ends"])
def test_a_waiting_message_is_dropped_when_things_change(shop, gone, owner_api, noon, change):
    agree(shop, gone)
    start(owner_api, shop)
    if change == "says_stop":
        MessagePreference.objects.update(marketing_allowed=False)
    elif change == "books":
        make_visit(shop, gone)
    else:
        Subscription.objects.update(status="canceled", trial_ends_at=timezone.now())
    send_due()
    assert Notification.objects.get(kind="win_back").status == "skipped"


def test_no_device_goes_to_whatsapp_and_counts_as_four(shop, gone, owner_api, noon):
    agree(shop, gone)
    before = messages_used(shop.business.pk)
    start(owner_api, shop)
    send_due()  # no device, so WhatsApp is next
    send_due()
    rows = dict(Notification.objects.filter(kind="win_back").values_list("channel", "status"))
    assert rows == {"push": "failed", "whatsapp": "sent"}
    assert messages_used(shop.business.pk) - before == 4


def test_promotions_never_use_up_the_reminders(shop, gone, owner_api, noon, monkeypatch):
    from billing.plans import PLANS

    monkeypatch.setitem(PLANS["pro"], "messages", 3)
    agree(shop, gone)
    start(owner_api, shop)
    send_due()
    send_due()
    row = Notification.objects.get(kind="win_back", channel="whatsapp")
    assert (row.status, row.error_code) == ("failed", "allowance_used")


@pytest.mark.parametrize(("hour", "goes_out"), [(9, 10), (10, 10), (20, 20), (21, 10), (23, 10)])
def test_polite_hours(shop, monkeypatch, hour, goes_out):
    now = at(hour, 30)
    monkeypatch.setattr("notifications.services.timezone.now", lambda: now)
    found = polite_time(shop.business)
    assert found.hour == goes_out and found >= now
    assert (found.date() > now.date()) == (hour >= 21)


def test_late_messages_wait_for_the_morning(shop, gone, owner_api, noon, monkeypatch):
    agree(shop, gone)
    start(owner_api, shop)
    tomorrow = timezone.now() + timedelta(hours=8)
    monkeypatch.setattr("notifications.services.polite_time", lambda _: tomorrow)
    send_due()
    row = Notification.objects.get(kind="win_back")
    assert row.status == "queued" and row.send_after == tomorrow


def test_no_promise_of_free_times_when_there_are_none(shop, gone, owner_api):
    agree(shop, gone)
    StaffService.objects.all().delete()
    assert start(owner_api, shop).data["code"] == "no_free_times"


def test_offer_message_stops_with_the_offer(shop, gone, owner_api, noon):
    agree(shop, gone)
    offer = make_offer(shop)
    body = {"kind": "offer", "offer": str(offer.pk)}
    assert start(owner_api, shop, **body).status_code == 201
    owner_api.post(url(shop, f"offers/{offer.pk}/stop"))
    send_due()
    assert Notification.objects.get(kind="offer").status == "skipped"
    assert start(owner_api, shop, **body).data["code"] == "offer_ended"


def test_offer_words(shop, client):
    from notifications.content import push_text, visit_template

    offer = make_offer(shop)
    campaign = Campaign.objects.create(business=shop.business, kind="offer", offer=offer)
    row = Notification.objects.create(
        business=shop.business, client=client, campaign=campaign, kind="offer"
    )
    english, arabic = push_text(row, "en"), push_text(row, "ar")
    assert english.startswith("Lamsa: 10% off Haircut until ") and "To stop these" in english
    assert "خصم 10%" in arabic and "لإيقاف" in arabic
    button = visit_template(row, "en")["template"]["components"][-1]
    assert button["parameters"][0]["text"] == shop.business.slug


def test_automatic_win_back_is_off_first_then_writes_once(shop, gone, owner_api, noon):
    agree(shop, gone)
    send_win_backs()
    assert not Notification.objects.filter(kind="win_back").exists()
    path = url(shop, "win-back")
    assert owner_api.get(path).data == {"is_on": False, "inactive_days": 45}
    assert owner_api.put(path, {"is_on": True, "inactive_days": 90}).status_code == 400
    assert owner_api.put(path, {"is_on": True, "inactive_days": 45}).data["is_on"]
    for _ in range(2):
        send_win_backs()
    assert Notification.objects.filter(kind="win_back", channel="push").count() == 1
    # A month later they still have not come. We leave them alone.
    Notification.objects.update(created_at=timezone.now() - timedelta(days=31), status="sent")
    Campaign.objects.update(automatic_month=timezone.now().date() - timedelta(days=60))
    send_win_backs()
    assert Campaign.objects.count() == 1


def test_automatic_win_back_leaves_long_gone_clients_alone(shop, client, owner_api, noon):
    past_visit(shop, client, 200)
    agree(shop, client)
    owner_api.put(url(shop, "win-back"), {"is_on": True, "inactive_days": 45})
    send_win_backs()
    assert not Campaign.objects.exists()


# --- The client list and attendance (GROW-6, DESK-3) ------------------------------------


def test_client_list_segments_and_filters(shop, client, owner_api):
    past_visit(shop, client, 50)
    fresh = make_client("+966500000002", "Huda")
    make_visit(shop, fresh)
    path = url(shop, "clients")
    rows = {row["name"]: row for row in owner_api.get(path).data["results"]}
    assert rows["Noura Ali"]["segment"] == "quiet" and rows["Huda"]["segment"] == "new"
    assert rows["Noura Ali"]["usual_staff_name"] == "Sara" and rows["Huda"]["next_visit_at"]
    lost = owner_api.get(path, {"inactive_days": 45}).data["results"]
    assert [row["name"] for row in lost] == ["Noura Ali"]
    assert owner_api.get(path, {"inactive_days": 60}).data["results"] == []
    make_visit(shop, client, at(14))
    assert owner_api.get(path, {"inactive_days": 45}).data["results"] == []


def test_client_page_and_note(shop, other_shop, client, owner_api, program):
    for days in (30, 16):
        past_visit(shop, client, days)
    path = url(shop, f"clients/{client.pk}")
    page = owner_api.patch(path, {"notes": "Short layers"}).data
    assert (page["notes"], page["noted_by"], page["weeks_apart"]) == ("Short layers", "Owner", 2.0)
    assert len(page["last_visits"]) == 2 and page["card"]["visits_needed"] == 2
    assert signed_in(other_shop.owner).get(path).status_code == 404
    assert (
        signed_in(other_shop.owner).get(url(other_shop, f"clients/{client.pk}")).status_code == 404
    )
    # Staff see the note on their own visits, and never the list or the number.
    visit = make_visit(shop, client)
    lina = member(shop, "staff", staff=shop.staff)
    assert lina.get(url(shop, "clients")).status_code == 403
    seen = lina.get(url(shop, f"appointments/{visit.pk}")).data["client"]
    assert seen["note"] == "Short layers" and "phone" not in seen


def test_the_desk_can_stop_messages_but_never_start_them(shop, gone, owner_api):
    agree(shop, gone)
    path = url(shop, f"clients/{gone.pk}")
    assert not owner_api.patch(path, {"stop_messages": True}).data["agreed_to_messages"]
    assert not owner_api.patch(path, {"stop_messages": False}).data["agreed_to_messages"]


def test_attendance_after_three_visits_and_corrections(shop, client, owner_api):
    for days in (10, 20):
        past_visit(shop, client, days)
    path = url(shop, f"clients/{client.pk}")
    assert owner_api.get(path).data["attendance_percent"] is None
    missed = past_visit(shop, client, 5, status="no_show")
    assert owner_api.get(path).data["attendance_percent"] == 67
    excuse = url(shop, f"appointments/{missed.pk}/excuse")
    assert member(shop, "receptionist").post(excuse, {"reason": "Ill"}).status_code == 403
    assert owner_api.post(excuse, {}).status_code == 400
    assert owner_api.post(excuse, {"reason": "Ill"}).data["status"] == "cancelled"
    assert owner_api.post(excuse, {"reason": "Ill"}).data["code"] == "wrong_status"
    found = owner_api.get(path).data
    assert found["no_shows"] == 0 and found["attendance_percent"] is None


def test_attendance_is_never_shown_to_the_client(shop, client, client_api):
    past_visit(shop, client, 5, status="no_show")
    for path in ("/v1/me", "/v1/me/appointments", "/v1/me/loyalty"):
        assert "attendance" not in str(client_api.get(path).data)
        assert "no_shows" not in str(client_api.get(path).data)


def test_come_back_looks_only_at_visits_with_a_full_60_days(shop, client):
    now = timezone.now()

    def rate():
        visits = Appointment.objects.filter(business=shop.business)
        return come_back(visits, now - timedelta(days=10), now)[None]

    past_visit(shop, client, 65)
    assert rate() == (1, 0)
    # These are too recent to judge, so they do not lower the number.
    past_visit(shop, make_client("+966500000002"), 55)
    past_visit(shop, make_client("+966500000003"), 1)
    assert rate() == (1, 0)
    past_visit(shop, client, 10)
    assert rate() == (1, 1)


def test_summary(shop, client, owner_api):
    for days in (50, 51, 52, 53, 54):
        past_visit(shop, client, days)
    path = url(shop, "clients/summary")
    found = owner_api.get(path).data
    assert (found["clients"], found["quiet"], found["write_first_to"]) == (1, 1, 0)
    agree(shop, client)
    found = owner_api.get(path).data
    assert (found["agreed_to_messages"], found["write_first_to"]) == (1, 1)


# --- Staff numbers (STAFF-3, STAFF-4) ---------------------------------------------------


def report(api, shop, days=40, **extra):
    today = timezone.now().astimezone(RIYADH).date()
    dates = {"start": str(today - timedelta(days=days)), "end": str(today)}
    return api.get(url(shop, "performance"), {**dates, **extra})


def test_performance_numbers(shop, client, owner_api):
    lina = make_staff(shop, "Lina")
    type(lina).objects.update(created_at=timezone.now() - timedelta(days=90))
    start_at = timezone.now() - timedelta(days=3)
    late = {"started_at": start_at + timedelta(minutes=25)}
    past_visit(shop, client, 3, staff=lina, **late)
    # The client was the late one, so this is not a late start.
    waited = {
        "started_at": timezone.now() - timedelta(days=5) + timedelta(minutes=25),
        "checked_in_at": timezone.now() - timedelta(days=5) + timedelta(minutes=24),
    }
    past_visit(shop, client, 5, staff=lina, **waited)
    past_visit(shop, client, 6, staff=lina, status="no_show")
    data = report(owner_api, shop).data
    row = {person["name"]: person for person in data["people"]}["Lina"]
    assert (row["visits"], row["late_starts"], row["timed_visits"], row["no_shows"]) == (2, 1, 2, 1)
    assert row["sales"] == "400.00" and row["booked_minutes"] == 120
    assert 0 < row["booked_percent"] < 5
    assert data["team"]["visits"] == 2 and data["team"]["workload_gap"] == row["booked_percent"]
    assert data["before"]["visits"] == 0


def test_come_back_by_person(shop, client, owner_api):
    past_visit(shop, client, 90)
    past_visit(shop, client, 70)
    past_visit(shop, make_client("+966500000002"), 80)
    [row] = report(owner_api, shop).data["people"]
    assert row["come_back_percent"] == 50


def test_staff_see_only_themselves_and_managers_see_money_only_if_allowed(shop, client):
    make_staff(shop, "Lina")
    past_visit(shop, client, 3)
    sara = report(member(shop, "staff", staff=shop.staff), shop).data
    assert [person["name"] for person in sara["people"]] == ["Sara"]
    assert sara["team"] is None and sara["people"][0]["sales"] is None
    manager = report(member(shop, "manager"), shop).data
    assert len(manager["people"]) == 2 and manager["people"][0]["sales"] is None
    assert report(member(shop, "receptionist"), shop).status_code == 403


def test_time_off_is_not_working_time(shop, owner_api):
    from staff.models import TimeOff

    type(shop.staff).objects.update(created_at=timezone.now() - timedelta(days=90))
    [before] = report(owner_api, shop, days=10).data["people"]
    TimeOff.objects.create(
        business=shop.business, staff=shop.staff, start_at=at(8, days=-5), end_at=at(13, days=-5)
    )
    [after] = report(owner_api, shop, days=10).data["people"]
    assert before["working_minutes"] - after["working_minutes"] == 4 * 60


# --- Tenancy ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        *("clients", "clients/summary", "offers", "offers/quiet-hours", "campaigns", "win-back"),
        *("loyalty-program", "loyalty-program/summary", "performance"),
    ],
)
def test_another_business_is_a_404(shop, other_shop, program, path):
    assert signed_in(other_shop.owner).get(url(shop, path)).status_code == 404


def test_another_shops_offer_cannot_be_used(shop, other_shop, owner_api):
    theirs = make_offer(other_shop)
    assert owner_api.get(url(shop, f"offers/{theirs.pk}")).status_code == 404
    assert owner_api.post(url(shop, f"offers/{theirs.pk}/stop")).status_code == 404
    body = {"kind": "offer", "offer": str(theirs.pk)}
    assert start(owner_api, shop, **body).status_code == 400
    assert make_visit(shop, make_client()).price == Decimal(200)


def test_deleting_an_account_ends_messages_and_links(shop, gone):
    from accounts.services import delete_client
    from growth.loyalty import share_code
    from growth.models import ReferralCode

    agree(shop, gone)
    share_code(shop.business, gone)
    delete_client(gone)
    assert not MessagePreference.objects.exists() and not ReferralCode.objects.exists()
