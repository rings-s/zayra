"""Private stock. Nothing here is ever shown to clients.

Quantities are stored in use units (ml), so 50 haircuts at 20 ml are exactly one bottle of
1,000 ml. The API speaks in packs (bottles).
"""

from decimal import Decimal

from common.models import BusinessModel
from common.private_files import private_storage
from common.uploads import RandomName, validate_image
from django.contrib.postgres.fields import ArrayField
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q
from finance.ledger import to_money
from finance.models import PaidFrom, money

ZERO = Decimal(0)
SMALLEST = [MinValueValidator(Decimal("0.0001"))]


def stock_number(**extra):
    return models.DecimalField(max_digits=16, decimal_places=4, **extra)


class Paid(models.TextChoices):
    UNPAID = "unpaid"
    PARTIALLY_PAID = "partially_paid"
    PAID = "paid"
    REFUNDED = "refunded"


class ProductCategory(BusinessModel):
    name = models.CharField(max_length=60)

    class Meta:
        verbose_name_plural = "product categories"
        constraints = [
            models.UniqueConstraint(fields=["business", "name"], name="unique_product_category")
        ]

    def __str__(self):
        return self.name


class Product(BusinessModel):
    class Kind(models.TextChoices):
        SERVICE = "service"
        RETAIL = "retail"
        BOTH = "both"
        TOOL = "tool"

    name = models.CharField(max_length=120)
    sku = models.CharField(max_length=60, blank=True, help_text="Barcode.")
    category = models.ForeignKey(
        ProductCategory, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    kind = models.CharField(max_length=10, choices=Kind, default=Kind.SERVICE)
    pack_unit = models.CharField(max_length=20, default="bottle")
    use_unit = models.CharField(max_length=20, default="ml")
    units_per_pack = stock_number(default=1, validators=SMALLEST)
    average_cost = models.DecimalField(
        max_digits=14, decimal_places=4, default=0, editable=False, help_text="Per pack."
    )
    sale_price = money(null=True, blank=True, validators=[MinValueValidator(0)])
    photo = models.ImageField(
        upload_to=RandomName("products"), blank=True, validators=[validate_image]
    )
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class BranchStock(BusinessModel):
    """A saved total: always the sum of the movements, updated in the same transaction."""

    branch = models.ForeignKey("businesses.Branch", on_delete=models.PROTECT, related_name="+")
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="stock")
    units = stock_number(default=0)
    min_quantity = stock_number(default=0, validators=[MinValueValidator(0)], help_text="In packs.")
    # Set when stock falls to the minimum and cleared by restocking, so we alert once.
    low_since = models.DateTimeField(null=True, blank=True)
    low_alerted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["branch", "product"], name="one_stock_per_branch")
        ]

    def __str__(self):
        return f"{self.product_id} {self.units}"


class ServiceProduct(BusinessModel):
    """What one visit uses, in the use unit: "20 ml" (STOCK-4)."""

    service = models.ForeignKey(
        "bookings.Service", on_delete=models.CASCADE, related_name="products_used"
    )
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="+")
    units = stock_number(validators=SMALLEST)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["service", "product"], name="unique_service_product")
        ]

    def __str__(self):
        return f"{self.units}"


