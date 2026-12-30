"""Every booking rule. Views and jobs call these functions; nothing else writes a status.

Locks are always taken in this order: appointment, staff member, rooms.
"""

from datetime import timedelta

from accounts.models import Client
from audit.services import record
from billing.access import takes_bookings
from businesses.models import BusinessClient, Room
from common.exceptions import DomainError
from django.db import IntegrityError, transaction
from django.db.models import F, Max, Q
from django.utils import timezone
from finance import services as money
from growth import loyalty, offers
from inventory import services as inventory
from inventory.stock import reverse_movements
from notifications import services as messages
from notifications.models import Notification
from staff.models import Staff

from .availability import BOOK_AHEAD, Calendar, local_day, nearest_free_times
from .models import Appointment, BookingRequest, QrTicket, WaitlistEntry
from .tickets import read_ticket

Status = Appointment.Status
Source = Appointment.Source
Kind = Notification.Kind

FIRST_BOOKING_HOLD = timedelta(minutes=5)
OFFER_HOLD = timedelta(minutes=10)
WALK_IN_GRACE = timedelta(minutes=15)
HOLD_EXPIRED = "hold_expired"


def _error(code, message, **kwargs):
    return DomainError(code, message, **kwargs)


def _lock(appointment):
    return Appointment.objects.select_for_update(of=("self",)).get(pk=appointment.pk)


def _require(appointment, *allowed):
    if appointment.status not in allowed:
        raise _error(
            "wrong_status",
            "This visit has changed. Refresh to see its status.",
            fields={"status": appointment.status},
        )


def _constraint(error):
    diagnostic = getattr(error.__cause__, "diag", None)
    return getattr(diagnostic, "constraint_name", None)


# --- Taking a slot ----------------------------------------------------------------------


class _DoesNotFit(Exception):
    """Leaves the savepoint by an error, which releases its locks before trying the next person."""


def _release_expired(where):
    Appointment.objects.filter(
        where, status=Status.PENDING, hold_expires_at__lte=timezone.now()
    ).update(status=Status.CANCELLED, cancel_reason=HOLD_EXPIRED)


def _place(appointment, *, staff=None, on_grid=False, outside_hours=False):
    """Give an unsaved or moved appointment a staff member and room, then save it.

    Raises `slot_taken`, with the nearest free times, when nothing fits.
    """
    branch, service, start = appointment.branch, appointment.service, appointment.start_at
    day = local_day(branch, start)
    ignore = None if appointment._state.adding else appointment
    if staff and staff.is_paused:
        raise _error("staff_paused", "This person is paused. Choose someone else.")
    preferred = Calendar(branch, service, day, staff=staff, ignore=ignore).by_load()
    for member in preferred:
        try:
            with transaction.atomic():
                # Two people tapping at once queue here, so the loser gets a clean answer.
                # The exclusion constraints still refuse any overlap this check could miss.
                member = Staff.objects.select_for_update(no_key=True, of=("self",)).get(
                    pk=member.pk
                )
                rooms = []
                if service.needs_room:
                    rooms = list(
                        Room.objects.filter(branch=branch, is_active=True, services=service)
                        .order_by("pk")
                        .select_for_update(no_key=True, of=("self",))
                    )
                # Only after every lock is held, or two bookings could wait for each other.
                _release_expired(Q(staff=member) | Q(room__in=rooms))
                calendar = Calendar(branch, service, day, staff=member, ignore=ignore)
                if member.pk not in calendar.team:
                    raise _DoesNotFit
                blocked_until = calendar.blocked_until(
                    member.pk, start, on_grid=on_grid, outside_hours=outside_hours
                )
                if blocked_until is None:
                    raise _DoesNotFit
                if appointment._state.adding or appointment.staff_id != member.pk:
                    appointment.commission_rate = member.commission_rate
                appointment.staff = member
                appointment.end_at = start + calendar.duration
                appointment.blocked_until = blocked_until
                if not _save_with_room(appointment, calendar):
                    raise _DoesNotFit
                return appointment
        except _DoesNotFit:
            continue
        except IntegrityError as error:
            if _constraint(error) != "no_staff_overlap":
                raise
    alternatives = nearest_free_times(branch, service, start, staff=staff)
    raise _error(
        "slot_taken",
        "That time was just taken. The nearest free times are below.",
        fields={"nearest": alternatives},
    )


