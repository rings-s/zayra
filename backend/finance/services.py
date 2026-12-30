"""Every money rule (docs/development/money-and-stock.md). Zayra records money, never handles it.

Lock order: the visit, sale or staff member first, then the cash drawer.
"""

from calendar import monthrange
from datetime import datetime, time, timedelta
from decimal import Decimal

from audit.services import record
from billing.plans import has_feature
from common.exceptions import DomainError
from common.locks import lock_name
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone
from staff.models import Staff

from . import ledger
from .models import (
    AccountingPeriod,
    CashDay,
    CashMove,
    Expense,
    LedgerEntry,
    PaidFrom,
    Payment,
    RecurringExpense,
    RequestKey,
    StaffPayout,
    StaffPayoutEntry,
)

Type = LedgerEntry.Type
ZERO = Decimal(0)


def _error(code, message, status=409, **fields):
    return DomainError(code, message, status=status, fields=fields)


def once(key, model, create):
    """Run `create` once per Idempotency-Key. A retry gets the record the first call made."""
    with transaction.atomic():
        if key:
            lock_name(f"request:{key}")
            seen = RequestKey.objects.filter(key=key).first()
            if seen:
                return model.objects.get(pk=seen.object_id)
        made = create()
        if key:
            RequestKey.objects.create(business=made.business, key=key, object_id=made.pk)
        return made


# --- Money in (MONEY-1, MONEY-2) --------------------------------------------------------


def paid_status(price, paid, refunded):
    net = paid - refunded
    if paid and not net:
        return "refunded"
    if net >= price:
        return "paid"
    return "partially_paid" if net > 0 else "unpaid"


def net_paid(target):
    sums = dict(
        target.payments.values("kind").annotate(n=Sum("amount")).values_list("kind", "n").order_by()
    )
    return sums.get("payment", ZERO), sums.get("refund", ZERO)


def _record_payment(target, price, *, access, kind, method, amount, note="", **link):
    paid, refunded = net_paid(target)
    is_refund = kind == Payment.Kind.REFUND
    limit = paid - refunded if is_refund else price - (paid - refunded)
    if amount > limit:
        raise _error("too_much", f"Up to {limit} here.", 400, limit=limit)
    date = ledger.local_today(target.business, target.branch)
    payment = Payment.objects.create(
        business=target.business,
        branch=target.branch,
        kind=kind,
        method=method,
        amount=amount,
        date=date,
        note=note,
        recorded_by=access.user,
        **link,
    )
    ledger.post(
        business=target.business,
        branch=target.branch,
        type=Type.REFUND if is_refund else Type.INCOME,
        amount=amount,
        vat=ledger.vat_inside(target.business, amount, date),
        date=date,
        method=method,
        payment=payment,
        user=access.user,
        **link,
    )
    paid, refunded = net_paid(target)
    target.payment_status = paid_status(price, paid, refunded)
    target.save(update_fields=["payment_status"])
    record(
        access,
        f"{kind}.recorded",
        payment,
        after={"amount": amount, "method": method, "note": note},
    )
    return payment


@transaction.atomic
def pay_visit(appointment, *, access, kind=Payment.Kind.PAYMENT, **fields):
    appointment = (
        type(appointment)
        .objects.select_for_update(of=("self",))
        .select_related("business", "branch")
        .get(pk=appointment.pk)
    )
    if kind == Payment.Kind.PAYMENT and appointment.status in ("pending", "cancelled", "no_show"):
        raise _error("wrong_status", "This visit did not take place.")
    return _record_payment(
        appointment, appointment.price, access=access, kind=kind, appointment=appointment, **fields
    )


@transaction.atomic
def pay_sale(sale, *, access, kind=Payment.Kind.PAYMENT, **fields):
    sale = (
        type(sale)
        .objects.select_for_update(of=("self",))
        .select_related("business", "branch")
        .get(pk=sale.pk)
    )
    if sale.reversed_at:
        raise _error("already_reversed", "This sale was undone.")
    return _record_payment(sale, sale.total, access=access, kind=kind, product_sale=sale, **fields)


# --- Visits: commission (STAFF-2) -------------------------------------------------------


def add_commission(appointment, *, user):
    """Earned on completion, at the rate copied when the visit was booked."""
    if not has_feature(appointment.business, "commission"):
        return
    ledger.post(
        business=appointment.business,
        branch=appointment.branch,
        type=Type.COMMISSION,
        amount=appointment.commission_base * appointment.commission_rate / 100,
        appointment=appointment,
        staff=appointment.staff,
        user=user,
    )


def undo_visit(appointment, *, user):
    """Commission and products go back. Payments stay: money is returned by a refund."""
    entries = appointment.entries.filter(type__in=[Type.COMMISSION, Type.CONSUMABLE])
    for entry in ledger.not_reversed(entries):
        ledger.reverse(entry, user=user)