class Supplier(BusinessModel):
    """A name in the owner's records. Suppliers have no account and get no messages from us."""

    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    note = models.CharField(max_length=300, blank=True)
    delivery_days = ArrayField(
        models.PositiveSmallIntegerField(validators=[MaxValueValidator(6)]),
        default=list,
        blank=True,
        help_text="0 is Monday, 6 is Sunday.",
    )
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class Purchase(BusinessModel):
    class Status(models.TextChoices):
        DRAFT = "draft"
        ORDERED = "ordered"
        RECEIVED = "received"
        CANCELLED = "cancelled"

    branch = models.ForeignKey("businesses.Branch", on_delete=models.PROTECT, related_name="+")
    supplier = models.ForeignKey(
        Supplier, on_delete=models.PROTECT, null=True, blank=True, related_name="purchases"
    )
    status = models.CharField(max_length=10, choices=Status, default=Status.ORDERED)
    payment_status = models.CharField(max_length=15, choices=Paid, default=Paid.UNPAID)
    ordered_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    vat_amount = money(
        default=0, validators=[MinValueValidator(0)], help_text="Part of the total, not added."
    )
    invoice_ref = models.CharField(max_length=60, blank=True)
    invoice_photo = models.ImageField(
        upload_to=RandomName("invoices"),
        storage=private_storage,
        blank=True,
        validators=[validate_image],
    )
    created_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, null=True, related_name="+"
    )

    class Meta:
        indexes = [models.Index(fields=["business", "status"])]

    def __str__(self):
        return f"{self.status} {self.created_at:%Y-%m-%d}"

    def _sum(self, read):
        return sum((to_money(read(i) * i.unit_cost) for i in self.items.all()), ZERO)

    @property
    def total(self):
        """What it costs in full. After a short delivery is closed, only what arrived."""
        if self.status == self.Status.RECEIVED:
            return self._sum(lambda i: i.quantity_received - i.quantity_returned)
        return self._sum(lambda i: i.quantity - i.quantity_returned)

    @property
    def paid(self):
        return sum((payment.amount for payment in self.payments.all()), ZERO)

    @property
    def owed(self):
        """For what has arrived. Money paid ahead is not a debt."""
        arrived = self._sum(lambda i: i.quantity_received - i.quantity_returned)
        return max(arrived - self.paid, ZERO)


class PurchaseItem(BusinessModel):
    purchase = models.ForeignKey(Purchase, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="+")
    quantity = stock_number(validators=SMALLEST, help_text="In packs.")
    unit_cost = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(0)],
        help_text="Per pack, as paid (VAT included).",
    )
    quantity_received = stock_number(default=0, editable=False)
    quantity_returned = stock_number(default=0, editable=False)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity_received__lte=F("quantity"))
                & Q(quantity_returned__lte=F("quantity_received")),
                name="purchase_quantities_in_order",
            )
        ]

    def __str__(self):
        return f"{self.quantity}"


class SupplierPayment(BusinessModel):
    """Negative when the supplier gave money back."""

    purchase = models.ForeignKey(Purchase, on_delete=models.PROTECT, related_name="payments")
    amount = money()
    paid_from = models.CharField(max_length=10, choices=PaidFrom)
    date = models.DateField()
    recorded_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, null=True, related_name="+"
    )

    def __str__(self):
        return f"{self.amount}"


class ProductSale(BusinessModel):
    """Products sold with a visit or alone (STOCK-9). A record, not a till with receipts."""

    branch = models.ForeignKey("businesses.Branch", on_delete=models.PROTECT, related_name="+")
    appointment = models.ForeignKey(
        "bookings.Appointment",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="product_sales",
    )
    total = money()
    payment_status = models.CharField(max_length=15, choices=Paid, default=Paid.UNPAID)
    sold_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, null=True, related_name="+"
    )
    reversed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["business", "-created_at"])]

    def __str__(self):
        return f"{self.total}"


class ProductSaleItem(BusinessModel):
    """Price and cost are copied at the sale, so later changes never rewrite it."""

    sale = models.ForeignKey(ProductSale, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="+")
    quantity = stock_number(validators=SMALLEST, help_text="In packs.")
    price = money()
    cost = models.DecimalField(max_digits=14, decimal_places=4)

    def __str__(self):
        return f"{self.quantity}"


