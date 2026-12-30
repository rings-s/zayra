"""Each report answers one question. All start from rows the reader may see."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from bookings.models import Appointment, Service
from common.exceptions import DomainError
from django.db.models import Avg, Count, F, Q, Sum
from inventory.models import BranchStock, ProductSale, Purchase, ServiceProduct, StockMovement
from inventory.stock import cost_of, to_packs
from staff.models import Staff

from . import ledger
from .models import AccountingPeriod, LedgerEntry, Payment

Type = LedgerEntry.Type
ZERO = Decimal(0)


@dataclass
class Scope:
    """Whose rows, which days and which branch."""

    access: object
    permission: str
    start: date
    end: date  # included
    branch: object = None

    @property
    def business(self):
        return self.access.business

    def rows(self, queryset, branch_lookup="branch"):
        queryset = queryset.filter(business=self.business)
        if self.branch:
            queryset = queryset.filter(**{branch_lookup: self.branch})
        return self.access.scope(queryset, self.permission, branch_lookup)

    def entries(self, start=None, end=None):
        return self.rows(LedgerEntry.objects.all()).filter(
            date__gte=start or self.start, date__lte=end or self.end
        )

    def moments(self, start=None, end=None):
        """The same days as real moments, in the shop's own time zone."""
        branch = self.branch or self.business.branches.order_by("created_at").first()
        return tuple(
            datetime.combine(day, datetime.min.time(), tzinfo=branch.zone)
            for day in (start or self.start, (end or self.end) + timedelta(days=1))
        )


def previous(scope):
    """The month before, or the same number of days before."""
    whole_month = scope.start.day == 1 and scope.end == month_end(scope.start)
    end = scope.start - timedelta(days=1)
    start = ledger.month_of(end) if whole_month else end - (scope.end - scope.start)
    return start, end


def month_end(day):
    return day.replace(day=monthrange(day.year, day.month)[1])


def is_estimated(scope):
    """It is "estimated profit" until every month in it is finished."""
    months, month = set(), ledger.month_of(scope.start)
    while month <= scope.end:
        months.add(month)
        month = month_end(month) + timedelta(days=1)
    closed = AccountingPeriod.objects.filter(business=scope.business, month__in=months)
    return closed.count() < len(months)


def _compared(scope, view):
    now, before = view(scope.entries()), view(scope.entries(*previous(scope)))
    rows = [{"line": name, "amount": now[name], "previous": before[name]} for name in now]
    return now, rows[:-1]


def profit(scope):
    now, rows = _compared(scope, ledger.profit)
    return {
        "kept": now["total"],
        "money_in": now["services"] + now["products"] + now["refund"],
    }, rows


def cash_movement(scope):
    now, rows = _compared(scope, ledger.cash_movement)
    return {"total": now["total"]}, rows


def payments(scope):
    found = scope.rows(Payment.objects.all()).filter(date__gte=scope.start, date__lte=scope.end)
    rows = []
    for method in Payment.Method.values:
        sums = found.filter(method=method).aggregate(
            payments=Sum("amount", filter=Q(kind="payment"), default=ZERO),
            refunds=Sum("amount", filter=Q(kind="refund"), default=ZERO),
        )
        rows.append({"method": method, **sums, "total": sums["payments"] - sums["refunds"]})
    return {"total": sum((row["total"] for row in rows), ZERO)}, rows


def expenses(scope):
    found = (
        scope.entries()
        .filter(type=Type.EXPENSE)
        .values(kind=F("expense__kind"), category=F("expense__category__name"))
        .annotate(amount=Sum("amount"))
        .order_by("-amount")
    )
    rows = [{**row, "category": row["category"] or ""} for row in found if row["amount"]]
    return {"total": sum((row["amount"] for row in rows), ZERO)}, rows