def _save_with_room(appointment, calendar):
    if not calendar.service.needs_room:
        appointment.room = None
        appointment.save()
        return True
    free = calendar.free_rooms(appointment.start_at, appointment.blocked_until)
    # Keep the same room when a visit moves, if it is still free.
    free.sort(key=lambda room: room.pk != appointment.room_id)
    for room in free:
        appointment.room = room
        try:
            with transaction.atomic():
                appointment.save()
            return True
        except IntegrityError as error:
            if _constraint(error) != "no_room_overlap":
                raise
    return False


def _check_start(start_at, *, by_reception):
    now = timezone.now()
    earliest = now - WALK_IN_GRACE if by_reception else now
    if not earliest <= start_at <= now + BOOK_AHEAD:
        raise _error("time_not_bookable", "Pick a time in the next 90 days.", status=400)


def book(
    *,
    branch,
    service,
    client,
    start_at,
    source,
    staff=None,
    hold_for=None,
    outside_hours=False,
    client_name="",
    idempotency_key=None,
    message=Kind.BOOKING_CONFIRMED,
    referral="",
    use_reward=False,
    expected_price=None,
):
    """The only way to create a visit, for the app, reception and the queue alike."""
    business = branch.business
    if idempotency_key:
        existing = Appointment.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            return existing
    if not takes_bookings(branch):
        raise _error("not_taking_bookings", "Not taking bookings here right now.", status=403)
    if not service.is_active:
        raise _error("service_unavailable", "This service is not offered any more.", status=400)
    by_reception = source == Source.RECEPTION
    _check_start(start_at, by_reception=by_reception)
    price, offer = offers.price_at(service, branch, start_at)
    if expected_price is not None and not use_reward and price != expected_price:
        raise _error("price_changed", f"The price is now {price}.", fields={"price": price})
    appointment = Appointment(
        business=business,
        branch=branch,
        service=service,
        client=client,
        start_at=start_at,
        source=source,
        status=Status.PENDING if hold_for else Status.CONFIRMED,
        hold_expires_at=timezone.now() + hold_for if hold_for else None,
        price=price,
        full_price=service.price,
        offer=offer,
        currency=business.currency,
        payment_status=money.paid_status(price, 0, 0),  # a free visit owes nothing
        idempotency_key=idempotency_key,
    )
    try:
        with transaction.atomic():
            _place(appointment, staff=staff, on_grid=not by_reception, outside_hours=outside_hours)
            QrTicket.objects.create(business=business, appointment=appointment)
            known, created = BusinessClient.objects.get_or_create(
                business=business,
                client=client,
                defaults={"name": client_name or client.name},
            )
            if not created and client_name and not known.name:
                known.name = client_name
                known.save(update_fields=["name"])
            if referral:
                loyalty.remember_friend(known, referral)
            if use_reward:
                loyalty.use_reward(appointment)
            if appointment.status == Status.CONFIRMED:
                messages.visit_booked(appointment, message)
    except IntegrityError as error:
        # The same request arrived twice at the same moment.
        existing = Appointment.objects.filter(idempotency_key=idempotency_key).first()
        if not idempotency_key or existing is None:
            raise error
        return existing
    except DomainError:
        # A retry can lose to its own first attempt: that is a success, not a taken slot.
        existing = (
            idempotency_key and Appointment.objects.filter(idempotency_key=idempotency_key).first()
        )
        if existing:
            return existing
        raise
    return appointment


def hold_first_booking(*, phone, name, **booking):
    """A new client's time waits 5 minutes while they enter the code we sent."""
    with transaction.atomic():
        client, _ = Client.objects.get_or_create(phone=phone)
        Client.objects.select_for_update().get(pk=client.pk)
        key = booking.get("idempotency_key")
        if key and (existing := Appointment.objects.filter(idempotency_key=key).first()):
            return existing
        # One hold per phone, so nobody can block a calendar with unconfirmed bookings.
        _first_bookings(client).update(status=Status.CANCELLED, cancel_reason="replaced")
        return book(
            client=client,
            client_name=name,
            source=Source.APP,
            hold_for=FIRST_BOOKING_HOLD,
            **booking,
        )


def _first_bookings(client):
    """Holds waiting for a phone code, as opposed to times the shop offered."""
    return Appointment.objects.filter(
        client=client, status=Status.PENDING, waitlist_offers=None, request_offers=None
    )