class StockCount(BusinessModel):
    class Status(models.TextChoices):
        COUNTING = "counting"
        REVIEW = "review"
        SAVED = "saved"
        CANCELLED = "cancelled"

    branch = models.ForeignKey("businesses.Branch", on_delete=models.PROTECT, related_name="+")
    status = models.CharField(max_length=10, choices=Status, default=Status.COUNTING)
    user = models.ForeignKey("accounts.User", on_delete=models.PROTECT, null=True, related_name="+")
    saved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["branch"],
                condition=Q(status__in=["counting", "review"]),
                name="one_open_count_per_branch",
            )
        ]

    def __str__(self):
        return self.status


class ChangeReason(models.TextChoices):
    """Why the shelf differs from the records. Chosen by a person."""

    WASTE = "waste"
    DAMAGED = "damaged"
    EXPIRED = "expired"
    MISSING = "missing"
    FOUND = "found"
    TYPING_MISTAKE = "typing_mistake"


class StockCountItem(BusinessModel):
    """`expected_units` is read when the number is typed, so visits during a count do not matter."""

    count = models.ForeignKey(StockCount, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="+")
    expected_units = stock_number(null=True)
    counted_units = stock_number(null=True)
    reason = models.CharField(max_length=15, choices=ChangeReason, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["count", "product"], name="count_product_once")
        ]

    def __str__(self):
        return f"{self.product_id}"


class StockTransfer(BusinessModel):
    from_branch = models.ForeignKey("businesses.Branch", on_delete=models.PROTECT, related_name="+")
    to_branch = models.ForeignKey("businesses.Branch", on_delete=models.PROTECT, related_name="+")
    user = models.ForeignKey("accounts.User", on_delete=models.PROTECT, null=True, related_name="+")

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~Q(from_branch=F("to_branch")), name="transfer_between_two_branches"
            )
        ]

    def __str__(self):
        return f"{self.from_branch_id} to {self.to_branch_id}"


class StockTransferItem(BusinessModel):
    transfer = models.ForeignKey(StockTransfer, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="+")
    quantity = stock_number(validators=SMALLEST, help_text="In packs.")

    def __str__(self):
        return f"{self.quantity}"


class StockMovement(BusinessModel):
    """Every change to a shelf. Written only by `inventory.stock`; a trigger refuses edits."""

    class Reason(models.TextChoices):
        OPENING = "opening"
        USED = "used"
        SOLD = "sold"
        RECEIVED = "received"
        RETURNED = "returned"
        TRANSFER = "transfer"
        WASTE = "waste"
        DAMAGED = "damaged"
        EXPIRED = "expired"
        MISSING = "missing"
        FOUND = "found"
        TYPING_MISTAKE = "typing_mistake"

    business = models.ForeignKey("businesses.Business", on_delete=models.PROTECT, related_name="+")
    branch = models.ForeignKey("businesses.Branch", on_delete=models.PROTECT, related_name="+")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="movements")
    units = stock_number()
    reason = models.CharField(max_length=15, choices=Reason)
    note = models.CharField(max_length=200, blank=True)
    # Optional, on a delivery (STOCK-11).
    expires_on = models.DateField(null=True)
    user = models.ForeignKey("accounts.User", on_delete=models.PROTECT, null=True, related_name="+")
    reverses = models.OneToOneField(
        "self", on_delete=models.PROTECT, null=True, related_name="reversed_by"
    )
    appointment = models.ForeignKey(
        "bookings.Appointment", on_delete=models.PROTECT, null=True, related_name="stock_used"
    )
    product_sale = models.ForeignKey(
        ProductSale, on_delete=models.PROTECT, null=True, related_name="movements"
    )
    purchase = models.ForeignKey(Purchase, on_delete=models.PROTECT, null=True, related_name="+")
    count = models.ForeignKey(StockCount, on_delete=models.PROTECT, null=True, related_name="+")
    transfer = models.ForeignKey(
        StockTransfer, on_delete=models.PROTECT, null=True, related_name="+"
    )

    class Meta:
        indexes = [
            models.Index(fields=["product", "branch", "-created_at"]),
            models.Index(fields=["business", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.reason} {self.units}"
