"""Acceptance tests of docs/development/money-and-stock.md: stock."""

from datetime import timedelta
from decimal import Decimal

import pytest
from audit.models import AuditLog
from billing.models import Subscription
from bookings.models import Appointment, Service
from businesses.models import Branch
from django.db import DatabaseError, transaction
from django.db.models import Sum
from django.utils import timezone
from finance import ledger
from finance.models import LedgerEntry
from inventory.models import BranchStock, Product, ServiceProduct, StockMovement
from inventory.tasks import send_shop_alerts

from .conftest import make_client, member, signed_in, url, visit_now
from .test_booking import run_together
from .test_money import D, finish, pay, report, rows_of


@pytest.fixture(autouse=True)
def pro(shop):
    Subscription.objects.update(plan="pro", status="active")


@pytest.fixture
def today(shop):
    return ledger.local_today(shop.business)


def add_product(api, shop, name="Shampoo", **extra):
    body = {"name": name, "units_per_pack": 1000, **extra}
    made = api.post(url(shop, "products"), body)
    assert made.status_code == 201, made.data
    return Product.objects.get(pk=made.data["id"])


def stock_up(api, shop, product, quantity, unit_cost=0, reason="opening", branch=None):
    body = {
        "branch": (branch or shop.branch).pk,
        "product": product.pk,
        "reason": reason,
        "quantity": quantity,
        "unit_cost": unit_cost,
    }
    return api.post(url(shop, "stock-movements"), body)


def shelf(product, branch=None):
    found = BranchStock.objects.filter(product=product)
    found = found.filter(branch=branch) if branch else found
    [row] = found
    moved = StockMovement.objects.filter(product=product, branch=row.branch)
    assert row.units == (moved.aggregate(n=Sum("units"))["n"] or 0)  # always the sum
    return row.units / product.units_per_pack


def uses(shop, product, units):
    return ServiceProduct.objects.create(
        business=shop.business, service=shop.service, product=product, units=units
    )


def buy(api, shop, product, quantity, unit_cost, **extra):
    items = [{"product": product.pk, "quantity": quantity, "unit_cost": unit_cost}]
    body = {"branch": shop.branch.pk, "items": items, **extra}
    made = api.post(url(shop, "purchases"), body)
    assert made.status_code == 201, made.data
    return made.data


def arrive(api, shop, purchase, quantity, **extra):
    line = {"item": purchase["items"][0]["id"], "quantity": quantity}
    if "expires_on" in extra:
        line["expires_on"] = extra.pop("expires_on")
    return api.post(url(shop, f"purchases/{purchase['id']}/receive"), {"items": [line], **extra})


def pay_bill(api, shop, purchase, amount, **extra):
    body = {"amount": amount, "paid_from": "bank", **extra}
    return api.post(url(shop, f"purchases/{purchase['id']}/payments"), body)


# --- Visits -----------------------------------------------------------------------------


def test_fifty_haircuts_take_exactly_one_bottle(shop, owner_api, client):
    product = add_product(owner_api, shop)
    stock_up(owner_api, shop, product, 1, 35)
    uses(shop, product, 20)
    visit = visit_now(shop, client)
    for _ in range(50):
        finish(owner_api, shop, visit)
        Appointment.objects.update(status="confirmed", checked_in_at=None)
        visit.ticket.__class__.objects.update(scanned_at=None)
    assert shelf(product) == 0
    assert sum(rows_of("consumable")) == D(35)


def test_completing_twice_takes_stock_once_and_reversing_returns_it(shop, owner_api, client):
    product = add_product(owner_api, shop)
    stock_up(owner_api, shop, product, 2, 100)
    uses(shop, product, 350)
    visit = visit_now(shop, client)
    finish(owner_api, shop, visit)
    owner_api.post(url(shop, f"appointments/{visit.pk}/complete"))
    assert shelf(product) == D("1.65") and rows_of("consumable") == [D(35)]
    owner_api.post(url(shop, f"appointments/{visit.pk}/reverse"), {"reason": "Mistake"})
    assert shelf(product) == 2
    assert report(owner_api, shop, "profit")["summary"]["kept"] == 0


