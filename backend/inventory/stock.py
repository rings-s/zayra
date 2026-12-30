"""The only code that changes a shelf: one movement, and the saved total beside it."""

from common.exceptions import DomainError
from django.db.models import Sum
from django.utils import timezone

from .models import ZERO, BranchStock, Product, StockMovement


def lock_products(products):
    """Always in the same order, so two visits can never wait for each other."""
    ids = {product.pk for product in products}
    locked = Product.objects.select_for_update(no_key=True, of=("self",)).filter(pk__in=ids)
    return {product.pk: product for product in locked.order_by("pk")}


def to_units(product, packs):
    return (packs * product.units_per_pack).quantize(ZERO.scaleb(-4))


def to_packs(product, units):
    return (units / product.units_per_pack).quantize(ZERO.scaleb(-4))


def cost_of(product, units):
    return units * product.average_cost / product.units_per_pack


def update_low(stock, product):
    """Low from the moment it reaches the minimum until it is restocked, so we alert once."""
    if stock.units > to_units(product, stock.min_quantity):
        stock.low_since = stock.low_alerted_at = None
    elif stock.low_since is None:
        stock.low_since = timezone.now()


def move(product, *, branch, units, reason, user=None, **source):
    """Call with the product locked. Stock may go below zero: the visit really happened."""
    stock, _ = BranchStock.objects.get_or_create(
        branch=branch, product=product, defaults={"business_id": product.business_id}
    )
    stock.units += units
    update_low(stock, product)
    stock.save()
    return StockMovement.objects.create(
        business_id=product.business_id,
        branch=branch,
        product=product,
        units=units,
        reason=reason,
        user=user,
        **source,
    )


def total_units(product):
    return product.stock.aggregate(n=Sum("units"))["n"] or ZERO


def add_at_cost(product, *, packs, cost):
    """Moving average. Call before the movement that adds the packs."""
    old = total_units(product) / product.units_per_pack
    if old <= 0:
        product.average_cost = cost
    else:
        product.average_cost = (old * product.average_cost + packs * cost) / (old + packs)
    product.save(update_fields=["average_cost"])
    product.refresh_from_db(fields=["average_cost"])


def remove_at_cost(product, *, packs, cost):
    """A return leaves at the price it came in. Call before the movement."""
    old = total_units(product) / product.units_per_pack
    left = old - packs
    value = old * product.average_cost - packs * cost
    if left > 0 and value >= 0:
        product.average_cost = value / left
        product.save(update_fields=["average_cost"])
        product.refresh_from_db(fields=["average_cost"])


def reverse_movements(movements, *, user):
    movements = list(movements.filter(reverses=None, reversed_by=None).select_related("branch"))
    products = lock_products([movement.product for movement in movements])
    for movement in movements:
        move(
            products[movement.product_id],
            branch=movement.branch,
            units=-movement.units,
            reason=movement.reason,
            user=user,
            reverses=movement,
            appointment_id=movement.appointment_id,
            product_sale_id=movement.product_sale_id,
        )


def require_kind(product, *kinds):
    if product.kind not in kinds:
        raise DomainError(
            "wrong_product_type", f"{product.name} is not set up for this.", status=400
        )
