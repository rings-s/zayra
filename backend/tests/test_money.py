"""Acceptance tests of docs/development/money-and-stock.md: money."""

import csv
import io
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from accounts.models import Membership
from audit.models import AuditLog
from billing.models import Subscription
from bookings.models import Appointment
from businesses.models import Branch
from django.db import DatabaseError, transaction
from finance import ledger
from finance.models import CashDay, LedgerEntry, StaffPayout, VatRate
from finance.services import close_month, pay_staff

from .conftest import make_client, make_staff, member, signed_in, url, visit_now
from .test_booking import run_together

D = Decimal


@pytest.fixture(autouse=True)
def pro(request):
    if "shop" in request.fixturenames:
        request.getfixturevalue("shop")
        Subscription.objects.update(plan="pro", status="active")


@pytest.fixture
def today(shop):
    return ledger.local_today(shop.business)


def last_month(today, day=10):
    return (today.replace(day=1) - timedelta(days=1)).replace(day=day)


def finish(api, shop, visit):
    scan = {"appointment": visit.pk}
    assert api.post(url(shop, "check-ins"), scan).status_code == 200
    done = api.post(url(shop, f"appointments/{visit.pk}/complete"))
    assert done.status_code == 200, done.data
    return done


def pay(api, shop, visit, amount, method="cash", **extra):
    body = {"method": method, "amount": amount, **extra}
    return api.post(url(shop, f"appointments/{visit.pk}/payments"), body)


def report(api, shop, name, **query):
    answer = api.get(url(shop, f"reports/{name}"), query)
    assert answer.status_code == 200, answer.data
    return answer.data


def rows_of(type_):
    return list(LedgerEntry.objects.filter(type=type_).values_list("amount", flat=True))


def spend(api, shop, amount, day, **extra):
    return api.post(url(shop, "expenses"), {"amount": amount, "date": day, **extra})


# --- The shared example month -----------------------------------------------------------


def test_example_month(shop, owner_api, today):
    """24,200 estimated profit and 28,200 cash movement."""
    day, access = last_month(today), {"business": shop.business, "branch": shop.branch}
    from inventory.models import ProductSale

    sale = ProductSale.objects.create(**access, total=3200)
    for type_, amount, extra in (
        ("income", 84000, {}),
        ("income", 3200, {"product_sale": sale}),
        ("refund", 600, {}),
        ("consumable", 7900, {}),
        ("product_cost", 1700, {}),
        ("waste", 300, {}),
        ("commission", 21000, {"staff": shop.staff}),
        ("payout", 18500, {"staff": shop.staff}),
        ("purchase", 8400, {}),
    ):
        ledger.post(**access, type=type_, amount=amount, date=day, **extra)
    for kind, amount in (
        *(("salaries", 14000), ("rent", 12000), ("utilities", 2100)),
        *(("marketing", 1900), ("other", 1500)),
    ):
        assert spend(owner_api, shop, amount, day, kind=kind).status_code == 201
    days = {"start": day.replace(day=1)}
    profit = report(owner_api, shop, "profit", **days)
    assert profit["summary"] == {"kept": D(24200), "money_in": D(86600)}
    assert profit["is_estimated"] is True
    assert report(owner_api, shop, "cash-movement", **days)["summary"]["total"] == D(28200)
    expenses = report(owner_api, shop, "expenses", **days)
    assert expenses["summary"]["total"] == D(31500) and expenses["rows"][0]["kind"] == "salaries"
    pay_report = report(owner_api, shop, "staff-pay", **days)
    assert pay_report["summary"]["earned"] - pay_report["summary"]["paid"] == D(2500)


# --- Payments ---------------------------------------------------------------------------


def test_scan_completion_and_payment_are_three_things(shop, owner_api, client):
    visit = visit_now(shop, client)
    owner_api.post(url(shop, "check-ins"), {"appointment": visit.pk})
    assert not LedgerEntry.objects.exists()
    done = owner_api.post(url(shop, f"appointments/{visit.pk}/complete"))
    assert done.data["payment_status"] == "unpaid"
    assert rows_of("commission") == [D(40)] and rows_of("income") == []
    unpaid = owner_api.get(url(shop, "appointments"), {"unpaid": "true"}).data["results"]
    assert [row["id"] for row in unpaid] == [str(visit.pk)]
    pay(owner_api, shop, visit, 200)
    assert rows_of("income") == [D(200)] and rows_of("commission") == [D(40)]
    assert owner_api.get(url(shop, "appointments"), {"unpaid": "true"}).data["results"] == []