def test_stock_below_zero_never_blocks_a_visit(shop, owner_api, client):
    product = add_product(owner_api, shop)
    uses(shop, product, 500)
    finish(owner_api, shop, visit_now(shop, client))
    assert shelf(product) == D("-0.5")
    assert owner_api.get(url(shop, "products"), {"low": "1"}).data["results"][0]["stock"][0][
        "is_low"
    ]


@pytest.mark.django_db(transaction=True)
def test_many_visits_at_once_lose_no_stock(shop, owner_api):
    products = [add_product(owner_api, shop, f"P{n}") for n in range(3)]
    for product in products:
        stock_up(owner_api, shop, product, 1, 10)
        uses(shop, product, 100)
    visits = []
    from .conftest import make_staff

    for n in range(6):
        staff = make_staff(shop, f"S{n}")
        visits.append(visit_now(shop, make_client(f"+96650000004{n}"), staff=staff))
    owner = shop.owner
    run_together([lambda v=v: finish(signed_in(owner), shop, v) for v in visits])
    assert [shelf(product) for product in products] == [D("0.4")] * 3


# --- Service margin ---------------------------------------------------------------------


def test_service_margin_example(shop, owner_api, client, today):
    """200 − 35 − 40 − 25 = 100, which is 50%."""
    product = add_product(owner_api, shop)
    stock_up(owner_api, shop, product, 1, 100)
    uses(shop, product, 350)
    [row] = report(owner_api, shop, "services")["rows"]
    assert row["running_costs"] is None and row["profit"] == D(125)
    # A full last month: 4 visits of 60 minutes, and 100 of expenses.
    start = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    noon = timezone.now().replace(year=start.year, month=start.month, day=1, hour=9)
    for n in range(4):
        visit = visit_now(shop, make_client(f"+96650000005{n}"), status="completed")
        moment = noon + timedelta(days=n)
        Appointment.objects.filter(pk=visit.pk).update(
            completed_at=moment,
            start_at=moment,
            end_at=moment + timedelta(hours=1),
            blocked_until=moment + timedelta(hours=1),
        )
    body = {"amount": 100, "date": start, "kind": "rent"}
    assert owner_api.post(url(shop, "expenses"), body).status_code == 201
    [row] = report(owner_api, shop, "services")["rows"]
    parts = ("products_used", "commission", "running_costs", "profit", "percent")
    assert [row[name] for name in parts] == [35, 40, 25, 100, 50]


# --- Buying -----------------------------------------------------------------------------


def test_received_but_unpaid(shop, owner_api):
    product = add_product(owner_api, shop)
    bill = buy(owner_api, shop, product, 10, 20)
    assert shelf(product) == 0 and not LedgerEntry.objects.exists()
    done = arrive(owner_api, shop, bill, 10).data
    assert (done["status"], done["payment_status"], done["owed"]) == (
        "received",
        "unpaid",
        "200.00",
    )
    assert shelf(product) == 10
    assert report(owner_api, shop, "cash-movement")["summary"]["total"] == 0
    assert owner_api.get(url(shop, "owed")).data["purchases_total"] == "200.00"
    paid = pay_bill(owner_api, shop, bill, 150).data
    assert (paid["payment_status"], paid["owed"]) == ("partially_paid", "50.00")
    assert report(owner_api, shop, "cash-movement")["summary"]["total"] == D(-150)
    assert report(owner_api, shop, "profit")["summary"]["kept"] == 0
    assert pay_bill(owner_api, shop, bill, 51).data["code"] == "too_much"


def test_buy_100_use_35(shop, owner_api, client):
    product = add_product(owner_api, shop)
    bill = buy(owner_api, shop, product, 1, 100)
    pay_bill(owner_api, shop, bill, 100)
    arrive(owner_api, shop, bill, 1)
    uses(shop, product, 350)
    shop.staff.commission_rate = 0
    shop.staff.save()
    finish(owner_api, shop, visit_now(shop, client, commission_rate=0))
    assert report(owner_api, shop, "profit")["summary"]["kept"] == D(-35)
    assert report(owner_api, shop, "cash-movement")["summary"]["total"] == D(-100)