@transaction.atomic
def release_hold(appointment):
    """The code could not be sent, so give the time back."""
    appointment = _lock(appointment)
    if appointment.status == Status.PENDING:
        _cancel(appointment, reason="code_not_sent", tell_client=False)


def confirm_first_booking(client):
    """Called when the phone code is right."""
    for appointment in _first_bookings(client):
        with transaction.atomic():
            appointment = _lock(appointment)
            if appointment.is_held:
                _confirm_hold(appointment)
                if not client.name:
                    known = BusinessClient.objects.get(
                        business=appointment.business_id, client=client
                    )
                    client.name = known.name
                    client.save(update_fields=["name"])


def _confirm_hold(appointment):
    appointment.status = Status.CONFIRMED
    appointment.hold_expires_at = None
    appointment.save(update_fields=["status", "hold_expires_at"])
    messages.visit_booked(appointment)


# --- What clients do --------------------------------------------------------------------


@transaction.atomic
def client_confirm(appointment):
    """Accept an offered time, or answer "still good" to a reminder."""
    appointment = _lock(appointment)
    if appointment.status == Status.PENDING:
        if not appointment.is_held:
            raise _error("offer_ended", "This offer has ended. Pick another time.")
        _confirm_hold(appointment)
        WaitlistEntry.objects.filter(offered_appointment=appointment).update(
            status=WaitlistEntry.Status.BOOKED
        )
        for request in BookingRequest.objects.select_for_update(of=("self",)).filter(
            offered_appointment=appointment, status=BookingRequest.Status.OPEN
        ):
            request.status = BookingRequest.Status.ACCEPTED
            request.save(update_fields=["status"])
            if request.kind == BookingRequest.Kind.MOVE:
                original = _lock(request.appointment)
                if original.status == Status.CONFIRMED:
                    _cancel(original, reason="moved", tell_client=False)
        return appointment
    _require(appointment, Status.CONFIRMED)
    appointment.client_confirmed_at = timezone.now()
    appointment.save(update_fields=["client_confirmed_at"])
    return appointment


def change_deadline(appointment):
    """The last moment a client may move or cancel without asking the shop."""
    return appointment.start_at - timedelta(hours=appointment.business.change_limit_hours)


def _require_in_time(appointment):
    if timezone.now() > change_deadline(appointment):
        raise _error(
            "too_late_to_change", "It's too late to change this online. Send the shop a request."
        )


@transaction.atomic
def client_reschedule(appointment, *, start_at, staff=None):
    appointment = _lock(appointment)
    _require(appointment, Status.CONFIRMED)
    _require_in_time(appointment)
    return _move(appointment, start_at=start_at, staff=staff, by_client=True)


@transaction.atomic
def client_cancel(appointment, *, reason=""):
    appointment = _lock(appointment)
    _require(appointment, Status.PENDING, Status.CONFIRMED)
    if appointment.status == Status.CONFIRMED:
        _require_in_time(appointment)
    return _cancel(appointment, reason=reason, tell_client=False)


def cancel_all_for_client(client):
    """The client is deleting their account."""
    visits = Appointment.objects.filter(
        client=client, status__in=[Status.PENDING, Status.CONFIRMED]
    )
    for visit in visits:
        visit = _lock(visit)
        if visit.status in (Status.PENDING, Status.CONFIRMED):
            _cancel(visit, reason="account_deleted", tell_client=False)
    client.waitlist.exclude(status=WaitlistEntry.Status.BOOKED).update(
        status=WaitlistEntry.Status.REMOVED
    )
    client.requests.filter(status=BookingRequest.Status.OPEN).update(
        status=BookingRequest.Status.EXPIRED
    )


# --- What the shop does -----------------------------------------------------------------


def _move(appointment, *, start_at, staff, by_client, outside_hours=False):
    if not takes_bookings(appointment.branch):
        raise _error("not_taking_bookings", "Not taking bookings here right now.", status=403)
    _check_start(start_at, by_reception=not by_client)
    appointment.start_at = start_at
    appointment.ticket_version += 1  # old screenshots of the ticket stop working
    appointment.client_confirmed_at = None
    if by_client and appointment.offer and not offers.covers(appointment.offer, appointment):
        # The discount was for a quiet hour. When the shop moves the visit, the price stays.
        appointment.price, appointment.offer = appointment.full_price, None
        appointment.payment_status = money.paid_status(
            appointment.price, *money.net_paid(appointment)
        )
    _place(appointment, staff=staff, on_grid=by_client, outside_hours=outside_hours)
    messages.visit_booked(appointment, Kind.BOOKING_CONFIRMED if by_client else Kind.VISIT_CHANGED)
    return appointment