def running_cost_per_minute(scope, today):
    """Last month's expenses over last month's finished minutes. None without a full month."""
    end = ledger.month_of(today) - timedelta(days=1)
    start = ledger.month_of(end)
    completed = scope.rows(Appointment.objects.filter(status="completed"))
    first, after = scope.moments(start, end)
    if not completed.filter(completed_at__lt=first + timedelta(days=1)).exists():
        return None
    minutes = (
        completed.filter(completed_at__gte=first, completed_at__lt=after).aggregate(
            n=Sum("service__duration_minutes")
        )["n"]
        or 0
    )
    if not minutes:
        return None
    found = scope.entries(start, end).filter(type=Type.EXPENSE)
    spent = found.aggregate(n=Sum(F("amount") - F("vat_amount"), default=ZERO))["n"]
    return spent / minutes


def services(scope):
    """What one visit leaves (MONEY-4), at today's prices and costs."""
    business = scope.business
    today = ledger.local_today(business, scope.branch)
    per_minute = running_cost_per_minute(scope, today)
    first, after = scope.moments()
    done = dict(
        scope.rows(Appointment.objects.filter(status="completed"))
        .filter(completed_at__gte=first, completed_at__lt=after)
        .values("service")
        .annotate(n=Count("pk"))
        .values_list("service", "n")
    )
    used = {}
    links = ServiceProduct.objects.filter(business=business, product__is_active=True)
    for link in links.select_related("product"):
        cost = cost_of(link.product, link.units)
        used[link.service_id] = used.get(link.service_id, ZERO) + cost
    staff = Q(staff__is_active=True)
    if scope.branch:
        staff &= Q(staff__branch=scope.branch)
    rows = []
    found = Service.objects.filter(business=business, is_active=True).annotate(
        rate=Avg("staff__commission_rate", filter=staff)
    )
    for service in found:
        price = service.price - ledger.vat_inside(business, service.price, today)
        products = ledger.to_money(used.get(service.pk, ZERO))
        commission = ledger.to_money(service.price * (service.rate or ZERO) / 100)
        running = None
        if per_minute is not None:
            running = ledger.to_money(per_minute * service.duration_minutes)
        left = price - products - commission - (running or ZERO)
        rows.append(
            {
                "service": service.pk,
                "name": service.name,
                "visits": done.get(service.pk, 0),
                "price": price,
                "products_used": products,
                "commission": commission,
                # Empty with less than one month of data; the page says so.
                "running_costs": running,
                "profit": left,
                "percent": round(100 * left / price) if price else None,
            }
        )
    rows.sort(key=lambda row: -row["profit"])
    return {"has_running_costs": per_minute is not None}, rows


def staff_pay(scope):
    owed = scope.rows(LedgerEntry.objects.filter(type=Type.COMMISSION, payout_entry=None))
    owed = dict(owed.values("staff").annotate(n=Sum("amount")).values_list("staff", "n"))
    found = (
        scope.entries()
        .filter(type__in=[Type.COMMISSION, Type.PAYOUT])
        .values("staff", name=F("staff__name"))
        .annotate(
            earned=Sum("amount", filter=Q(type=Type.COMMISSION), default=ZERO),
            paid=Sum("amount", filter=Q(type=Type.PAYOUT), default=ZERO),
        )
        .order_by("name")
    )
    rows = [{**row, "still_owed": owed.pop(row["staff"], ZERO)} for row in found]
    rows += [
        {"staff": row["pk"], "name": row["name"], "earned": ZERO, "paid": ZERO, "still_owed": n}
        for pk, n in owed.items()
        if n
        for row in Staff.objects.filter(pk=pk).values("pk", "name")
    ]
    names = ("earned", "paid", "still_owed")
    return {name: sum((row[name] for row in rows), ZERO) for name in names}, rows