def test_payment_statuses(shop, owner_api, client):
    visit = visit_now(shop, client)

    def status():
        visit.refresh_from_db()
        return visit.payment_status

    assert pay(owner_api, shop, visit, 50).status_code == 201 and status() == "partially_paid"
    assert pay(owner_api, shop, visit, 151).data["code"] == "too_much"
    pay(owner_api, shop, visit, 150, "card")
    assert status() == "paid"
    assert pay(owner_api, shop, visit, 1).data["code"] == "too_much"
    pay(owner_api, shop, visit, 80, kind="refund")
    assert status() == "partially_paid"
    assert pay(owner_api, shop, visit, 121, kind="refund").data["code"] == "too_much"
    pay(owner_api, shop, visit, 120, kind="refund")
    assert status() == "refunded"
    assert len(owner_api.get(url(shop, f"appointments/{visit.pk}/payments")).data) == 4
    assert {row.action for row in AuditLog.objects.all()} == {"payment.recorded", "refund.recorded"}


def test_payment_needs_a_real_amount_and_a_real_visit(shop, owner_api, client):
    visit = visit_now(shop, client)
    for wrong in (0, -5):
        assert pay(owner_api, shop, visit, wrong).status_code == 400
    owner_api.post(url(shop, f"appointments/{visit.pk}/cancel"))
    assert pay(owner_api, shop, visit, 5).data["code"] == "wrong_status"


def test_a_retry_pays_once(shop, owner_api, client):
    visit = visit_now(shop, client)
    path, body = url(shop, f"appointments/{visit.pk}/payments"), {"method": "cash", "amount": 50}
    first, second = (
        owner_api.post(path, body, headers={"Idempotency-Key": "abc"}) for _ in range(2)
    )
    assert first.data["id"] == second.data["id"] and rows_of("income") == [D(50)]


@pytest.mark.django_db(transaction=True)
def test_two_people_cannot_take_the_same_payment(shop, client):
    visit = visit_now(shop, client)
    owner = shop.owner
    answers = run_together([lambda: pay(signed_in(owner), shop, visit, 200).status_code] * 4)
    assert sorted(answers) == [201, 400, 400, 400] and rows_of("income") == [D(200)]


# --- Commission and reversing -----------------------------------------------------------


def test_completing_twice_adds_one_commission(shop, owner_api, client):
    visit = visit_now(shop, client)
    finish(owner_api, shop, visit)
    owner_api.post(url(shop, f"appointments/{visit.pk}/complete"))
    assert rows_of("commission") == [D(40)]


def test_a_later_rate_does_not_change_past_pay(shop, owner_api, client):
    visit = visit_now(shop, client)
    owner_api.patch(url(shop, f"staff/{shop.staff.pk}"), {"commission_rate": 50})
    finish(owner_api, shop, visit)
    assert rows_of("commission") == [D(40)]


def test_reversing_needs_a_manager_and_a_reason(shop, owner_api, client):
    visit = visit_now(shop, client)
    finish(owner_api, shop, visit)
    path = url(shop, f"appointments/{visit.pk}/reverse")
    assert member(shop, "receptionist").post(path, {"reason": "x"}).status_code == 403
    assert owner_api.post(path).status_code == 400
    done = member(shop, "manager").post(path, {"reason": "Wrong client"})
    assert done.data["status"] == "checked_in" and rows_of("commission") == [D(40), D(-40)]
    assert owner_api.post(path, {"reason": "x"}).data["code"] == "wrong_status"
    # Finished again, correctly this time.
    owner_api.post(url(shop, f"appointments/{visit.pk}/complete"))
    assert sum(rows_of("commission")) == D(40)


def owed(api, shop):
    return {row["name"]: D(row["amount"]) for row in api.get(url(shop, "owed")).data["staff"]}


def payout(api, shop, today, **extra):
    body = {"staff": shop.staff.pk, "until": today, "paid_from": "bank", **extra}
    return api.post(url(shop, "payouts"), body)


def test_payout_changes_cash_and_never_profit(shop, owner_api, client, today):
    visit = visit_now(shop, client)
    finish(owner_api, shop, visit)
    pay(owner_api, shop, visit, 200, "card")
    before = report(owner_api, shop, "profit")["summary"]
    assert owed(owner_api, shop) == {"Sara": D(40)}
    assert payout(owner_api, shop, today).data["amount"] == "40.00"
    assert report(owner_api, shop, "profit")["summary"] == before
    assert report(owner_api, shop, "cash-movement")["summary"]["total"] == D(160)
    assert owed(owner_api, shop) == {}
    assert payout(owner_api, shop, today).data["code"] == "nothing_to_pay"


