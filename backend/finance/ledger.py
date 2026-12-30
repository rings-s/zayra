"""The only code that writes the money history, and the two ways of reading it."""

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from common.exceptions import DomainError
from common.locks import lock_name
from django.db.models import BooleanField, ExpressionWrapper, Q, Sum
from django.utils import timezone

from .models import AccountingPeriod, CashDay, LedgerEntry, VatRate

Type = LedgerEntry.Type
ZERO = Decimal(0)

# Every type counts in one view or both, but a cost never counts twice (money-and-stock.md).
PROFIT = {
    Type.INCOME: 1,
    Type.REFUND: -1,
    Type.CONSUMABLE: -1,
    Type.PRODUCT_COST: -1,
    Type.WASTE: -1,
    Type.COMMISSION: -1,
    Type.EXPENSE: -1,
    Type.CASH_DIFFERENCE: 1,
}
CASH = {
    Type.INCOME: 1,
    Type.REFUND: -1,
    Type.PURCHASE: -1,
    Type.PAYOUT: -1,
    Type.EXPENSE: -1,
    Type.CASH_DIFFERENCE: 1,
}
IN_THE_DRAWER = ("cash", "drawer")
SOURCES = (
    *("staff", "appointment", "payment", "expense", "payout", "product_sale"),
    "supplier_payment",
)


def to_money(value):
    return Decimal(value).quantize(Decimal("0.01"), ROUND_HALF_UP)


def local_today(business, branch=None):
    branch = branch or business.branches.order_by("created_at").first()
    zone = branch.zone if branch else ZoneInfo("Asia/Riyadh")
    return timezone.now().astimezone(zone).date()


def month_of(date):
    return date.replace(day=1)


def is_closed(business, date):
    return AccountingPeriod.objects.filter(business=business, month=month_of(date)).exists()


def check_open(business, date):
    if is_closed(business, date):
        raise DomainError(
            "month_closed", "This month is finished. Record it with a date in an open month."
        )


def vat_inside(business, amount, date):
    """Prices include VAT, so this takes it out. Zero for a business that does not charge it."""
    if not business.charges_vat:
        return ZERO
    row = VatRate.objects.filter(valid_from__lte=date).order_by("-valid_from").first()
    return to_money(amount * row.rate / (100 + row.rate)) if row else ZERO


def open_cash_day(branch):
    """Today's drawer, locked. It opens by itself with what was left the day before."""
    lock_name(f"cash:{branch.pk}")
    day = CashDay.objects.select_for_update().filter(branch=branch, closed_at=None).first()
    if day:
        return day
    last = CashDay.objects.filter(branch=branch).order_by("-date").first()
    today = local_today(branch.business, branch)
    return CashDay.objects.create(
        business=branch.business,
        branch=branch,
        # Cash that arrives after closing belongs to the next day.
        date=max(today, last.date + timedelta(days=1)) if last else today,
        opening=last.left_in_drawer if last else 0,
    )


def post(*, business, type, amount, branch=None, date=None, method="", vat=ZERO, **fields):
    """Add one row, inside the transaction of the event it describes."""
    amount = to_money(amount)
    if not amount:
        return None
    date = date or local_today(business, branch)
    check_open(business, date)
    if method in IN_THE_DRAWER and "cash_day" not in fields:
        fields["cash_day"] = open_cash_day(branch)
    return LedgerEntry.objects.create(
        business=business,
        branch=branch,
        type=type,
        amount=amount,
        vat_amount=vat,
        date=date,
        method=method,
        **fields,
    )


def reverse(entry, *, user):
    """Undo a row with an opposite one, dated today, so a closed month never changes."""
    return post(
        business=entry.business,
        branch=entry.branch,
        type=entry.type,
        amount=-entry.amount,
        vat=-entry.vat_amount,
        method=entry.method,
        user=user,
        reverses=entry,
        **{f"{name}_id": getattr(entry, f"{name}_id") for name in SOURCES},
    )


def not_reversed(entries):
    return entries.filter(reverses=None, reversed_by=None)


def drawer_expected(day):
    totals = day.entries.exclude(type=Type.CASH_DIFFERENCE).values("type").annotate(n=Sum("amount"))
    expected = day.opening + sum((CASH[row["type"]] * row["n"] for row in totals), ZERO)
    for move in day.moves.all():
        expected += move.amount if move.direction == "in" else -move.amount
    return expected


# --- Reading ----------------------------------------------------------------------------


def _lines(entries):
    """Sum per line of the reports: (amount, VAT). Product income is apart from services."""
    lines = {}
    is_service = ExpressionWrapper(Q(product_sale=None), output_field=BooleanField())
    rows = entries.values("type", is_service=is_service).annotate(
        total=Sum("amount"), total_vat=Sum("vat_amount")
    )
    for row in rows.order_by():
        name = row["type"]
        if name == Type.INCOME:
            name = "services" if row["is_service"] else "products"
        amount, vat = lines.get(name, (ZERO, ZERO))
        lines[name] = (amount + row["total"], vat + row["total_vat"])
    return lines


def _view(entries, weights, *, without_vat):
    found = _lines(entries)
    names = {Type.INCOME: ("services", "products")}
    result = {}
    for type_, sign in weights.items():
        for name in names.get(type_, (type_.value,)):
            amount, vat = found.get(name, (ZERO, ZERO))
            result[name] = sign * (amount - vat if without_vat else amount)
    result["total"] = sum(result.values(), ZERO)
    return result


def profit(entries):
    """Did we earn? VAT is not income, and VAT paid on costs is not a cost."""
    return _view(entries, PROFIT, without_vat=True)


def cash_movement(entries):
    """Where did the money go?"""
    return _view(entries, CASH, without_vat=False)