def stock(scope):
    shelves = scope.rows(BranchStock.objects.all()).select_related("product", "branch")
    first, after = scope.moments()
    movements = scope.rows(StockMovement.objects.all()).filter(
        created_at__gte=first, created_at__lt=after
    )
    lost = ("waste", "damaged", "expired", "missing", "found", "typing_mistake")
    sums = {
        (row["product"], row["branch"]): row
        for row in movements.values("product", "branch").annotate(
            used=-Sum("units", filter=Q(reason="used"), default=ZERO),
            sold=-Sum("units", filter=Q(reason="sold"), default=ZERO),
            lost=-Sum("units", filter=Q(reason__in=lost), default=ZERO),
        )
    }
    rows = []
    for shelf in shelves.order_by("product__name", "branch__name"):
        product = shelf.product
        found = sums.get((shelf.product_id, shelf.branch_id), {})
        rows.append(
            {
                "product": product.pk,
                "name": product.name,
                "branch": shelf.branch.name,
                "on_shelf": to_packs(product, shelf.units),
                "value": ledger.to_money(max(cost_of(product, shelf.units), ZERO)),
                **{
                    name: to_packs(product, found.get(name, ZERO))
                    for name in ("used", "sold", "lost")
                },
            }
        )
    waste = scope.entries().filter(type=Type.WASTE).aggregate(n=Sum("amount", default=ZERO))
    return {"value": sum((row["value"] for row in rows), ZERO), "wasted": waste["n"]}, rows


def bills(scope):
    """Everything owed now, whatever the dates."""
    found = scope.rows(Purchase.objects.exclude(status="cancelled"))
    found = found.select_related("supplier", "branch").prefetch_related("items", "payments")
    rows = [
        {
            "purchase": purchase.pk,
            "bought_from": purchase.supplier.name if purchase.supplier else "",
            "branch": purchase.branch.name,
            "due_date": purchase.due_date,
            "total": purchase.total,
            "paid": purchase.paid,
            "owed": purchase.owed,
        }
        for purchase in found
        if purchase.owed
    ]
    rows.sort(key=lambda row: (row["due_date"] is None, row["due_date"]))
    return {"owed": sum((row["owed"] for row in rows), ZERO)}, rows


def vat(scope):
    """For the accountant. We issue no tax invoices and claim no compliance."""
    sums = dict(
        scope.entries()
        .values("type")
        .annotate(n=Sum("vat_amount"))
        .values_list("type", "n")
        .order_by()
    )
    collected = sums.get(Type.INCOME, ZERO) - sums.get(Type.REFUND, ZERO)
    rows = [
        {"line": "sales", "vat": sums.get(Type.INCOME, ZERO)},
        {"line": "refunds", "vat": -sums.get(Type.REFUND, ZERO)},
        {"line": "expenses", "vat": sums.get(Type.EXPENSE, ZERO)},
        {"line": "purchases", "vat": sums.get(Type.PURCHASE, ZERO)},
    ]
    paid = rows[2]["vat"] + rows[3]["vat"]
    return {"collected": collected, "paid": paid, "difference": collected - paid}, rows


def accountant(scope):
    """Every row, oldest first."""
    found = (
        scope.entries()
        .select_related("branch", "staff", "expense")
        .order_by("date", "created_at", "pk")
    )
    rows = [
        {
            "date": entry.date,
            "type": entry.type,
            "amount": entry.amount,
            "vat": entry.vat_amount,
            "method": entry.method,
            "branch": entry.branch.name if entry.branch else "",
            "staff": entry.staff.name if entry.staff else "",
            # Marks equipment, which the accountant may spread over years.
            "kind": entry.expense.kind if entry.expense else "",
            "reverses": entry.reverses_id,
            "id": entry.pk,
        }
        for entry in found.iterator(chunk_size=2000)
    ]
    return {"rows": len(rows)}, rows