@transaction.atomic
def reschedule(appointment, *, start_at, staff=None):
    """The shop moves a visit. Without a staff member, it stays with the same person."""
    appointment = _lock(appointment)
    _require(appointment, Status.CONFIRMED)
    return _move(appointment, start_at=start_at, staff=staff or appointment.staff, by_client=False)


def _cancel(appointment, *, reason, tell_client):
    was_confirmed = appointment.status != Status.PENDING
    appointment.status = Status.CANCELLED
    appointment.cancel_reason = reason
    appointment.save(update_fields=["status", "cancel_reason"])
    loyalty.release_reward(appointment)
    WaitlistEntry.objects.filter(
        offered_appointment=appointment, status=WaitlistEntry.Status.OFFERED
    ).update(status=WaitlistEntry.Status.WAITING, offered_appointment=None)
    BookingRequest.objects.filter(
        appointment=appointment, status=BookingRequest.Status.OPEN
    ).update(status=BookingRequest.Status.EXPIRED)
    messages.visit_ended(appointment, tell_client=tell_client and was_confirmed)
    return appointment


@transaction.atomic
def cancel(appointment, *, reason=""):
    appointment = _lock(appointment)
    _require(appointment, Status.PENDING, Status.CONFIRMED, Status.CHECKED_IN)
    return _cancel(appointment, reason=reason, tell_client=True)


@transaction.atomic
def move_room(appointment, room):
    appointment = _lock(appointment)
    _require(appointment, Status.CONFIRMED, Status.CHECKED_IN, Status.IN_PROGRESS)
    suitable = Room.objects.filter(
        pk=room.pk, branch=appointment.branch_id, is_active=True, services=appointment.service_id
    )
    if not suitable.select_for_update(no_key=True, of=("self",)).exists():
        raise _error("room_not_suitable", "This room is not set up for this service.", status=400)
    _release_expired(Q(room=room))
    appointment.room = room
    try:
        with transaction.atomic():
            appointment.save(update_fields=["room"])
    except IntegrityError as error:
        if _constraint(error) != "no_room_overlap":
            raise
        raise _error("room_taken", "This room is busy at that time.") from None
    return appointment


def find_by_ticket(token, *, business, branch):
    """Check a scanned QR value (booking-flow.md, "QR ticket"). Never says whose ticket it is."""
    unknown = _error("invalid_ticket", "This is not a Zayra ticket.", status=400)
    ticket = read_ticket(token)
    if ticket is None:
        raise unknown
    appointment_id, version = ticket
    appointment = (
        Appointment.objects.filter(pk=appointment_id, business=business)
        .select_related("branch", "ticket__scanned_by")
        .first()
    )
    if appointment is None:
        raise unknown
    if version != appointment.ticket_version:
        raise _error("ticket_replaced", "This ticket was replaced. Ask for the latest one.")
    if appointment.branch_id != branch.pk:
        raise _error(
            "wrong_branch",
            f"This visit is at {appointment.branch.name}.",
            fields={"branch": str(appointment.branch_id), "name": appointment.branch.name},
        )
    return appointment


def _require_today(appointment):
    now, branch = timezone.now(), appointment.branch
    day = local_day(branch, appointment.start_at)
    # A late-evening visit may be checked in just after midnight.
    around_now = abs(appointment.start_at - now) <= timedelta(hours=3)
    if day != local_day(branch, now) and not around_now:
        raise _error(
            "wrong_day", f"This visit is on {day:%Y-%m-%d}.", fields={"date": f"{day:%Y-%m-%d}"}
        )


