"""Every stock rule (docs/development/money-and-stock.md). Lock order: the visit, purchase, sale
or count first, then products, then the cash drawer."""

from collections import defaultdict
from datetime import timedelta
from decimal import ROUND_UP, Decimal

from audit.services import record
from billing.plans import has_feature
from common.exceptions import DomainError
from django.db import IntegrityError, transaction
from django.db.models import Min, Q, Sum
from django.db.models.functions import Abs
from django.utils import timezone
from finance import ledger
from finance.services import paid_status

from .models import (
    ZERO,
    BranchStock,
    Product,
    ProductSale,
    ProductSaleItem,
    Purchase,
    PurchaseItem,
    ServiceProduct,
    StockCount,
    StockCountItem,
    StockMovement,
    StockTransfer,
    StockTransferItem,
    SupplierPayment,
)
from .stock import (
    add_at_cost,
    cost_of,
    lock_products,
    move,
    remove_at_cost,
    require_kind,
    reverse_movements,
    to_packs,
    to_units,
    update_low,
)

Type = ledger.Type
Reason = StockMovement.Reason
Kind = Product.Kind
Status = Purchase.Status
WEEKS_4 = timedelta(days=28)
EXPIRY_WARNING_DAYS = 30


def _error(code, message, status=409, **fields):
    return DomainError(code, message, status=status, fields=fields)


# --- Products ---------------------------------------------------------------------------


@transaction.atomic
def add_product(business, **fields):
    product = Product.objects.create(business=business, **fields)
    BranchStock.objects.bulk_create(
        BranchStock(business=business, branch=branch, product=product)
        for branch in business.branches.all()
    )
    return product


@transaction.atomic
def change_product(product, *, access, **fields):
    product = lock_products([product])[product.pk]
    size = fields.get("units_per_pack", product.units_per_pack)
    if size != product.units_per_pack and product.movements.exists():
        # Past amounts were counted with the old size. A new size is a new product.
        raise _error("pack_size_in_use", "Add a new product for a different size.")
    prices = fields.keys() & {"sale_price", "average_cost"}
    before = {
        name: getattr(product, name) for name in prices if getattr(product, name) != fields[name]
    }
    for name, value in fields.items():
        setattr(product, name, value)
    product.save()
    if before:
        after = {name: fields[name] for name in before}
        record(access, "product.price_changed", product, before=before, after=after)
    return product


@transaction.atomic
def set_minimum(stock, min_quantity):
    product = lock_products([stock.product])[stock.product_id]
    stock = BranchStock.objects.get(pk=stock.pk)
    stock.min_quantity = min_quantity
    update_low(stock, product)
    stock.save()
    return stock


@transaction.atomic
def adjust(*, access, branch, product, reason, quantity, unit_cost=None, note=""):
    """Opening stock, waste, damage or something found, outside a count. `quantity` is in packs."""
    product = lock_products([product])[product.pk]
    if reason == Reason.OPENING:
        if product.movements.filter(branch=branch).exists():
            raise _error("already_stocked", "This product already has stock here. Count it.")
        add_at_cost(product, packs=quantity, cost=unit_cost or ZERO)
    adds = reason in (Reason.OPENING, Reason.FOUND)
    units = to_units(product, quantity if adds else -quantity)
    movement = move(product, branch=branch, units=units, reason=reason, user=access.user, note=note)
    if reason != Reason.OPENING:
        _post_waste(product, branch=branch, units=units, user=access.user)
    record(
        access,
        "stock.adjusted",
        product,
        after={"branch": branch.pk, "packs": to_packs(product, units), "reason": reason},
    )
    return movement


def _post_waste(product, *, branch, units, user):
    ledger.post(
        business=branch.business,
        branch=branch,
        type=Type.WASTE,
        amount=cost_of(product, -units),
        user=user,
    )


# --- Visits (STOCK-4) -------------------------------------------------------------------


def use_for_visit(appointment, *, user):
    """Take what the service uses. Called by `complete_visit`, in its transaction."""
    if not has_feature(appointment.business, "stock"):
        return
    links = list(
        ServiceProduct.objects.filter(service=appointment.service_id, product__is_active=True)
    )
    products = lock_products([link.product for link in links])
    cost = ZERO
    for link in links:
        product = products[link.product_id]
        cost += cost_of(product, link.units)
        move(
            product,
            branch=appointment.branch,
            units=-link.units,
            reason=Reason.USED,
            user=user,
            appointment=appointment,
        )
    ledger.post(
        business=appointment.business,
        branch=appointment.branch,
        type=Type.CONSUMABLE,
        amount=cost,
        appointment=appointment,
        staff=appointment.staff,
        user=user,
    )