def test_short_delivery_stays_open(shop, owner_api):
    product = add_product(owner_api, shop)
    bill = buy(owner_api, shop, product, 10, 20)
    assert arrive(owner_api, shop, bill, 4).data["status"] == "ordered"
    assert owner_api.post(url(shop, f"purchases/{bill['id']}/cancel")).data["code"] == (
        "already_arrived"
    )
    assert arrive(owner_api, shop, bill, 7).data["code"] == "more_than_ordered"
    done = arrive(owner_api, shop, bill, 3, is_final=True).data
    assert (done["status"], done["total"]) == ("received", "140.00") and shelf(product) == 7


def test_average_cost(shop, owner_api):
    product = add_product(owner_api, shop)
    stock_up(owner_api, shop, product, 10, 20)
    arrive(owner_api, shop, buy(owner_api, shop, product, 30, 40), 30)
    product.refresh_from_db()
    assert product.average_cost == 35
    # With nothing on the shelf, the new cost replaces the old one.
    stock_up(owner_api, shop, product, 41, reason="missing")
    arrive(owner_api, shop, buy(owner_api, shop, product, 1, 50), 1)
    product.refresh_from_db()
    assert product.average_cost == 50


def test_return_lowers_stock_and_debt(shop, owner_api):
    product = add_product(owner_api, shop)
    stock_up(owner_api, shop, product, 10, 20)
    bill = buy(owner_api, shop, product, 10, 40)
    arrive(owner_api, shop, bill, 10)
    pay_bill(owner_api, shop, bill, 400)
    path = url(shop, f"purchases/{bill['id']}/return")
    line = {"item": bill["items"][0]["id"], "quantity": 10}
    assert owner_api.post(path, {"items": [line]}).data["total"] == "0.00"
    product.refresh_from_db()
    assert shelf(product) == 10 and product.average_cost == 20
    assert owner_api.post(path, {"items": [line]}).data["code"] == "more_than_received"
    pay_bill(owner_api, shop, bill, 400, is_refund=True)
    assert report(owner_api, shop, "cash-movement")["summary"]["total"] == 0


def test_vat_paid_on_stock_is_not_a_cost(shop, owner_api):
    shop.business.charges_vat = True
    shop.business.save()
    product = add_product(owner_api, shop)
    bill = buy(owner_api, shop, product, 1, 115, vat_amount=15)
    arrive(owner_api, shop, bill, 1)
    pay_bill(owner_api, shop, bill, 115)
    product.refresh_from_db()
    assert product.average_cost == 100
    assert report(owner_api, shop, "vat")["summary"]["paid"] == D(15)


def test_a_retried_delivery_counts_once(shop, owner_api):
    product = add_product(owner_api, shop)
    bill = buy(owner_api, shop, product, 10, 20)
    body = {"items": [{"item": bill["items"][0]["id"], "quantity": 4}]}
    for _ in range(2):
        path = url(shop, f"purchases/{bill['id']}/receive")
        assert owner_api.post(path, body, headers={"Idempotency-Key": "k"}).status_code == 200
    assert shelf(product) == 4


def test_changing_a_purchase(shop, owner_api):
    product = add_product(owner_api, shop)
    bill = buy(owner_api, shop, product, 10, 20, status="draft")
    path = url(shop, f"purchases/{bill['id']}")
    items = [{"product": product.pk, "quantity": 5, "unit_cost": 20}]
    changed = owner_api.patch(path, {"items": items, "status": "ordered"}).data
    assert (changed["total"], changed["status"]) == ("100.00", "draft")
    assert owner_api.post(f"{path}/order").data["status"] == "ordered"
    arrive(owner_api, shop, changed, 1)
    assert owner_api.patch(path, {"items": items}).data["code"] == "already_arrived"
    assert owner_api.patch(path, {"due_date": "2027-01-01"}).data["due_date"] == "2027-01-01"


def test_reception_ticks_a_delivery_without_prices(shop, owner_api):
    product = add_product(owner_api, shop)
    bill = buy(owner_api, shop, product, 10, 21)
    desk = member(shop, "receptionist")
    seen = desk.get(url(shop, f"purchases/{bill['id']}"))
    assert "21.0" not in seen.content.decode()
    assert not {"total", "invoice_photo"} & seen.data.keys()
    assert "average_cost" not in desk.get(url(shop, "products")).data["results"][0]
    assert arrive(desk, shop, bill, 10).status_code == 200
    assert pay_bill(desk, shop, bill, 1).status_code == 403


