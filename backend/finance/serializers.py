from businesses.models import Branch
from common.fields import BusinessRelatedField
from rest_framework import serializers
from staff.models import Staff

from .models import (
    CashDay,
    CashMove,
    Expense,
    ExpenseCategory,
    LedgerEntry,
    PaidFrom,
    Payment,
    RecurringExpense,
    StaffPayout,
)


class AmountField(serializers.DecimalField):
    def __init__(self, **kwargs):
        kwargs.setdefault("min_value", 0)
        super().__init__(max_digits=12, decimal_places=2, **kwargs)


class PaymentSerializer(serializers.ModelSerializer):
    recorded_by_name = serializers.CharField(source="recorded_by.name", default="", read_only=True)

    class Meta:
        model = Payment
        fields = [
            *("id", "kind", "method", "amount", "date", "note", "branch", "appointment"),
            *("product_sale", "recorded_by_name", "created_at"),
        ]


class NewPaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payment
        fields = ["kind", "method", "amount", "note"]


class ExpenseCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = ExpenseCategory
        fields = ["id", "name"]


class ExpenseBase(serializers.ModelSerializer):
    branch = BusinessRelatedField(
        queryset=Branch.objects.all(), branch_lookup="pk", required=False, allow_null=True
    )
    category = BusinessRelatedField(
        queryset=ExpenseCategory.objects.all(), required=False, allow_null=True
    )

    def validate(self, attrs):
        view = self.context["view"]
        branch = attrs.get("branch", getattr(self.instance, "branch", None))
        if branch is None and not view.access.can(view.permission, None):
            raise serializers.ValidationError({"branch": ["Choose your branch."]})
        return attrs


class ExpenseSerializer(ExpenseBase):
    recorded_by_name = serializers.CharField(source="recorded_by.name", default="", read_only=True)

    class Meta:
        model = Expense
        fields = [
            *("id", "kind", "category", "amount", "vat_amount", "date", "branch", "paid_from"),
            *("note", "receipt_photo", "recurring_expense", "recorded_by_name", "reversed_at"),
            "created_at",
        ]
        read_only_fields = ["recurring_expense", "reversed_at"]


class ExpenseNoteSerializer(serializers.ModelSerializer):
    """The money part is final. Undo the expense to correct it."""

    class Meta:
        model = Expense
        fields = ["note", "receipt_photo"]


class RecurringExpenseSerializer(ExpenseBase):
    class Meta:
        model = RecurringExpense
        fields = ["id", "name", "kind", "category", "amount", "day_of_month", "branch", "is_active"]


class DueBillSerializer(serializers.Serializer):
    bill = RecurringExpenseSerializer()
    due = serializers.DateField()


class ConfirmBillSerializer(serializers.Serializer):
    amount = AmountField(required=False)
    date = serializers.DateField(required=False)
    paid_from = serializers.ChoiceField(choices=PaidFrom.choices, default=PaidFrom.BANK)
    vat_amount = AmountField(required=False)


class CashMoveSerializer(serializers.ModelSerializer):
    class Meta:
        model = CashMove
        fields = ["id", "direction", "amount", "reason", "note", "created_at"]


class CashDaySerializer(serializers.ModelSerializer):
    moves = CashMoveSerializer(many=True, read_only=True)
    difference = AmountField(read_only=True, allow_null=True, min_value=None)
    card_total = serializers.SerializerMethodField()
    transfer_total = serializers.SerializerMethodField()

    class Meta:
        model = CashDay
        fields = [
            *("id", "branch", "date", "opening", "expected", "counted", "difference"),
            *("left_in_drawer", "note", "closed_at", "moves", "card_total", "transfer_total"),
        ]

    def _total(self, day, method) -> str:
        found = Payment.objects.filter(branch=day.branch_id, date=day.date, method=method)
        return str(sum(p.amount if p.kind == "payment" else -p.amount for p in found))

    def get_card_total(self, day) -> str:
        """To compare with the card machine."""
        return self._total(day, "card")

    def get_transfer_total(self, day) -> str:
        return self._total(day, "transfer")

    def to_representation(self, day):
        data = super().to_representation(day)
        if not self.context["view"].access.can("cash.manage", day.branch_id):
            data["expected"] = data["difference"] = None
        return data