def test_reversing_a_paid_visit_comes_off_the_next_payout(shop, owner_api, today):
    first = visit_now(shop, make_client("+966500000018"))
    finish(owner_api, shop, first)
    payout(owner_api, shop, today)
    owner_api.post(url(shop, f"appointments/{first.pk}/reverse"), {"reason": "Mistake"})
    assert owed(owner_api, shop) == {"Sara": D(-40)}
    Appointment.objects.filter(pk=first.pk).update(status="cancelled")
    second = visit_now(shop, make_client("+966500000019"), price=1000)
    finish(owner_api, shop, second)
    assert payout(owner_api, shop, today).data["amount"] == "160.00"


@pytest.mark.django_db(transaction=True)
def test_one_commission_is_never_in_two_payouts(shop, client, owner_api, today):
    finish(owner_api, shop, visit_now(shop, client))
    access = SimpleNamespace(business=shop.business, user=shop.owner)

    def run():
        return pay_staff(access=access, staff=shop.staff, until=today, paid_from="bank").paid_from

    assert sorted(run_together([run] * 4)) == ["bank"] + ["nothing_to_pay"] * 3
    assert StaffPayout.objects.count() == 1


# --- Expenses and monthly bills ---------------------------------------------------------


def test_undo_an_expense(shop, owner_api, today):
    made = spend(owner_api, shop, 100, today, kind="rent").data["id"]
    assert owner_api.patch(url(shop, f"expenses/{made}"), {"amount": 5}).data["amount"] == "100.00"
    assert owner_api.post(url(shop, f"expenses/{made}/undo")).data["reversed_at"]
    assert owner_api.post(url(shop, f"expenses/{made}/undo")).data["code"] == "already_reversed"
    assert report(owner_api, shop, "profit")["summary"]["kept"] == 0


def test_expense_dates(shop, owner_api, today):
    assert spend(owner_api, shop, 5, today + timedelta(days=1)).data["code"] == "future_date"


def test_monthly_bill_waits_for_a_person_and_counts_once(shop, owner_api, today):
    body = {"name": "Rent", "kind": "rent", "amount": 12000, "day_of_month": 31}
    bill = owner_api.post(url(shop, "recurring-expenses"), body).data["id"]
    [due] = owner_api.get(url(shop, "recurring-expenses/due")).data
    assert due["bill"]["name"] == "Rent" and not LedgerEntry.objects.exists()
    path = url(shop, f"recurring-expenses/{bill}/confirm")
    made = owner_api.post(path, {"amount": 12500})
    assert made.status_code == 201 and rows_of("expense") == [D(12500)]
    assert owner_api.get(url(shop, "recurring-expenses/due")).data == []
    assert owner_api.post(path).data["code"] == "already_recorded"
    owner_api.post(url(shop, f"expenses/{made.data['id']}/undo"))
    assert owner_api.post(path).status_code == 201


# --- Cash drawer ------------------------------------------------------------------------


def the_day(api, shop):
    return api.get(url(shop, "cash-days")).data["results"][0]


def test_drawer_day(shop, owner_api, client, today):
    owner_api.post(url(shop, "cash-days"), {"branch": shop.branch.pk, "opening": 300})
    visit = visit_now(shop, client)
    pay(owner_api, shop, visit, 100)
    pay(owner_api, shop, visit, 60, "card")
    pay(owner_api, shop, visit, 20, kind="refund")
    spend(owner_api, shop, 30, today, paid_from="drawer")
    day = the_day(owner_api, shop)
    assert day["expected"] is None and day["card_total"] == "60.00"
    moves = url(shop, f"cash-days/{day['id']}/moves")
    before = report(owner_api, shop, "profit")["summary"]
    out = {"direction": "out", "amount": 200, "reason": "bank"}
    assert owner_api.post(moves, out).status_code == 200
    assert owner_api.post(moves, {**out, "amount": 151}).data["code"] == "not_enough_cash"
    # Cash taken to the bank changes neither view.
    assert report(owner_api, shop, "profit")["summary"] == before
    assert report(owner_api, shop, "cash-movement")["summary"]["total"] == D(110)
    close = url(shop, f"cash-days/{day['id']}/close")
    assert owner_api.post(close, {"counted": 140}).data["code"] == "note_needed"
    closed = owner_api.post(close, {"counted": 140, "left_in_drawer": 100, "note": "Change"}).data
    assert (closed["expected"], closed["difference"]) == ("150.00", "-10.00")
    assert rows_of("cash_difference") == [D(-10)]
    assert owner_api.post(close, {"counted": 1}).data["code"] == "day_closed"
    assert owner_api.post(moves, out).data["code"] == "day_closed"
    # Later cash goes into the next day, which opens with what was left.
    pay(owner_api, shop, visit, 5)
    following = CashDay.objects.get(closed_at=None)
    assert (following.opening, following.date) == (D(100), today + timedelta(days=1))
    assert ledger.drawer_expected(following) == D(105)