def branches(scope):
    """The branches side by side (OPS-1)."""
    from billing.plans import has_feature

    if not has_feature(scope.business, "branch_reports"):
        raise DomainError(
            "plan_feature",
            "Your plan does not include this.",
            status=403,
            fields={"feature": "branch_reports"},
        )
    rows = []
    for branch in scope.access.scope(scope.business.branches.all(), scope.permission, "pk"):
        entries = scope.entries().filter(branch=branch)
        kept = ledger.profit(entries)
        rows.append(
            {
                "branch": branch.name,
                "money_in": kept["services"] + kept["products"] + kept["refund"],
                "kept": kept["total"],
                "cash": ledger.cash_movement(entries)["total"],
            }
        )
    shared = ledger.profit(scope.entries().filter(branch=None))["total"]
    return {"shared_costs": shared, "kept": sum((r["kept"] for r in rows), shared)}, rows


# Name -> (function, permission needed).
REPORTS = {
    "profit": (profit, "money.view"),
    "cash-movement": (cash_movement, "money.view"),
    "payments": (payments, "money.view"),
    "expenses": (expenses, "money.view"),
    "services": (services, "money.view"),
    "staff-pay": (staff_pay, "commission.view"),
    "stock": (stock, "stock.manage"),
    "bills": (bills, "stock.manage"),
    "vat": (vat, "money.view"),
    "accountant": (accountant, "money.view"),
    "branches": (branches, "money.view"),
}

TITLES_AR = {
    "line": "البند", "amount": "المبلغ", "previous": "الفترة السابقة", "method": "الطريقة",
    "payments": "المدفوعات", "refunds": "المبالغ المعادة", "total": "الإجمالي", "kind": "النوع",
    "category": "التصنيف", "service": "رقم الخدمة", "name": "الاسم", "visits": "الزيارات",
    "price": "السعر", "products_used": "المنتجات المستخدمة", "commission": "العمولة",
    "running_costs": "مصاريف التشغيل", "profit": "الربح", "percent": "النسبة", "staff": "الموظف",
    "earned": "المستحق", "paid": "المدفوع", "still_owed": "المتبقي", "product": "رقم المنتج",
    "branch": "الفرع", "on_shelf": "على الرف", "value": "القيمة", "used": "المستخدم",
    "sold": "المباع", "lost": "المفقود", "purchase": "رقم الشراء", "bought_from": "اشتُري من",
    "due_date": "تاريخ الاستحقاق", "owed": "المتبقي علينا", "vat": "الضريبة", "date": "التاريخ",
    "type": "النوع", "reverses": "يعكس", "id": "الرقم", "money_in": "الدخل", "kept": "الصافي",
    "cash": "حركة النقد",
}  # fmt: skip


def owed(access):
    """Now, in the branches this person may see."""
    scope = Scope(access, "money.view", date.min, date.max)
    _, purchases = bills(scope)
    unpaid = scope.rows(LedgerEntry.objects.filter(type=Type.COMMISSION, payout_entry=None))
    people = unpaid.values("staff", name=F("staff__name")).annotate(amount=Sum("amount"))
    people = [row for row in people.order_by("name") if row["amount"]]
    visits = scope.rows(
        Appointment.objects.filter(
            status="completed", payment_status__in=["unpaid", "partially_paid"]
        )
    )
    prices = visits.aggregate(n=Sum("price", default=ZERO))["n"]
    paid = Payment.objects.filter(appointment__in=visits).aggregate(
        n=Sum("amount", filter=Q(kind="payment"), default=ZERO)
        - Sum("amount", filter=Q(kind="refund"), default=ZERO)
    )["n"]
    sales = scope.rows(
        ProductSale.objects.filter(
            reversed_at=None, payment_status__in=["unpaid", "partially_paid"]
        )
    )
    sold = sales.aggregate(n=Sum("total", default=ZERO))["n"]
    sold_paid = Payment.objects.filter(product_sale__in=sales).aggregate(
        n=Sum("amount", filter=Q(kind="payment"), default=ZERO)
        - Sum("amount", filter=Q(kind="refund"), default=ZERO)
    )["n"]
    return {
        "purchases": purchases,
        "staff": people,
        "purchases_total": sum((row["owed"] for row in purchases), ZERO),
        "staff_total": sum((row["amount"] for row in people), ZERO),
        "clients_owe_us": prices - paid + sold - sold_paid,
    }