def test_suggested_order(shop, owner_api):
    product = add_product(owner_api, shop)
    stock_up(owner_api, shop, product, 3, 10)
    row = BranchStock.objects.get()
    owner_api.patch(url(shop, f"shelves/{row.pk}"), {"min_quantity": 5})
    path, query = url(shop, "purchases/suggested"), {"branch": shop.branch.pk}
    [found] = owner_api.get(path, query).data
    assert (D(found["quantity"]), found["enough_data"]) == (2, False)
    buy(owner_api, shop, product, 1, 10)
    assert D(owner_api.get(path, query).data[0]["quantity"]) == 1
    # Four weeks later the pace decides: 12 used, 3 on the shelf, 1 coming.
    old = timezone.now() - timedelta(days=40)
    fields = {"business": shop.business, "branch": shop.branch, "product": product}
    for units, reason, moment in ((12000, "opening", old), (-12000, "used", timezone.now())):
        movement = StockMovement(**fields, units=units, reason=reason)
        StockMovement.created_at.field.auto_now_add = False
        movement.created_at = moment
        movement.save()
        StockMovement.created_at.field.auto_now_add = True
    [found] = owner_api.get(path, query).data
    assert (D(found["quantity"]), found["enough_data"]) == (8, True)
    assert owner_api.get(path).status_code == 400


def test_expiry_assumes_the_oldest_goes_first(shop, owner_api, client, today):
    product = add_product(owner_api, shop)
    soon, later = today + timedelta(days=10), today + timedelta(days=20)
    for day in (soon, later):
        arrive(owner_api, shop, buy(owner_api, shop, product, 1, 10), 1, expires_on=day)
    path = url(shop, "products/expiring")
    assert [row["expires_on"] for row in owner_api.get(path).data] == [str(soon), str(later)]
    uses(shop, product, 1000)
    finish(owner_api, shop, visit_now(shop, client))
    assert [row["expires_on"] for row in owner_api.get(path).data] == [str(later)]
    assert owner_api.get(path, {"days": 5}).data == []


# --- Selling ----------------------------------------------------------------------------


def sell(api, shop, product, quantity=1, **extra):
    items = [{"product": product.pk, "quantity": quantity}]
    body = {"branch": shop.branch.pk, "items": items, **extra}
    return api.post(url(shop, "product-sales"), body)


def test_selling_a_product(shop, owner_api, client):
    product = add_product(owner_api, shop, kind="retail", sale_price=80)
    stock_up(owner_api, shop, product, 5, 50)
    visit = visit_now(shop, client)
    desk = member(shop, "receptionist")
    sold = sell(desk, shop, product, 2, appointment=visit.pk, method="card").data
    assert (sold["total"], sold["payment_status"]) == ("160.00", "paid") and shelf(product) == 3
    assert report(owner_api, shop, "profit")["summary"]["kept"] == D(60)
    # The visit itself is still to be paid.
    visit.refresh_from_db()
    assert visit.payment_status == "unpaid"
    undo = url(shop, f"product-sales/{sold['id']}/undo")
    assert desk.post(undo, {"reason": "x"}).status_code == 403
    assert owner_api.post(undo, {"reason": "Returned"}).data["code"] == "refund_first"
    refund = {"kind": "refund", "method": "card", "amount": 160}
    path = url(shop, f"product-sales/{sold['id']}/payments")
    assert desk.post(path, refund).status_code == 403
    assert owner_api.post(path, refund).status_code == 201
    assert owner_api.post(undo, {"reason": "Returned"}).data["reversed_at"]
    assert shelf(product) == 5 and report(owner_api, shop, "profit")["summary"]["kept"] == 0


def test_only_products_for_sale_are_sold(shop, owner_api):
    assert sell(owner_api, shop, add_product(owner_api, shop)).data["code"] == "wrong_product_type"
    unpriced = add_product(owner_api, shop, "Oil", kind="both")
    assert sell(owner_api, shop, unpriced).data["code"] == "no_sale_price"


def test_unpaid_sale_is_owed_to_us(shop, owner_api):
    product = add_product(owner_api, shop, kind="retail", sale_price=80)
    sell(owner_api, shop, product)
    assert owner_api.get(url(shop, "owed")).data["clients_owe_us"] == "80.00"
    assert rows_of("income") == []


# --- Counting and moving ----------------------------------------------------------------