def test_reception_counts_without_seeing_the_difference(shop, owner_api, client):
    pay(owner_api, shop, visit_now(shop, client), 100)
    desk = member(shop, "receptionist")
    day = the_day(desk, shop)
    path = url(shop, f"cash-days/{day['id']}")
    out = {"direction": "out", "amount": 5, "reason": "owner"}
    assert desk.post(f"{path}/moves", out).status_code == 403
    refused = desk.post(f"{path}/close", {"counted": 90, "left_in_drawer": 0, "note": "x"})
    assert refused.data["code"] == "cannot_take_cash"
    assert "100" not in str(desk.post(f"{path}/close", {"counted": 90}).data)
    closed = desk.post(f"{path}/close", {"counted": 90, "note": "Short"}).data
    assert closed["closed_at"] and closed["difference"] is None and closed["expected"] is None


# --- VAT --------------------------------------------------------------------------------


def test_vat_is_not_income(shop, owner_api, client, today):
    # Tests that need real commits empty every table, the VAT rates too.
    VatRate.objects.get_or_create(valid_from=date(2020, 7, 1), defaults={"rate": 15})
    shop.business.charges_vat = True
    shop.business.save()
    visit = visit_now(shop, client, price=230)
    pay(owner_api, shop, visit, 230)
    spend(owner_api, shop, 115, today, vat_amount=15)
    summary = report(owner_api, shop, "vat")["summary"]
    assert summary == {"collected": D(30), "paid": D(15), "difference": D(15)}
    assert report(owner_api, shop, "profit")["summary"] == {"kept": D(100), "money_in": D(200)}
    assert report(owner_api, shop, "cash-movement")["summary"]["total"] == D(115)


def test_without_vat_the_whole_expense_is_a_cost(shop, owner_api, today):
    spend(owner_api, shop, 115, today, vat_amount=15)
    assert report(owner_api, shop, "profit")["summary"]["kept"] == D(-115)
    assert report(owner_api, shop, "vat")["summary"]["paid"] == 0


# --- Finishing a month ------------------------------------------------------------------


def test_finished_month_is_final(shop, owner_api, today):
    day = last_month(today)
    made = spend(owner_api, shop, 100, day).data["id"]
    month = url(shop, f"periods/{day:%Y-%m}")
    assert owner_api.get(month).data["is_closed"] is False
    this_month = owner_api.post(url(shop, f"periods/{today:%Y-%m}/close"))
    assert this_month.data["code"] == "month_not_over"
    assert owner_api.post(f"{month}/close").data["is_closed"] is True
    assert owner_api.post(f"{month}/close").data["code"] == "month_closed"
    query = {"start": day.replace(day=1)}
    assert report(owner_api, shop, "profit", **query)["is_estimated"] is False
    assert spend(owner_api, shop, 5, day).data["code"] == "month_closed"
    # A correction goes into the current month, and the finished one keeps its number.
    owner_api.post(url(shop, f"expenses/{made}/undo"))
    assert report(owner_api, shop, "profit", **query)["summary"]["kept"] == D(-100)
    assert report(owner_api, shop, "profit")["summary"]["kept"] == D(100)
    assert AuditLog.objects.filter(action="month.closed").exists()


def test_the_database_guards_the_history(shop, owner_api, today):
    day = last_month(today)
    spend(owner_api, shop, 100, day)
    for change in (
        lambda: LedgerEntry.objects.update(amount=1),
        lambda: LedgerEntry.objects.all()._raw_delete("default"),
    ):
        with pytest.raises(DatabaseError, match="cannot be changed"), transaction.atomic():
            change()
    close_month(day.replace(day=1), access=SimpleNamespace(business=shop.business, user=shop.owner))
    with pytest.raises(DatabaseError, match="finished"), transaction.atomic():
        LedgerEntry.objects.create(business=shop.business, type="expense", amount=1, date=day)


