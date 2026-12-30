from decimal import Decimal

from common.models import BaseModel, BusinessModel
from common.private_files import private_storage
from common.uploads import RandomName, validate_image
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

ABOVE_ZERO = [MinValueValidator(Decimal("0.01"))]


def money(**extra):
    return models.DecimalField(max_digits=12, decimal_places=2, **extra)


class VatRate(BaseModel):
    """Rates change, so each has a start date. Shared by every business."""

    rate = models.DecimalField(max_digits=5, decimal_places=2, help_text="Percent.")
    valid_from = models.DateField(unique=True)

    def __str__(self):
        return f"{self.rate}% from {self.valid_from}"


class Payment(BusinessModel):
    """Money the shop took from a client or gave back. We record it and never handle it."""

    class Kind(models.TextChoices):
        PAYMENT = "payment"
        REFUND = "refund"

    class Method(models.TextChoices):
        CASH = "cash"
        CARD = "card"
        TRANSFER = "transfer"

    branch = models.ForeignKey("businesses.Branch", on_delete=models.PROTECT, related_name="+")
    appointment = models.ForeignKey(
        "bookings.Appointment", on_delete=models.PROTECT, null=True, related_name="payments"
    )
    product_sale = models.ForeignKey(
        "inventory.ProductSale", on_delete=models.PROTECT, null=True, related_name="payments"
    )
    kind = models.CharField(max_length=10, choices=Kind, default=Kind.PAYMENT)
    method = models.CharField(max_length=10, choices=Method)
    amount = money(validators=ABOVE_ZERO)
    date = models.DateField()
    note = models.CharField(max_length=200, blank=True)
    recorded_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, null=True, related_name="+"
    )

    class Meta:
        indexes = [models.Index(fields=["business", "date"])]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name="payment_above_zero"),
            models.CheckConstraint(
                condition=Q(appointment=None, product_sale__isnull=False)
                | Q(appointment__isnull=False, product_sale=None),
                name="payment_for_one_thing",
            ),
        ]

    def __str__(self):
        return f"{self.kind} {self.amount}"


class PaidFrom(models.TextChoices):
    DRAWER = "drawer"
    BANK = "bank"
    CARD = "card"


class ExpenseCategory(BusinessModel):
    """The owner's own categories, beside the built-in ones."""

    name = models.CharField(max_length=60)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["business", "name"], name="unique_expense_category")
        ]

    def __str__(self):
        return self.name


class ExpenseKind(models.TextChoices):
    RENT = "rent"
    SALARIES = "salaries"
    UTILITIES = "utilities"
    MARKETING = "marketing"
    MAINTENANCE = "maintenance"
    EQUIPMENT = "equipment"
    LICENCES = "licences"
    OTHER = "other"


class RecurringExpense(BusinessModel):
    """A monthly bill (MONEY-9). We suggest it; nothing is recorded until a person confirms."""

    branch = models.ForeignKey(
        "businesses.Branch", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=12, choices=ExpenseKind, default=ExpenseKind.OTHER)
    category = models.ForeignKey(
        ExpenseCategory, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    amount = money(validators=ABOVE_ZERO)
    day_of_month = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(31)]
    )
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class Expense(BusinessModel):
    branch = models.ForeignKey(
        "businesses.Branch", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    kind = models.CharField(max_length=12, choices=ExpenseKind, default=ExpenseKind.OTHER)
    category = models.ForeignKey(
        ExpenseCategory, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    amount = money(validators=ABOVE_ZERO)
    vat_amount = money(default=0, validators=[MinValueValidator(0)])
    date = models.DateField()
    paid_from = models.CharField(max_length=10, choices=PaidFrom, default=PaidFrom.BANK)
    note = models.CharField(max_length=300, blank=True)
    receipt_photo = models.ImageField(
        upload_to=RandomName("receipts"),
        storage=private_storage,
        blank=True,
        validators=[validate_image],
    )
    recurring_expense = models.ForeignKey(
        RecurringExpense, on_delete=models.PROTECT, null=True, blank=True, related_name="expenses"
    )
    bill_month = models.DateField(null=True, blank=True)
    recorded_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, null=True, related_name="+"
    )
    reversed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["business", "-date"])]
        constraints = [
            models.UniqueConstraint(
                fields=["recurring_expense", "bill_month"],
                condition=Q(reversed_at=None),
                name="one_bill_per_month",
            ),
        ]

    def __str__(self):
        return f"{self.kind} {self.amount}"


class CashDay(BusinessModel):
    """One drawer per branch, counted once a day (MONEY-7). A closed day is never edited."""

    branch = models.ForeignKey("businesses.Branch", on_delete=models.PROTECT, related_name="+")
    date = models.DateField()
    opening = money(default=0, validators=[MinValueValidator(0)])
    expected = money(null=True)
    counted = money(null=True)
    left_in_drawer = money(null=True)
    note = models.CharField(max_length=300, blank=True)
    closed_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, null=True, related_name="+"
    )
    closed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["branch", "date"], name="one_cash_day_per_date"),
            models.UniqueConstraint(
                fields=["branch"], condition=Q(closed_at=None), name="one_open_cash_day"
            ),
        ]

    def __str__(self):
        return f"{self.date}"

    @property
    def difference(self):
        return None if self.closed_at is None else self.counted - self.expected