# --- Paying staff (MONEY-8) -------------------------------------------------------------


def unpaid_commission(business):
    return LedgerEntry.objects.filter(
        business=business, type=Type.COMMISSION, payout_entry=None
    ).order_by("date", "created_at")


@transaction.atomic
def pay_staff(*, access, staff, until, paid_from):
    """Pays every unpaid entry up to a day. Reversals of visits already paid come off."""
    staff = Staff.objects.select_for_update(no_key=True, of=("self",)).get(pk=staff.pk)
    entries = list(unpaid_commission(access.business).filter(staff=staff, date__lte=until))
    amount = sum((entry.amount for entry in entries), ZERO)
    if amount <= 0:
        raise _error("nothing_to_pay", "Nothing is owed up to this day.")
    payout = StaffPayout.objects.create(
        business=access.business,
        staff=staff,
        period_start=entries[0].date,
        period_end=until,
        amount=amount,
        paid_from=paid_from,
        recorded_by=access.user,
    )
    StaffPayoutEntry.objects.bulk_create(
        StaffPayoutEntry(business=access.business, payout=payout, ledger_entry=entry)
        for entry in entries
    )
    ledger.post(
        business=access.business,
        branch=staff.branch,
        type=Type.PAYOUT,
        amount=amount,
        method=paid_from,
        staff=staff,
        payout=payout,
        user=access.user,
    )
    record(access, "staff.paid", payout, after={"staff": staff.pk, "amount": amount})
    return payout


# --- Expenses and monthly bills (MONEY-3, MONEY-9) --------------------------------------


@transaction.atomic
def add_expense(*, access, date, amount, branch=None, vat_amount=ZERO, **fields):
    business = access.business
    if date > ledger.local_today(business, branch):
        raise _error("future_date", "Record an expense on the day it is paid.", 400)
    if vat_amount >= amount:
        raise _error("vat_too_high", "VAT is part of the amount, so it must be less.", 400)
    if fields.get("paid_from") == PaidFrom.DRAWER and branch is None:
        branches = list(business.branches.all()[:2])
        if len(branches) > 1:
            raise _error("branch_needed", "Say which branch's drawer paid this.", 400)
        [branch] = branches
    try:
        with transaction.atomic():
            expense = Expense.objects.create(
                business=business,
                branch=branch,
                date=date,
                amount=amount,
                vat_amount=vat_amount,
                recorded_by=access.user,
                **fields,
            )
    except IntegrityError:
        raise _error("already_recorded", "This month's bill is already recorded.") from None
    ledger.post(
        business=business,
        branch=branch,
        type=Type.EXPENSE,
        amount=amount,
        # A shop that does not charge VAT cannot claim it back, so it is all cost.
        vat=vat_amount if business.charges_vat else ZERO,
        date=date,
        method=expense.paid_from,
        expense=expense,
        user=access.user,
    )
    return expense


@transaction.atomic
def undo_expense(expense, *, access):
    expense = Expense.objects.select_for_update(of=("self",)).get(pk=expense.pk)
    if expense.reversed_at:
        raise _error("already_reversed", "This expense was already undone.")
    for entry in ledger.not_reversed(expense.entries.all()):
        ledger.reverse(entry, user=access.user)
    expense.reversed_at = timezone.now()
    expense.save(update_fields=["reversed_at"])
    record(access, "expense.reversed", expense, before={"amount": expense.amount})
    return expense


def bills_to_confirm(bills, today):
    """This month's bills that nobody has recorded yet, and the day each one is due."""
    month = ledger.month_of(today)
    last_day = monthrange(today.year, today.month)[1]
    waiting = (
        bills.filter(is_active=True)
        .exclude(expenses__in=Expense.objects.filter(bill_month=month, reversed_at=None))
        .order_by("day_of_month", "name")
    )
    return [(bill, month.replace(day=min(bill.day_of_month, last_day))) for bill in waiting]


def confirm_bill(bill: RecurringExpense, *, access, amount=None, date=None, **fields):
    today = ledger.local_today(access.business, bill.branch)
    date = date or today
    return add_expense(
        access=access,
        date=date,
        amount=amount or bill.amount,
        branch=bill.branch,
        kind=bill.kind,
        category=bill.category,
        recurring_expense=bill,
        bill_month=ledger.month_of(date),
        **{"note": bill.name, **fields},
    )


# --- Cash drawer (MONEY-7) --------------------------------------------------------------


@transaction.atomic
def open_drawer(branch, *, opening):
    """Only the very first day needs this. After that, each day starts with what was left."""
    lock_name(f"cash:{branch.pk}")
    if CashDay.objects.filter(branch=branch).exists():
        raise _error("drawer_started", "The drawer opens by itself with what was left in it.")
    return CashDay.objects.create(
        business=branch.business,
        branch=branch,
        date=ledger.local_today(branch.business, branch),
        opening=opening,
    )