@transaction.atomic
def check_in(appointment, *, by, manual):
    """Records arrival, and nothing else. It is not completion and not payment."""
    appointment = _lock(appointment)
    ticket = QrTicket.objects.select_related("scanned_by").get(appointment=appointment)
    if ticket.scanned_at and appointment.status in (
        Status.CHECKED_IN,
        Status.IN_PROGRESS,
        Status.COMPLETED,
    ):
        raise _error(
            "already_checked_in",
            "Already checked in.",
            fields={
                "at": ticket.scanned_at.isoformat(),
                "by": ticket.scanned_by.name if ticket.scanned_by else "",
            },
        )
    _require(appointment, Status.CONFIRMED, Status.NO_SHOW)
    _require_today(appointment)
    was_no_show = appointment.status == Status.NO_SHOW
    now = timezone.now()
    appointment.status = Status.CHECKED_IN
    appointment.checked_in_at = now
    try:
        with transaction.atomic():
            appointment.save(update_fields=["status", "checked_in_at"])
    except IntegrityError as error:
        if _constraint(error) not in ("no_staff_overlap", "no_room_overlap"):
            raise
        raise _error("slot_taken", "This time was given to someone else. Book a new one.") from None
    if was_no_show:
        _business_client(appointment).update(no_shows=F("no_shows") - 1)
    ticket.scanned_at, ticket.scanned_by, ticket.is_manual = now, by, manual
    ticket.save(update_fields=["scanned_at", "scanned_by", "is_manual"])
    return appointment


def _business_client(appointment):
    return BusinessClient.objects.filter(
        business=appointment.business_id, client=appointment.client_id
    )


@transaction.atomic
def start(appointment):
    appointment = _lock(appointment)
    _require(appointment, Status.CHECKED_IN)
    appointment.status = Status.IN_PROGRESS
    appointment.started_at = timezone.now()
    appointment.save(update_fields=["status", "started_at"])
    return appointment


@transaction.atomic
def complete_visit(appointment, *, by=None):
    """Adds commission, takes stock and unlocks the review, all or nothing (MONEY-5).

    Doing it twice changes nothing the second time. Income never starts here: it comes only from
    a recorded payment.
    """
    appointment = _lock(appointment)
    if appointment.status == Status.COMPLETED:
        return appointment
    _require(appointment, Status.CHECKED_IN, Status.IN_PROGRESS)
    now = timezone.now()
    appointment.status = Status.COMPLETED
    appointment.started_at = appointment.started_at or now
    appointment.completed_at = now
    appointment.save(update_fields=["status", "started_at", "completed_at"])
    # Before the last visit changes: it decides whether older stamps have ended.
    loyalty.visit_completed(appointment)
    _business_client(appointment).update(visits=F("visits") + 1, last_visit_at=now)
    inventory.use_for_visit(appointment, user=by)
    money.add_commission(appointment, user=by)
    messages.visit_completed(appointment)
    return appointment


@transaction.atomic
def reverse_visit(appointment, *, access, reason):
    """Completed by mistake. Commission and products go back, and the visit is "arrived" again.

    Payments are separate: money is returned with a refund.
    """
    appointment = _lock(appointment)
    _require(appointment, Status.COMPLETED)
    reverse_movements(appointment.stock_used.all(), user=access.user)
    money.undo_visit(appointment, user=access.user)
    loyalty.visit_reversed(appointment)
    before = {"completed_at": appointment.completed_at}
    appointment.status = Status.CHECKED_IN
    appointment.started_at = appointment.completed_at = None
    appointment.save(update_fields=["status", "started_at", "completed_at"])
    last = Appointment.objects.filter(
        business=appointment.business_id, client=appointment.client_id, status=Status.COMPLETED
    ).aggregate(last=Max("completed_at"))["last"]
    _business_client(appointment).update(visits=F("visits") - 1, last_visit_at=last)
    messages.visit_reversed(appointment)
    record(access, "visit.reversed", appointment, before=before, after={"reason": reason})
    return appointment


@transaction.atomic
def mark_no_show(appointment):
    appointment = _lock(appointment)
    _require(appointment, Status.CONFIRMED)
    if appointment.start_at > timezone.now():
        raise _error("too_early", "This visit has not started yet.")
    appointment.status = Status.NO_SHOW
    appointment.save(update_fields=["status"])
    loyalty.release_reward(appointment)
    _business_client(appointment).update(no_shows=F("no_shows") + 1)
    messages.visit_ended(appointment, tell_client=False)
    return appointment


@transaction.atomic
def excuse_no_show(appointment, *, access, reason):
    """The no-show was wrong or had a good reason, so it stops counting (DESK-3)."""
    appointment = _lock(appointment)
    _require(appointment, Status.NO_SHOW)
    appointment.status = Status.CANCELLED
    appointment.cancel_reason = reason
    appointment.save(update_fields=["status", "cancel_reason"])
    _business_client(appointment).update(no_shows=F("no_shows") - 1)
    record(access, "visit.no_show_excused", appointment, after={"reason": reason})
    return appointment