# --- Selling to clients (STOCK-9) -------------------------------------------------------


@transaction.atomic
def sell(*, user, branch, items, appointment=None):
    if appointment:
        if appointment.branch_id != branch.pk:
            raise _error("wrong_branch", "This visit is at another branch.", 400)
        if appointment.status in ("pending", "cancelled", "no_show"):
            raise _error("wrong_status", "This visit did not take place.")
    products = lock_products([item["product"] for item in items])
    lines, total, cost = [], ZERO, ZERO
    for item in items:
        product, packs = products[item["product"].pk], item["quantity"]
        require_kind(product, Kind.RETAIL, Kind.BOTH)
        if product.sale_price is None:
            raise _error("no_sale_price", f"Set a price for {product.name} first.", 400)
        lines.append((product, packs))
        total += ledger.to_money(product.sale_price * packs)
        cost += product.average_cost * packs
    sale = ProductSale.objects.create(
        business=branch.business,
        branch=branch,
        appointment=appointment,
        total=total,
        payment_status=paid_status(total, ZERO, ZERO),
        sold_by=user,
    )
    for product, packs in lines:
        ProductSaleItem.objects.create(
            business=branch.business,
            sale=sale,
            product=product,
            quantity=packs,
            price=product.sale_price,
            cost=product.average_cost,
        )
        move(
            product,
            branch=branch,
            units=-to_units(product, packs),
            reason=Reason.SOLD,
            user=user,
            product_sale=sale,
        )
    ledger.post(
        business=branch.business,
        branch=branch,
        type=Type.PRODUCT_COST,
        amount=cost,
        product_sale=sale,
        user=user,
    )
    return sale


@transaction.atomic
def reverse_sale(sale, *, access, reason):
    """The product came back. Money already taken is returned first, as a refund."""
    sale = ProductSale.objects.select_for_update(of=("self",)).get(pk=sale.pk)
    if sale.reversed_at:
        raise _error("already_reversed", "This sale was already undone.")
    if sale.payment_status in ("paid", "partially_paid") and sale.payments.exists():
        raise _error("refund_first", "Give the money back first, then undo the sale.")
    reverse_movements(sale.movements.all(), user=access.user)
    for entry in ledger.not_reversed(sale.entries.filter(type=Type.PRODUCT_COST)):
        ledger.reverse(entry, user=access.user)
    sale.reversed_at = timezone.now()
    sale.save(update_fields=["reversed_at"])
    record(access, "sale.reversed", sale, before={"total": sale.total}, after={"reason": reason})
    return sale


# --- Buying (STOCK-3, STOCK-10) ---------------------------------------------------------


def _set_items(purchase, items):
    purchase.items.all().delete()
    PurchaseItem.objects.bulk_create(
        PurchaseItem(business=purchase.business, purchase=purchase, **item) for item in items
    )
    purchase._prefetched_objects_cache = {}
    if purchase.vat_amount > purchase.total:
        raise _error("vat_too_high", "VAT is part of the total, so it cannot be more.", 400)
    _set_paid_status(purchase)


@transaction.atomic
def add_purchase(*, user, branch, items, **fields):
    purchase = Purchase.objects.create(
        business=branch.business, branch=branch, created_by=user, **fields
    )
    if purchase.status == Status.ORDERED:
        purchase.ordered_at = timezone.now()
    _set_items(purchase, items)
    purchase.save()
    return purchase


def _lock_purchase(purchase, *allowed):
    purchase = Purchase.objects.select_for_update(of=("self",)).get(pk=purchase.pk)
    if allowed and purchase.status not in allowed:
        raise _error("wrong_status", "This purchase has changed. Refresh it.")
    return purchase


@transaction.atomic
def change_purchase(purchase, *, items=None, **fields):
    purchase = _lock_purchase(purchase, Status.DRAFT, Status.ORDERED, Status.RECEIVED)
    fixed = {"supplier", "vat_amount"} & fields.keys()
    if (items is not None or fixed) and (
        purchase.status == Status.RECEIVED
        or purchase.payments.exists()
        or purchase.items.filter(quantity_received__gt=0).exists()
    ):
        raise _error("already_arrived", "Part of this has arrived or is paid, so it is fixed.")
    for name, value in fields.items():
        setattr(purchase, name, value)
    if items is not None or fixed:
        if items is None:
            items = list(purchase.items.values("product_id", "quantity", "unit_cost"))
        _set_items(purchase, items)
    purchase.save()
    return purchase


