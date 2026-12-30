from bookings.models import Appointment, Service
from businesses.models import Branch
from common.fields import BusinessRelatedField
from finance.models import PaidFrom, Payment
from finance.serializers import AmountField
from rest_framework import serializers

from .models import (
    BranchStock,
    ChangeReason,
    Product,
    ProductCategory,
    ProductSale,
    ProductSaleItem,
    Purchase,
    PurchaseItem,
    ServiceProduct,
    StockCount,
    StockMovement,
    StockTransfer,
    StockTransferItem,
    Supplier,
    SupplierPayment,
)
from .stock import to_packs


class PacksField(serializers.DecimalField):
    """A number of packs: 1.5 bottles."""

    def __init__(self, **kwargs):
        kwargs.setdefault("min_value", 0)
        super().__init__(max_digits=12, decimal_places=4, **kwargs)


def more_than_zero(value):
    if value <= 0:
        raise serializers.ValidationError("Enter an amount above 0.")


def once_each(items, name="product"):
    seen = [item[name] for item in items]
    if len(seen) != len(set(seen)):
        raise serializers.ValidationError("Send each product once.")
    return items


def product_field(**kwargs):
    return BusinessRelatedField(queryset=Product.objects.filter(is_active=True), **kwargs)


def branch_field(**kwargs):
    return BusinessRelatedField(queryset=Branch.objects.all(), branch_lookup="pk", **kwargs)


class ProductCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductCategory
        fields = ["id", "name"]


class ShelfSerializer(serializers.ModelSerializer):
    quantity = serializers.SerializerMethodField()
    is_low = serializers.SerializerMethodField()
    product_name = serializers.CharField(source="product.name", read_only=True)

    class Meta:
        model = BranchStock
        fields = ["id", "branch", "product", "product_name", "quantity", "min_quantity", "is_low"]
        read_only_fields = ["branch", "product"]

    def get_quantity(self, stock) -> str:
        """In packs."""
        return str(to_packs(stock.product, stock.units))

    def get_is_low(self, stock) -> bool:
        return stock.low_since is not None


class ProductSerializer(serializers.ModelSerializer):
    category = BusinessRelatedField(
        queryset=ProductCategory.objects.all(), required=False, allow_null=True
    )
    stock = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            *("id", "name", "sku", "category", "kind", "pack_unit", "use_unit", "units_per_pack"),
            *("average_cost", "sale_price", "photo", "is_active", "stock"),
        ]

    def get_stock(self, product) -> ShelfSerializer(many=True):
        access = self.context["view"].access
        rows = [s for s in product.stock.all() if access.can("products.sell", s.branch_id)]
        for row in rows:
            row.product = product
        return ShelfSerializer(rows, many=True).data

    def to_representation(self, product):
        data = super().to_representation(product)
        if not self.context["view"].access.has("stock.manage"):
            del data["average_cost"]  # reception sells products, but does not see what they cost
        return data


class AdjustSerializer(serializers.Serializer):
    branch = branch_field()
    product = product_field()
    reason = serializers.ChoiceField(choices=["opening", *ChangeReason.values])
    quantity = PacksField(validators=[more_than_zero], help_text="In packs, always above 0.")
    unit_cost = PacksField(required=False, help_text="Per pack, for opening stock.")
    note = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")


class MovementSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="product.name")
    quantity = serializers.SerializerMethodField()
    user_name = serializers.CharField(source="user.name", default="")

    class Meta:
        model = StockMovement
        fields = [
            *("id", "branch", "product", "product_name", "quantity", "reason", "note"),
            *("expires_on", "user_name", "appointment", "product_sale", "purchase", "count"),
            *("transfer", "reverses", "created_at"),
        ]

    def get_quantity(self, movement) -> str:
        """In packs. Negative when it left the shelf."""
        return str(to_packs(movement.product, movement.units))


class ExpiringSerializer(serializers.Serializer):
    product = serializers.UUIDField()
    name = serializers.CharField()
    branch = serializers.UUIDField()
    expires_on = serializers.DateField()
    quantity = PacksField(help_text="Packs that may still be there. Check the shelf.")