@transaction.atomic
def set_reward(appointment, *, use):
    """The desk uses a client's reward for this visit, or takes that back before it is finished."""
    appointment = _lock(appointment)
    _require(appointment, Status.CONFIRMED, Status.CHECKED_IN, Status.IN_PROGRESS)
    if use:
        loyalty.use_reward(appointment)
    else:
        loyalty.release_reward(appointment)
    return appointment


# --- The queue: requests (DESK-6) -------------------------------------------------------


@transaction.atomic
def send_request(*, client, kind, appointment=None, **fields):
    """Never frees or takes a slot. An existing visit keeps its time until someone accepts."""
    if appointment:
        _require(appointment, Status.CONFIRMED)
        fields.update(
            branch=appointment.branch, service=appointment.service, business=appointment.business
        )
        if kind == BookingRequest.Kind.MOVE:
            fields["staff"] = fields.get("staff") or appointment.staff
    else:
        fields["business"] = fields["branch"].business
        if not takes_bookings(fields["branch"]):
            raise _error("not_taking_bookings", "Not taking bookings here right now.", status=403)
    if client.requests.filter(status=BookingRequest.Status.OPEN).count() >= 10:
        raise _error("too_many_requests", "Wait for an answer to your other requests first.")
    try:
        with transaction.atomic():
            return BookingRequest.objects.create(
                client=client, kind=kind, appointment=appointment, **fields
            )
    except IntegrityError:
        raise _error("already_asked", "You already asked. The shop will answer soon.") from None


def _lock_request(request):
    request = (
        BookingRequest.objects.select_for_update(of=("self",))
        .select_related("branch__business", "service", "client", "staff")
        .get(pk=request.pk)
    )
    if request.status != BookingRequest.Status.OPEN:
        raise _error("already_answered", "Someone already answered this request.")
    if request.offered_appointment and request.offered_appointment.is_held:
        raise _error("already_offered", "The client is looking at another time you offered.")
    return request


def _answer(request, status, *, by, answer=""):
    request.status = status
    request.answer = answer
    request.answered_by = by
    request.answered_at = timezone.now()
    request.save(update_fields=["status", "answer", "answered_by", "answered_at"])
    return request


@transaction.atomic
def accept_request(request, *, by, visits=()):
    """`visits` holds the agreed times: none for a cancel, one per person for a group."""
    request = _lock_request(request)
    kinds = BookingRequest.Kind
    expected = {kinds.CANCEL: 0, kinds.GROUP: request.people}.get(request.kind, 1)
    if len(visits) != expected:
        raise _error("wrong_number_of_visits", f"Send {expected} times.", status=400)
    if request.kind == kinds.CANCEL:
        appointment = _lock(request.appointment)
        _require(appointment, Status.CONFIRMED)
        _answer(request, BookingRequest.Status.ACCEPTED, by=by)
        _cancel(appointment, reason="client_request", tell_client=True)
        return request
    if request.kind == kinds.MOVE:
        appointment = _lock(request.appointment)
        _require(appointment, Status.CONFIRMED)
        _move(
            appointment,
            start_at=visits[0]["start_at"],
            staff=visits[0].get("staff") or request.staff,
            by_client=False,
        )
    else:
        for number, visit in enumerate(visits):
            appointment = book(
                branch=request.branch,
                service=request.service,
                client=request.client,
                start_at=visit["start_at"],
                staff=visit.get("staff") or (request.staff if len(visits) == 1 else None),
                source=Source.RECEPTION,
                outside_hours=request.kind == kinds.OUTSIDE_HOURS,
                message=Kind.BOOKING_CONFIRMED if number == 0 else None,
            )
    return _answer(request, BookingRequest.Status.ACCEPTED, by=by)


@transaction.atomic
def offer_for_request(request, *, by, start_at, staff=None):
    """Hold another time for the client. The request stays open until they accept it."""
    request = _lock_request(request)
    if request.kind in (BookingRequest.Kind.CANCEL, BookingRequest.Kind.GROUP):
        raise _error("cannot_offer", "Accept or decline this request instead.", status=400)
    request.offered_appointment = book(
        branch=request.branch,
        service=request.service,
        client=request.client,
        start_at=start_at,
        staff=staff,
        source=Source.RECEPTION,
        hold_for=OFFER_HOLD,
        outside_hours=request.kind == BookingRequest.Kind.OUTSIDE_HOURS,
    )
    request.answered_by, request.answered_at = by, timezone.now()
    request.save(update_fields=["offered_appointment", "answered_by", "answered_at"])
    messages.time_offered(request.offered_appointment)
    return request