@transaction.atomic
def order_purchase(purchase):
    purchase = _lock_purchase(purchase, Status.DRAFT)
    purchase.status, purchase.ordered_at = Status.ORDERED, timezone.now()
    purchase.save(update_fields=["status", "ordered_at"])
    return purchase


@transaction.atomic
def cancel_purchase(purchase):
    purchase = _lock_purchase(purchase, Status.DRAFT, Status.ORDERED)
    if purchase.items.filter(quantity_received__gt=0).exists():
        raise _error("already_arrived", "Part of this has arrived. Close the delivery instead.")
    if purchase.paid:
        raise _error("already_paid", "Record the money you got back first.")
    purchase.status = Status.CANCELLED
    purchase.save(update_fields=["status"])
    return purchase


def _net_cost(purchase, item):
    """A shop that charges VAT gets the VAT it paid back, so that part is not a cost."""
    if not purchase.business.charges_vat or not purchase.vat_amount:
        return item.unit_cost
    full = sum((to.quantity * to.unit_cost for to in purchase.items.all()), ZERO)
    return item.unit_cost * (1 - purchase.vat_amount / full) if full else item.unit_cost


def _lines(purchase, lines):
    found = {item.pk: item for item in purchase.items.select_for_update(of=("self",))}
    merged = {}
    for line in lines:
        item = found.get(line["item"])
        if item is None:
            raise _error("unknown_item", "This is not on the order.", 400)
        if item.pk in merged:
            raise _error("item_twice", "Send each item once.", 400)
        merged[item.pk] = (item, line)
    products = lock_products([item.product for item, _ in merged.values()])
    return [(item, products[item.product_id], line) for item, line in merged.values()]


@transaction.atomic
def receive_purchase(purchase, *, user, items, is_final=False):
    """Only this adds stock. A short delivery stays open, unless nothing more is coming."""
    purchase = _lock_purchase(purchase, Status.ORDERED)
    for item, product, line in _lines(purchase, items):
        packs = line["quantity"]
        if item.quantity_received + packs > item.quantity:
            raise _error("more_than_ordered", f"More {product.name} than ordered.", 400)
        add_at_cost(product, packs=packs, cost=_net_cost(purchase, item))
        move(
            product,
            branch=purchase.branch,
            units=to_units(product, packs),
            reason=Reason.RECEIVED,
            user=user,
            purchase=purchase,
            expires_on=line.get("expires_on"),
        )
        item.quantity_received += packs
        item.save(update_fields=["quantity_received"])
    arrived = [item.quantity_received >= item.quantity for item in purchase.items.all()]
    if is_final and not purchase.items.filter(quantity_received__gt=0).exists():
        raise _error("nothing_arrived", "Nothing arrived. Cancel the order instead.", 400)
    if is_final or all(arrived):
        purchase.status, purchase.received_at = Status.RECEIVED, timezone.now()
    _set_paid_status(purchase)
    purchase.save()
    return purchase


@transaction.atomic
def return_purchase(purchase, *, user, items):
    """Removes stock and lowers what we owe."""
    purchase = _lock_purchase(purchase, Status.ORDERED, Status.RECEIVED)
    for item, product, line in _lines(purchase, items):
        packs = line["quantity"]
        if item.quantity_returned + packs > item.quantity_received:
            raise _error("more_than_received", f"More {product.name} than arrived.", 400)
        remove_at_cost(product, packs=packs, cost=_net_cost(purchase, item))
        move(
            product,
            branch=purchase.branch,
            units=-to_units(product, packs),
            reason=Reason.RETURNED,
            user=user,
            purchase=purchase,
        )
        item.quantity_returned += packs
        item.save(update_fields=["quantity_returned"])
    _set_paid_status(purchase)
    purchase.save()
    return purchase


def _set_paid_status(purchase):
    purchase.payment_status = paid_status(purchase.total, max(purchase.paid, ZERO), ZERO)