def test_count_allows_for_visits_meanwhile(shop, owner_api, client):
    product = add_product(owner_api, shop)
    other = add_product(owner_api, shop, "Oil")
    stock_up(owner_api, shop, product, 10, 20)
    count = owner_api.post(url(shop, "stock-counts"), {"branch": shop.branch.pk}).data
    path = url(shop, f"stock-counts/{count['id']}")
    typed = owner_api.put(f"{path}/items", {"items": [{"product": product.pk, "counted": 8}]})
    assert "10.0" not in typed.content.decode()  # the expected number stays hidden
    uses(shop, product, 1000)
    finish(owner_api, shop, visit_now(shop, client))
    shown = {row["product"]: row for row in owner_api.post(f"{path}/review").data["items"]}
    assert D(shown[str(product.pk)]["expected"]) == 10
    assert shown[str(other.pk)]["counted"] is None
    assert owner_api.post(f"{path}/save", {}).data["code"] == "reason_needed"
    reasons = [{"product": product.pk, "reason": "missing"}]
    assert owner_api.post(f"{path}/save", {"reasons": reasons}).data["status"] == "saved"
    assert shelf(product) == 7 and rows_of("waste") == [D(40)]
    assert owner_api.post(f"{path}/save", {"reasons": reasons}).data["code"] == "wrong_status"


def test_one_count_at_a_time(shop, owner_api):
    path, body = url(shop, "stock-counts"), {"branch": shop.branch.pk}
    assert owner_api.post(path, body).data["code"] == "nothing_to_count"
    product = add_product(owner_api, shop)
    first = owner_api.post(path, body).data["id"]
    assert owner_api.post(path, body).data["code"] == "count_open"
    owner_api.post(f"{path}/{first}/cancel")
    assert owner_api.post(path, {**body, "scope": "most_different"}).data["code"] == (
        "nothing_to_count"
    )
    again = owner_api.post(path, body).data["id"]
    owner_api.put(f"{path}/{again}/items", {"items": [{"product": product.pk, "counted": 2}]})
    owner_api.post(f"{path}/{again}/review")
    reasons = [{"product": product.pk, "reason": "found"}]
    owner_api.post(f"{path}/{again}/save", {"reasons": reasons})
    assert len(owner_api.post(path, {**body, "scope": "most_different"}).data["items"]) == 1


def test_waste_is_a_cost_and_is_logged(shop, owner_api):
    product = add_product(owner_api, shop)
    stock_up(owner_api, shop, product, 2, 30)
    assert stock_up(owner_api, shop, product, 1).data["code"] == "already_stocked"
    stock_up(owner_api, shop, product, 1, reason="damaged")
    assert shelf(product) == 1 and rows_of("waste") == [D(30)]
    stock_up(owner_api, shop, product, 1, reason="found")
    assert sum(rows_of("waste")) == 0
    actions = [row["action"] for row in owner_api.get(url(shop, "activity")).data["results"]]
    assert actions.count("stock.adjusted") == 3


def test_transfer_between_branches(shop, owner_api):
    second = Branch.objects.create(business=shop.business, name="Malqa")
    product = add_product(owner_api, shop)
    stock_up(owner_api, shop, product, 5, 10)
    items = [{"product": product.pk, "quantity": 2}]
    body = {"from_branch": shop.branch.pk, "to_branch": second.pk, "items": items}
    path = url(shop, "stock-transfers")
    assert owner_api.post(path, body).data["code"] == "plan_feature"
    Subscription.objects.update(plan="business")
    assert owner_api.post(path, body).status_code == 201
    assert (shelf(product, shop.branch), shelf(product, second)) == (3, 2)
    assert not LedgerEntry.objects.exists()
    assert owner_api.post(path, {**body, "to_branch": shop.branch.pk}).data["code"] == "same_branch"
    # A manager needs both branches to move stock between them.
    api = member(shop, "manager", branch=second)
    assert "from_branch" in api.post(path, body).data["fields"]


# --- Rules ------------------------------------------------------------------------------


def test_pack_size_is_fixed_once_used(shop, owner_api):
    product = add_product(owner_api, shop)
    path = url(shop, f"products/{product.pk}")
    assert owner_api.patch(path, {"units_per_pack": 500}).status_code == 200
    stock_up(owner_api, shop, product, 1)
    assert owner_api.patch(path, {"units_per_pack": 250}).data["code"] == "pack_size_in_use"