class OpenDrawerSerializer(serializers.Serializer):
    branch = BusinessRelatedField(queryset=Branch.objects.all(), branch_lookup="pk")
    opening = AmountField()


class CloseDrawerSerializer(serializers.Serializer):
    counted = AmountField()
    left_in_drawer = AmountField(required=False, help_text="Opens the next day.")
    note = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")


class LedgerEntrySerializer(serializers.ModelSerializer):
    staff_name = serializers.CharField(source="staff.name", default="")

    class Meta:
        model = LedgerEntry
        fields = [
            *("id", "type", "amount", "vat_amount", "date", "method", "branch", "staff"),
            *("staff_name", "appointment", "payment", "expense", "payout", "product_sale"),
            *("supplier_payment", "reverses", "created_at"),
        ]


class CommissionSerializer(serializers.ModelSerializer):
    staff_name = serializers.CharField(source="staff.name")
    service_name = serializers.CharField(source="appointment.service.name")
    visit_start_at = serializers.DateTimeField(source="appointment.start_at")
    is_paid = serializers.SerializerMethodField()

    class Meta:
        model = LedgerEntry
        fields = [
            *("id", "staff", "staff_name", "appointment", "service_name", "visit_start_at"),
            *("amount", "date", "reverses", "is_paid"),
        ]

    def get_is_paid(self, entry) -> bool:
        return hasattr(entry, "payout_entry")


class PayoutSerializer(serializers.ModelSerializer):
    staff_name = serializers.CharField(source="staff.name")

    class Meta:
        model = StaffPayout
        fields = [
            *("id", "staff", "staff_name", "period_start", "period_end", "amount", "paid_from"),
            "created_at",
        ]


class NewPayoutSerializer(serializers.Serializer):
    staff = BusinessRelatedField(queryset=Staff.objects.all())
    until = serializers.DateField()
    paid_from = serializers.ChoiceField(choices=PaidFrom.choices)


class ReasonNeededSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=200)


class OwedSupplierSerializer(serializers.Serializer):
    purchase = serializers.UUIDField()
    bought_from = serializers.CharField()
    due_date = serializers.DateField(allow_null=True)
    owed = AmountField()


class OwedStaffSerializer(serializers.Serializer):
    staff = serializers.UUIDField()
    name = serializers.CharField()
    amount = AmountField(min_value=None)


class OwedSerializer(serializers.Serializer):
    purchases = OwedSupplierSerializer(many=True)
    staff = OwedStaffSerializer(many=True)
    purchases_total = AmountField()
    staff_total = AmountField(min_value=None)
    clients_owe_us = AmountField()


class MonthSerializer(serializers.Serializer):
    month = serializers.CharField()
    is_closed = serializers.BooleanField()
    unpaid_visits = serializers.IntegerField()
    missing_bills = serializers.ListField(child=serializers.CharField())
    open_drawer_days = serializers.IntegerField()
    open_counts = serializers.IntegerField()
    owed_for_purchases = AmountField()
    owed_to_staff = AmountField(min_value=None)


class ReportQuerySerializer(serializers.Serializer):
    start = serializers.DateField(required=False, help_text="Default: the first of this month.")
    end = serializers.DateField(required=False, help_text="Included. Default: end of that month.")
    branch = serializers.UUIDField(required=False)
    export = serializers.ChoiceField(choices=["csv"], required=False)

    def validate(self, attrs):
        if attrs.get("start") and attrs.get("end") and attrs["end"] < attrs["start"]:
            raise serializers.ValidationError({"end": ["This ends before it starts."]})
        return attrs


class ReportSerializer(serializers.Serializer):
    report = serializers.CharField()
    start = serializers.DateField()
    end = serializers.DateField()
    is_estimated = serializers.BooleanField(help_text='Say "estimated profit" while true.')
    summary = serializers.DictField()
    rows = serializers.ListField(child=serializers.DictField())