@transaction.atomic
def pay_supplier(purchase, *, access, amount, paid_from, date=None, is_refund=False):
    """The only step that moves money. `is_refund` records money the supplier gave back."""
    purchase = _lock_purchase(purchase, Status.ORDERED, Status.RECEIVED)
    left = purchase.total - purchase.paid
    # A supplier can give back anything we paid, such as when an order is called off.
    limit = max(purchase.paid if is_refund else left, ZERO)
    if amount > limit:
        raise _error("too_much", f"Up to {limit} here.", 400, limit=limit)
    today = ledger.local_today(purchase.business, purchase.branch)
    date = date or today
    if date > today:
        raise _error("future_date", "Record a payment on the day it is made.", 400)
    vat = ZERO
    if purchase.business.charges_vat and purchase.vat_amount:
        full = sum((item.quantity * item.unit_cost for item in purchase.items.all()), ZERO)
        vat = ledger.to_money(purchase.vat_amount * amount / full)
    sign = -1 if is_refund else 1
    payment = SupplierPayment.objects.create(
        business=purchase.business,
        purchase=purchase,
        amount=sign * amount,
        paid_from=paid_from,
        date=date,
        recorded_by=access.user,
    )
    ledger.post(
        business=purchase.business,
        branch=purchase.branch,
        type=Type.PURCHASE,
        amount=sign * amount,
        vat=sign * vat,
        date=date,
        method=paid_from,
        supplier_payment=payment,
        user=access.user,
    )
    _set_paid_status(purchase)
    purchase.save(update_fields=["payment_status"])
    record(
        access,
        "purchase.paid",
        purchase,
        after={"amount": payment.amount, "paid_from": paid_from},
    )
    return purchase


def suggested_order(branch):
    """Enough for 4 weeks at the pace of the last 4, minus the shelf and what is coming."""
    now = timezone.now()
    stock = (
        BranchStock.objects.filter(branch=branch, product__is_active=True)
        .exclude(product__kind=Kind.TOOL)
        .select_related("product")
        .order_by("product__name")
    )
    movements = StockMovement.objects.filter(branch=branch)
    used = dict(
        movements.filter(reason__in=[Reason.USED, Reason.SOLD], created_at__gt=now - WEEKS_4)
        .values("product")
        .annotate(n=-Sum("units"))
        .values_list("product", "n")
    )
    first = movements.values("product").annotate(n=Min("created_at"))
    first = dict(first.values_list("product", "n"))
    coming = defaultdict(Decimal)
    last = {}
    bought = PurchaseItem.objects.filter(
        purchase__branch=branch, purchase__status__in=[Status.ORDERED, Status.RECEIVED]
    )
    for item in bought.select_related("purchase__supplier").order_by("created_at"):
        last[item.product_id] = item
        if item.purchase.status == Status.ORDERED:
            coming[item.product_id] += item.quantity - item.quantity_received
    rows = []
    for row in stock:
        product = row.product
        shelf = to_packs(product, row.units)
        enough_data = product.pk in first and first[product.pk] <= now - WEEKS_4
        pace = to_packs(product, used.get(product.pk, ZERO))
        target = max(pace, row.min_quantity) if enough_data else row.min_quantity
        packs = (target - shelf - coming[product.pk]).quantize(Decimal(1), ROUND_UP)
        if packs <= 0:
            continue
        bought_last = last.get(product.pk)
        rows.append(
            {
                "product": product.pk,
                "name": product.name,
                "pack_unit": product.pack_unit,
                "quantity": packs,
                "on_shelf": shelf,
                "coming": coming[product.pk],
                "used_in_4_weeks": pace,
                "enough_data": enough_data,
                "supplier": bought_last and bought_last.purchase.supplier_id,
                "supplier_name": (
                    bought_last.purchase.supplier.name
                    if bought_last and bought_last.purchase.supplier
                    else ""
                ),
                "unit_cost": bought_last.unit_cost if bought_last else None,
            }
        )
    return rows


def expiring(stock_rows, *, days=EXPIRY_WARNING_DAYS):
    """Deliveries that may still be on the shelf and expire soon. The oldest is used first."""
    found = []
    for row in stock_rows:
        limit = ledger.local_today(row.branch.business, row.branch) + timedelta(days=days)
        left = row.units
        deliveries = StockMovement.objects.filter(
            product=row.product_id, branch=row.branch_id, units__gt=0, reverses=None
        ).order_by("-created_at")
        for delivery in deliveries.iterator():
            if left <= 0:
                break
            units = min(left, delivery.units)
            left -= units
            if delivery.expires_on and delivery.expires_on <= limit:
                found.append((row, delivery.expires_on, to_packs(row.product, units)))
    return sorted(found, key=lambda item: item[1])


# --- Counting (STOCK-5) -----------------------------------------------------------------