def _lock_day(day):
    day = (
        CashDay.objects.select_for_update(of=("self",))
        .select_related("business", "branch")
        .get(pk=day.pk)
    )
    if day.closed_at:
        raise _error("day_closed", "This day is closed. Record it in the open day.")
    return day


@transaction.atomic
def move_cash(day, *, access, **fields):
    day = _lock_day(day)
    if fields["direction"] == "out" and fields["amount"] > ledger.drawer_expected(day):
        raise _error("not_enough_cash", "There is not that much in the drawer.", 400)
    move = CashMove.objects.create(business=day.business, cash_day=day, user=access.user, **fields)
    record(
        access,
        f"cash.{'taken_out' if move.direction == 'out' else 'put_in'}",
        move,
        after={"amount": move.amount, "reason": move.reason},
    )
    return day


@transaction.atomic
def close_drawer(day, *, access, counted, left_in_drawer=None, note=""):
    """The count comes first, and never sees the expected number."""
    day = _lock_day(day)
    left = counted if left_in_drawer is None else left_in_drawer
    if left > counted:
        raise _error("left_too_high", "You cannot leave more than you counted.", 400)
    if left < counted and not access.can("cash.manage", day.branch_id):
        raise _error("cannot_take_cash", "Ask a manager to take cash out.", 403)
    expected = ledger.drawer_expected(day)
    if counted != expected and not note.strip():
        raise _error("note_needed", "The count is different. Count again, or add a note.", 400)
    day.expected, day.counted, day.left_in_drawer = expected, counted, left
    day.note, day.closed_by, day.closed_at = note, access.user, timezone.now()
    day.save()
    today = ledger.local_today(day.business, day.branch)
    date = min(day.date, today)
    ledger.post(
        business=day.business,
        branch=day.branch,
        type=Type.CASH_DIFFERENCE,
        amount=counted - expected,
        date=today if ledger.is_closed(day.business, date) else date,
        cash_day=day,
        user=access.user,
    )
    record(
        access,
        "cash_day.closed",
        day,
        after={"counted": counted, "expected": expected, "left": left, "note": note},
    )
    return day


# --- What we owe (MONEY-8) --------------------------------------------------------------


def staff_owed(business):
    rows = (
        unpaid_commission(business)
        .order_by()
        .values("staff", "staff__name", "staff__branch")
        .annotate(amount=Sum("amount"))
        .order_by("staff__name")
    )
    return [row for row in rows if row["amount"]]


# --- Finishing a month (MONEY-5) --------------------------------------------------------


def _check_finished(business, month):
    if month >= ledger.month_of(ledger.local_today(business)):
        raise _error("month_not_over", "You can finish a month after its last day.", 400)


def month_review(business, month):
    """What to look at before finishing. Nothing here blocks: the owner decides."""
    from bookings.models import Appointment
    from inventory.models import Purchase, StockCount

    end = month + timedelta(days=monthrange(month.year, month.month)[1])
    zone = business.branches.order_by("created_at").first().zone
    first, after = (datetime.combine(day, time(), tzinfo=zone) for day in (month, end))
    visits = Appointment.objects.filter(
        business=business,
        status="completed",
        payment_status__in=["unpaid", "partially_paid"],
        start_at__gte=first,
        start_at__lt=after,
    )
    recorded = Expense.objects.filter(bill_month=month, reversed_at=None)
    bills = RecurringExpense.objects.filter(
        business=business, is_active=True, created_at__lt=after
    ).exclude(expenses__in=recorded)
    purchases = Purchase.objects.filter(business=business).exclude(status="cancelled")
    purchases = purchases.prefetch_related("items", "payments")
    return {
        "month": f"{month:%Y-%m}",
        "is_closed": ledger.is_closed(business, month),
        "unpaid_visits": visits.count(),
        "missing_bills": [bill.name for bill in bills.order_by("name")],
        "open_drawer_days": CashDay.objects.filter(
            business=business, closed_at=None, date__lt=end
        ).count(),
        "open_counts": StockCount.objects.filter(
            business=business, status__in=["counting", "review"]
        ).count(),
        "owed_for_purchases": sum((purchase.owed for purchase in purchases), ZERO),
        "owed_to_staff": sum((row["amount"] for row in staff_owed(business)), ZERO),
    }


@transaction.atomic
def close_month(month, *, access):
    business = access.business
    _check_finished(business, month)
    # The trigger on the ledger takes the shared side, so no row can slip in while we close.
    lock_name(f"period:{business.pk}")
    try:
        with transaction.atomic():
            period = AccountingPeriod.objects.create(
                business=business, month=month, closed_by=access.user
            )
    except IntegrityError:
        raise _error("month_closed", "This month is already finished.") from None
    record(access, "month.closed", period, after={"month": f"{month:%Y-%m}"})
    return period