def test_price_changes_are_logged(shop, owner_api):
    path = url(shop, f"products/{add_product(owner_api, shop, sale_price=80).pk}")
    owner_api.patch(path, {"name": "New name", "sale_price": 80})
    assert not AuditLog.objects.exists()
    owner_api.patch(path, {"sale_price": 90})
    [log] = AuditLog.objects.all()
    assert (log.action, D(log.before["sale_price"])) == ("product.price_changed", 80)


def test_stock_history_is_final(shop, owner_api):
    stock_up(owner_api, shop, add_product(owner_api, shop), 1)
    with pytest.raises(DatabaseError, match="cannot be changed"), transaction.atomic():
        StockMovement.objects.update(units=5)


def test_what_a_service_uses(shop, owner_api):
    product, tool = add_product(owner_api, shop), add_product(owner_api, shop, "Dryer", kind="tool")
    body = {"service": shop.service.pk, "product": product.pk, "units": 20}
    path = url(shop, "service-products")
    assert owner_api.post(path, body).status_code == 201
    assert "product" in owner_api.post(path, body).data["fields"]
    assert "product" in owner_api.post(path, {**body, "product": tool.pk}).data["fields"]


def test_other_shops_records_are_refused(shop, other_shop, owner_api):
    foreign = Product.objects.create(business=other_shop.business, name="Theirs")
    assert "product" in stock_up(owner_api, shop, foreign, 1).data["fields"]
    assert owner_api.get(url(shop, f"products/{foreign.pk}")).status_code == 404
    service = Service.objects.get(business=other_shop.business)
    body = {"service": service.pk, "product": add_product(owner_api, shop).pk, "units": 1}
    assert "service" in owner_api.post(url(shop, "service-products"), body).data["fields"]


def test_clients_never_see_products(shop, owner_api, client, client_api):
    product = add_product(owner_api, shop, "SecretBrand", kind="retail", sale_price=80)
    visit = visit_now(shop, client)
    sell(owner_api, shop, product, appointment=visit.pk)
    pay(owner_api, shop, visit, 10)
    for path in (f"me/appointments/{visit.pk}", f"public/businesses/{shop.business.slug}/services"):
        assert "SecretBrand" not in client_api.get(f"/v1/{path}").content.decode()
    assert client_api.get(url(shop, "products")).status_code == 403


# --- The daily email --------------------------------------------------------------------


def test_daily_email_says_each_thing_once(shop, owner_api, mailoutbox, today):
    shop.owner.language = "en"
    shop.owner.save()
    send_shop_alerts()
    assert mailoutbox == []
    product = add_product(owner_api, shop)
    stock_up(owner_api, shop, product, 3, 10)
    owner_api.patch(url(shop, f"shelves/{BranchStock.objects.get().pk}"), {"min_quantity": 3})
    send_shop_alerts()
    send_shop_alerts()
    assert ["Running low: Shampoo" in mail.body for mail in mailoutbox] == [True]
    # Restocked, then low again: that is news.
    stock_up(owner_api, shop, product, 1, reason="found")
    stock_up(owner_api, shop, product, 2, reason="waste")
    send_shop_alerts()
    assert len(mailoutbox) == 2
    bill = buy(owner_api, shop, product, 5, 10, due_date=str(today + timedelta(days=3)))
    send_shop_alerts()
    assert len(mailoutbox) == 2  # nothing arrived yet, so nothing is owed
    arrive(owner_api, shop, bill, 5, expires_on=today + timedelta(days=30))
    send_shop_alerts()
    assert "50.00 SAR" in mailoutbox[2].body and "expires" in mailoutbox[2].body


def test_quantities_are_exact(shop, owner_api, client):
    """A third of a pack, three times, is a pack."""
    product = add_product(owner_api, shop, units_per_pack=3, use_unit="piece")
    stock_up(owner_api, shop, product, 1, 10)
    uses(shop, product, Decimal(1))
    visit = visit_now(shop, client)
    for _ in range(3):
        finish(owner_api, shop, visit)
        Appointment.objects.update(status="confirmed", checked_in_at=None)
        visit.ticket.__class__.objects.update(scanned_at=None)
    assert shelf(product) == 0