@transaction.atomic
def start_count(*, user, branch, scope="all", category=None):
    products = Product.objects.filter(business=branch.business, is_active=True)
    if scope == "category":
        products = products.filter(category=category)
    elif scope == "most_different":
        wrong = Sum(
            Abs("movements__units"),
            filter=Q(movements__branch=branch, movements__count__isnull=False),
        )
        products = products.annotate(wrong=wrong).filter(wrong__gt=0).order_by("-wrong")[:10]
    products = list(products)
    if not products:
        raise _error("nothing_to_count", "There are no products to count here.", 400)
    try:
        with transaction.atomic():
            count = StockCount.objects.create(business=branch.business, branch=branch, user=user)
    except IntegrityError:
        raise _error("count_open", "A count is already open here. Finish it first.") from None
    StockCountItem.objects.bulk_create(
        StockCountItem(business=branch.business, count=count, product=product)
        for product in products
    )
    return count


def _lock_count(count, *allowed):
    count = StockCount.objects.select_for_update(of=("self",)).get(pk=count.pk)
    if count.status not in allowed:
        raise _error("wrong_status", "This count has changed. Refresh it.")
    return count


@transaction.atomic
def type_count(count, items):
    """Save what is on the shelf, beside what we expected at this moment."""
    count = _lock_count(count, StockCount.Status.COUNTING)
    rows = {row.product_id: row for row in count.items.all()}
    if any(item["product"].pk not in rows for item in items):
        raise _error("unknown_item", "This product is not in the count.", 400)
    products = lock_products([item["product"] for item in items])
    shelf = dict(
        BranchStock.objects.filter(branch=count.branch, product__in=products).values_list(
            "product", "units"
        )
    )
    for item in items:
        product = products[item["product"].pk]
        row = rows[product.pk]
        row.expected_units = shelf.get(product.pk, ZERO)
        row.counted_units = to_units(product, item["counted"])
        row.save(update_fields=["expected_units", "counted_units"])
    return count


@transaction.atomic
def review_count(count):
    """Stop typing and show the differences."""
    count = _lock_count(count, StockCount.Status.COUNTING)
    if not count.items.exclude(counted_units=None).exists():
        raise _error("nothing_counted", "Type at least one number first.", 400)
    count.status = StockCount.Status.REVIEW
    count.save(update_fields=["status"])
    return count


@transaction.atomic
def save_count(count, *, access, reasons):
    count = _lock_count(count, StockCount.Status.REVIEW)
    reasons = {item["product"].pk: item["reason"] for item in reasons}
    different = [
        row
        for row in count.items.exclude(counted_units=None).select_related("product")
        if row.counted_units != row.expected_units
    ]
    missing = [str(row.product_id) for row in different if row.product_id not in reasons]
    if missing:
        raise _error("reason_needed", "Choose a reason for each difference.", 400, products=missing)
    products = lock_products([row.product for row in different])
    for row in different:
        product, units = products[row.product_id], row.counted_units - row.expected_units
        row.reason = reasons[row.product_id]
        row.save(update_fields=["reason"])
        move(
            product,
            branch=count.branch,
            units=units,
            reason=row.reason,
            user=access.user,
            count=count,
        )
        _post_waste(product, branch=count.branch, units=units, user=access.user)
    count.status, count.saved_at = StockCount.Status.SAVED, timezone.now()
    count.save(update_fields=["status", "saved_at"])
    record(access, "stock.counted", count, after={"differences": len(different)})
    return count


@transaction.atomic
def cancel_count(count):
    count = _lock_count(count, StockCount.Status.COUNTING, StockCount.Status.REVIEW)
    count.status = StockCount.Status.CANCELLED
    count.save(update_fields=["status"])
    return count


# --- Between branches (STOCK-7) ---------------------------------------------------------


@transaction.atomic
def transfer(*, user, from_branch, to_branch, items):
    if from_branch == to_branch:
        raise _error("same_branch", "Choose two different branches.", 400)
    made = StockTransfer.objects.create(
        business=from_branch.business, from_branch=from_branch, to_branch=to_branch, user=user
    )
    products = lock_products([item["product"] for item in items])
    for item in items:
        product, packs = products[item["product"].pk], item["quantity"]
        StockTransferItem.objects.create(
            business=made.business, transfer=made, product=product, quantity=packs
        )
        for branch, sign in ((from_branch, -1), (to_branch, 1)):
            move(
                product,
                branch=branch,
                units=sign * to_units(product, packs),
                reason=Reason.TRANSFER,
                user=user,
                transfer=made,
            )
    return made