class CashMove(BusinessModel):
    """Cash put in or taken out. Neither income nor cost: it only moves the drawer."""

    class Direction(models.TextChoices):
        IN = "in"
        OUT = "out"

    class Reason(models.TextChoices):
        BANK = "bank"
        OWNER = "owner"
        CHANGE = "change"
        OTHER = "other"

    cash_day = models.ForeignKey(CashDay, on_delete=models.PROTECT, related_name="moves")
    direction = models.CharField(max_length=3, choices=Direction)
    amount = money(validators=ABOVE_ZERO)
    reason = models.CharField(max_length=10, choices=Reason)
    note = models.CharField(max_length=200, blank=True)
    user = models.ForeignKey("accounts.User", on_delete=models.PROTECT, null=True, related_name="+")

    def __str__(self):
        return f"{self.direction} {self.amount}"


class StaffPayout(BusinessModel):
    """Commission handed to one person. It covers whole entries, so nothing is paid twice."""

    staff = models.ForeignKey("staff.Staff", on_delete=models.PROTECT, related_name="payouts")
    period_start = models.DateField()
    period_end = models.DateField()
    amount = money()
    paid_from = models.CharField(max_length=10, choices=PaidFrom)
    recorded_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, null=True, related_name="+"
    )

    def __str__(self):
        return f"{self.staff_id} {self.amount}"


class LedgerEntry(BusinessModel):
    """The one money history. Written only by `finance.ledger`, never edited (a trigger refuses).

    `amount` is positive for the normal case of each type, and negative on a row that reverses
    another. Only `cash_difference` and `waste` can be negative by themselves (extra cash is
    positive; stock that was found is negative waste).
    """

    class Type(models.TextChoices):
        INCOME = "income"
        REFUND = "refund"
        COMMISSION = "commission"
        CONSUMABLE = "consumable"
        PRODUCT_COST = "product_cost"
        PURCHASE = "purchase"
        PAYOUT = "payout"
        WASTE = "waste"
        EXPENSE = "expense"
        CASH_DIFFERENCE = "cash_difference"

    business = models.ForeignKey("businesses.Business", on_delete=models.PROTECT, related_name="+")
    branch = models.ForeignKey(
        "businesses.Branch", on_delete=models.PROTECT, null=True, related_name="+"
    )
    type = models.CharField(max_length=15, choices=Type)
    amount = money()
    # Only for businesses that charge VAT: the part of `amount` that is not theirs.
    vat_amount = money(default=0)
    date = models.DateField(help_text="Local day of the branch.")
    method = models.CharField(max_length=10, blank=True)
    user = models.ForeignKey("accounts.User", on_delete=models.PROTECT, null=True, related_name="+")
    cash_day = models.ForeignKey(
        CashDay, on_delete=models.PROTECT, null=True, related_name="entries"
    )
    reverses = models.OneToOneField(
        "self", on_delete=models.PROTECT, null=True, related_name="reversed_by"
    )

    # Where it came from.
    staff = models.ForeignKey("staff.Staff", on_delete=models.PROTECT, null=True, related_name="+")
    appointment = models.ForeignKey(
        "bookings.Appointment", on_delete=models.PROTECT, null=True, related_name="entries"
    )
    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, null=True, related_name="+")
    expense = models.ForeignKey(
        Expense, on_delete=models.PROTECT, null=True, related_name="entries"
    )
    payout = models.ForeignKey(StaffPayout, on_delete=models.PROTECT, null=True, related_name="+")
    product_sale = models.ForeignKey(
        "inventory.ProductSale", on_delete=models.PROTECT, null=True, related_name="entries"
    )
    supplier_payment = models.ForeignKey(
        "inventory.SupplierPayment", on_delete=models.PROTECT, null=True, related_name="+"
    )

    class Meta:
        verbose_name_plural = "ledger entries"
        indexes = [
            models.Index(fields=["business", "date", "type"]),
            models.Index(fields=["staff", "type"]),
        ]

    def __str__(self):
        return f"{self.type} {self.amount}"


class StaffPayoutEntry(BusinessModel):
    payout = models.ForeignKey(StaffPayout, on_delete=models.PROTECT, related_name="entries")
    ledger_entry = models.OneToOneField(
        LedgerEntry, on_delete=models.PROTECT, related_name="payout_entry"
    )

    def __str__(self):
        return f"{self.payout_id}"


class AccountingPeriod(BusinessModel):
    """A finished month (MONEY-5). A row here means closed; an open month has no row."""

    month = models.DateField(help_text="The first day of the month.")
    closed_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, null=True, related_name="+"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["business", "month"], name="one_period_per_month"),
            models.CheckConstraint(condition=Q(month__day=1), name="period_starts_on_day_1"),
        ]

    def __str__(self):
        return f"{self.month:%Y-%m}"


class RequestKey(BusinessModel):
    """An `Idempotency-Key` we have seen, and what it made. A retry returns the same record."""

    key = models.CharField(max_length=255, unique=True)
    object_id = models.UUIDField()

    def __str__(self):
        return self.key