def test_bad_month_and_report_names(shop, owner_api):
    assert owner_api.get(url(shop, "periods/2026-13")).status_code == 404
    assert owner_api.get(url(shop, "reports/nothing")).status_code == 404


# --- Who sees what ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "allowed"),
    [
        ("manager", {"payments", "commissions", "cash-days", "products", "reports/stock"}),
        ("receptionist", {"payments", "commissions", "cash-days", "products"}),
        ("staff", {"commissions"}),
    ],
)
def test_money_is_private(shop, role, allowed):
    api = member(shop, role)
    paths = {
        *("payments", "commissions", "cash-days", "products", "reports/stock", "expenses"),
        *("ledger", "owed", "payouts", "reports/profit", "reports/services", "suppliers"),
    }
    if role == "manager":
        allowed = allowed | {"suppliers"}
    assert {path for path in paths if api.get(url(shop, path)).status_code == 200} == allowed


def test_a_manager_sees_money_only_if_the_owner_allows(shop, owner_api, today):
    second = Branch.objects.create(business=shop.business, name="Malqa")
    api = member(shop, "manager", branch=second)
    found = Membership.objects.get(role="manager")
    spend(owner_api, shop, 70, today, branch=shop.branch.pk)
    spend(owner_api, shop, 30, today, branch=second.pk)
    spend(owner_api, shop, 500, today)
    assert api.get(url(shop, "expenses")).status_code == 403
    changed = owner_api.patch(url(shop, f"members/{found.pk}"), {"sees_money": True})
    assert changed.data["sees_money"] is True
    # Only their branch, and never the costs all branches share.
    assert [row["amount"] for row in api.get(url(shop, "expenses")).data["results"]] == ["30.00"]
    assert report(api, shop, "profit")["summary"]["kept"] == D(-30)
    other = api.get(url(shop, "reports/profit"), {"branch": shop.branch.pk})
    assert other.status_code == 404
    assert "branch" in spend(api, shop, 5, today).data["fields"]
    assert "branch" in spend(api, shop, 5, today, branch=shop.branch.pk).data["fields"]


def test_staff_see_only_their_own_commission(shop, owner_api, client):
    other = make_staff(shop, "Huda", commission_rate=10)
    finish(owner_api, shop, visit_now(shop, client))
    assert member(shop, "staff", staff=other).get(url(shop, "commissions")).data["results"] == []
    own = member(shop, "staff", staff=shop.staff).get(url(shop, "commissions")).data["results"]
    assert [row["amount"] for row in own] == ["40.00"]
    assert len(owner_api.get(url(shop, "commissions"), {"unpaid": "true"}).data["results"]) == 1


def test_starter_plan_records_no_money(shop, owner_api, client, today):
    spend(owner_api, shop, 5, today)
    Subscription.objects.update(plan="starter")
    visit = visit_now(shop, client)
    assert pay(owner_api, shop, visit, 5).data["code"] == "plan_feature"
    assert spend(owner_api, shop, 5, today).data["code"] == "plan_feature"
    finish(owner_api, shop, visit)
    assert rows_of("commission") == []
    # What was recorded before a smaller plan can still be read.
    assert len(owner_api.get(url(shop, "expenses")).data["results"]) == 1


def test_every_report_opens_and_exports(shop, owner_api, client, today):
    from finance.reports import REPORTS, TITLES_AR

    Subscription.objects.update(plan="business")
    visit = visit_now(shop, client)
    finish(owner_api, shop, visit)
    pay(owner_api, shop, visit, 200)
    spend(owner_api, shop, 5, today)
    for name in REPORTS:
        rows = report(owner_api, shop, name)["rows"]
        assert all(set(row) <= set(TITLES_AR) for row in rows), name
        file = owner_api.get(url(shop, f"reports/{name}"), {"export": "csv"})
        lines = list(csv.reader(io.StringIO(file.content.decode("utf-8-sig"))))
        assert len([line for line in lines if line]) == (len(rows) + 1 if rows else 0), name
    Subscription.objects.update(plan="pro")
    assert owner_api.get(url(shop, "reports/branches")).data["code"] == "plan_feature"


def test_long_periods_are_refused(shop, owner_api):
    query = {"start": date(2020, 1, 1), "end": date(2026, 1, 1)}
    assert owner_api.get(url(shop, "reports/profit"), query).status_code == 400