class ServiceProductSerializer(serializers.ModelSerializer):
    service = BusinessRelatedField(queryset=Service.objects.all())
    product = product_field()
    product_name = serializers.CharField(source="product.name", read_only=True)
    use_unit = serializers.CharField(source="product.use_unit", read_only=True)

    class Meta:
        model = ServiceProduct
        fields = ["id", "service", "product", "product_name", "units", "use_unit"]
        validators = []  # `validate` below names the field

    def validate(self, attrs):
        product = attrs.get("product", getattr(self.instance, "product", None))
        if product.kind not in (Product.Kind.SERVICE, Product.Kind.BOTH):
            raise serializers.ValidationError({"product": ["This is not used in services."]})
        service = attrs.get("service", getattr(self.instance, "service", None))
        others = ServiceProduct.objects.filter(service=service, product=product)
        if self.instance:
            others = others.exclude(pk=self.instance.pk)
        if others.exists():
            raise serializers.ValidationError({"product": ["Already on this service."]})
        return attrs


class SupplierSerializer(serializers.ModelSerializer):
    class Meta:
        model = Supplier
        fields = ["id", "name", "phone", "email", "note", "delivery_days", "is_active"]


# --- Buying -----------------------------------------------------------------------------


class PurchaseItemSerializer(serializers.ModelSerializer):
    product = product_field()
    product_name = serializers.CharField(source="product.name", read_only=True)

    class Meta:
        model = PurchaseItem
        fields = [
            *("id", "product", "product_name", "quantity", "unit_cost", "quantity_received"),
            "quantity_returned",
        ]


class SupplierPaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = SupplierPayment
        fields = ["id", "amount", "paid_from", "date"]


class PurchaseSerializer(serializers.ModelSerializer):
    branch = branch_field()
    supplier = BusinessRelatedField(
        queryset=Supplier.objects.all(), required=False, allow_null=True
    )
    supplier_name = serializers.CharField(source="supplier.name", default="", read_only=True)
    items = PurchaseItemSerializer(many=True, allow_empty=False)
    payments = SupplierPaymentSerializer(many=True, read_only=True)
    total = AmountField(read_only=True)
    paid = AmountField(read_only=True)
    owed = AmountField(read_only=True)
    status = serializers.ChoiceField(choices=["draft", "ordered"], default="ordered")

    class Meta:
        model = Purchase
        fields = [
            *("id", "branch", "supplier", "supplier_name", "status", "payment_status", "items"),
            *("payments", "total", "paid", "owed", "vat_amount", "due_date", "invoice_ref"),
            *("invoice_photo", "ordered_at", "received_at", "created_at"),
        ]
        read_only_fields = ["payment_status", "invoice_photo", "ordered_at", "received_at"]

    def validate_items(self, items):
        return once_each(items)

    def validate(self, attrs):
        if self.instance:
            # A purchase stays in its branch, and its status changes only through actions.
            attrs.pop("branch", None)
            attrs.pop("status", None)
        return attrs

    def to_representation(self, purchase):
        data = super().to_representation(purchase)
        data["status"] = purchase.status
        if not self.context["view"].access.can("stock.manage", purchase.branch_id):
            # Reception ticks what arrived. Prices stay with the owner.
            money = ("payments", "total", "paid", "owed", "vat_amount", "payment_status")
            for name in (*money, "invoice_photo"):
                del data[name]
            for item in data["items"]:
                del item["unit_cost"]
        return data


class InvoicePhotoSerializer(serializers.ModelSerializer):
    class Meta:
        model = Purchase
        fields = ["invoice_photo"]


class ArrivedItemSerializer(serializers.Serializer):
    item = serializers.UUIDField()
    quantity = PacksField(validators=[more_than_zero])
    expires_on = serializers.DateField(required=False, allow_null=True)


class ReceiveSerializer(serializers.Serializer):
    items = ArrivedItemSerializer(many=True)
    is_final = serializers.BooleanField(
        default=False, help_text="Nothing more is coming, even if some is missing."
    )


class ReturnedItemSerializer(serializers.Serializer):
    item = serializers.UUIDField()
    quantity = PacksField(validators=[more_than_zero])


class ReturnSerializer(serializers.Serializer):
    items = ReturnedItemSerializer(many=True, allow_empty=False)


class PaySupplierSerializer(serializers.Serializer):
    amount = AmountField(validators=[more_than_zero])
    paid_from = serializers.ChoiceField(choices=PaidFrom.choices)
    date = serializers.DateField(required=False)
    is_refund = serializers.BooleanField(default=False, help_text="They gave money back.")