@transaction.atomic
def decline_request(request, *, by, reason):
    request = _lock_request(request)
    _answer(request, BookingRequest.Status.DECLINED, by=by, answer=reason)
    messages.request_declined(request)
    return request


# --- The queue: waiting list (DESK-7) ---------------------------------------------------


def join_waitlist(*, client, branch, **fields):
    if not takes_bookings(branch):
        raise _error("not_taking_bookings", "Not taking bookings here right now.", status=403)
    if client.waitlist.filter(status=WaitlistEntry.Status.WAITING).count() >= 10:
        raise _error("too_many_requests", "You are already waiting for several times.")
    return WaitlistEntry.objects.create(
        client=client, branch=branch, business=branch.business, **fields
    )


def waitlist_matches(appointment):
    """Clients who fit a time that just opened, longest wait first."""
    length = appointment.blocked_until - appointment.start_at
    return WaitlistEntry.objects.filter(
        Q(staff=None) | Q(staff=appointment.staff_id),
        branch=appointment.branch_id,
        status=WaitlistEntry.Status.WAITING,
        wanted_from__lte=appointment.start_at,
        wanted_to__gt=appointment.start_at,
        service__staff=appointment.staff_id,
        service__duration_minutes__lte=length.total_seconds() // 60,
    ).order_by("created_at")


@transaction.atomic
def offer_waitlist(entry, *, start_at, staff=None):
    """Hold a time for 10 minutes and tell the client. Nobody else can take it meanwhile."""
    entry = (
        WaitlistEntry.objects.select_for_update(of=("self",))
        .select_related("branch__business", "service", "client", "staff")
        .get(pk=entry.pk)
    )
    if entry.status != WaitlistEntry.Status.WAITING:
        raise _error("not_waiting", "This client is not waiting any more.")
    entry.offered_appointment = book(
        branch=entry.branch,
        service=entry.service,
        client=entry.client,
        start_at=start_at,
        staff=staff or entry.staff,
        source=Source.RECEPTION,
        hold_for=OFFER_HOLD,
    )
    entry.status = WaitlistEntry.Status.OFFERED
    entry.save(update_fields=["offered_appointment", "status"])
    messages.time_offered(entry.offered_appointment)
    return entry


@transaction.atomic
def leave_waitlist(entry):
    entry = WaitlistEntry.objects.select_for_update(of=("self",)).get(pk=entry.pk)
    held = entry.offered_appointment
    entry.status = WaitlistEntry.Status.REMOVED
    entry.offered_appointment = None
    entry.save(update_fields=["status", "offered_appointment"])
    if held:
        held = _lock(held)
        if held.status == Status.PENDING:
            _cancel(held, reason="left_waitlist", tell_client=False)


# --- Jobs -------------------------------------------------------------------------------


@transaction.atomic
def expire_holds():
    """Free times whose hold ran out, and put waiting clients back in line."""
    expired = Appointment.objects.filter(
        status=Status.PENDING, hold_expires_at__lte=timezone.now()
    ).select_for_update(skip_locked=True)
    ids = [appointment.pk for appointment in expired]
    Appointment.objects.filter(pk__in=ids).update(
        status=Status.CANCELLED, cancel_reason=HOLD_EXPIRED
    )
    # Booking also releases holds, so look for every offer that ended, not only the ones above.
    WaitlistEntry.objects.filter(
        status=WaitlistEntry.Status.OFFERED,
        offered_appointment__status=Status.CANCELLED,
    ).update(status=WaitlistEntry.Status.WAITING, offered_appointment=None)
    return len(ids)


def expire_requests():
    """Unanswered requests close by themselves. The original visit never changes."""
    now = timezone.now()
    still_open = BookingRequest.objects.filter(status=BookingRequest.Status.OPEN)
    still_open.filter(appointment__start_at__lte=now).update(status=BookingRequest.Status.EXPIRED)
    still_open.filter(appointment=None, wanted_to__lte=now).update(
        status=BookingRequest.Status.EXPIRED
    )