class SuggestedItemSerializer(serializers.Serializer):
    product = serializers.UUIDField()
    name = serializers.CharField()
    pack_unit = serializers.CharField()
    quantity = PacksField()
    on_shelf = PacksField(min_value=None)
    coming = PacksField()
    used_in_4_weeks = PacksField(min_value=None)
    enough_data = serializers.BooleanField(
        help_text="False with under 4 weeks of data: only a refill to the minimum."
    )
    supplier = serializers.UUIDField(allow_null=True)
    supplier_name = serializers.CharField()
    unit_cost = PacksField(allow_null=True)


# --- Selling ----------------------------------------------------------------------------


class SaleItemSerializer(serializers.ModelSerializer):
    product = product_field()
    product_name = serializers.CharField(source="product.name", read_only=True)

    class Meta:
        model = ProductSaleItem
        fields = ["product", "product_name", "quantity", "price"]
        read_only_fields = ["price"]


class SaleSerializer(serializers.ModelSerializer):
    branch = branch_field()
    appointment = BusinessRelatedField(
        queryset=Appointment.objects.all(), required=False, allow_null=True
    )
    items = SaleItemSerializer(many=True, allow_empty=False)
    method = serializers.ChoiceField(
        choices=Payment.Method.choices,
        required=False,
        write_only=True,
        help_text="Send it when the client pays in full now.",
    )

    class Meta:
        model = ProductSale
        fields = [
            *("id", "branch", "appointment", "items", "method", "total", "payment_status"),
            *("reversed_at", "created_at"),
        ]
        read_only_fields = ["total", "payment_status", "reversed_at"]

    def validate_items(self, items):
        return once_each(items)


# --- Counting and moving ----------------------------------------------------------------


class CountItemSerializer(serializers.Serializer):
    product = serializers.UUIDField(source="product_id")
    product_name = serializers.CharField(source="product.name")
    counted = serializers.SerializerMethodField()
    expected = serializers.SerializerMethodField()
    reason = serializers.CharField()

    def get_counted(self, row) -> str | None:
        return None if row.counted_units is None else str(to_packs(row.product, row.counted_units))

    def get_expected(self, row) -> str | None:
        """Hidden until the typing is finished."""
        hidden = row.count.status in ("counting", "cancelled") or row.expected_units is None
        return None if hidden else str(to_packs(row.product, row.expected_units))


class CountSerializer(serializers.ModelSerializer):
    items = CountItemSerializer(many=True)

    class Meta:
        model = StockCount
        fields = ["id", "branch", "status", "items", "created_at", "saved_at"]


class NewCountSerializer(serializers.Serializer):
    branch = branch_field()
    scope = serializers.ChoiceField(choices=["all", "category", "most_different"], default="all")
    category = BusinessRelatedField(queryset=ProductCategory.objects.all(), required=False)

    def validate(self, attrs):
        if attrs["scope"] == "category" and "category" not in attrs:
            raise serializers.ValidationError({"category": ["Choose a category."]})
        return attrs


class TypedItemSerializer(serializers.Serializer):
    product = BusinessRelatedField(queryset=Product.objects.all())
    counted = PacksField()


class TypedSerializer(serializers.Serializer):
    items = TypedItemSerializer(many=True, allow_empty=False)

    def validate_items(self, items):
        return once_each(items)


class CountReasonSerializer(serializers.Serializer):
    product = BusinessRelatedField(queryset=Product.objects.all())
    reason = serializers.ChoiceField(choices=ChangeReason.choices)


class SaveCountSerializer(serializers.Serializer):
    reasons = CountReasonSerializer(many=True, default=list)


class TransferItemSerializer(serializers.ModelSerializer):
    product = product_field()
    product_name = serializers.CharField(source="product.name", read_only=True)

    class Meta:
        model = StockTransferItem
        fields = ["product", "product_name", "quantity"]


class TransferSerializer(serializers.ModelSerializer):
    from_branch = branch_field()
    to_branch = branch_field()
    items = TransferItemSerializer(many=True, allow_empty=False)

    class Meta:
        model = StockTransfer
        fields = ["id", "from_branch", "to_branch", "items", "created_at"]

    def validate_items(self, items):
        return once_each(items)
