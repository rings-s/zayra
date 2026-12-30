from businesses.models import Branch
from common.idempotency import IDEMPOTENCY_HEADER
from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from finance.models import Payment
from finance.serializers import NewPaymentSerializer, PaymentSerializer, ReasonNeededSerializer
from finance.services import once, pay_sale
from finance.views import BRANCH, MoneyViewSet
from rest_framework import exceptions, mixins, serializers, status
from rest_framework.decorators import action
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response

from . import services
from .models import (
    BranchStock,
    Product,
    ProductCategory,
    ProductSale,
    Purchase,
    ServiceProduct,
    StockCount,
    StockMovement,
    StockTransfer,
    Supplier,
)
from .serializers import (
    AdjustSerializer,
    CountSerializer,
    ExpiringSerializer,
    InvoicePhotoSerializer,
    MovementSerializer,
    NewCountSerializer,
    PaySupplierSerializer,
    ProductCategorySerializer,
    ProductSerializer,
    PurchaseSerializer,
    ReceiveSerializer,
    ReturnSerializer,
    SaleSerializer,
    SaveCountSerializer,
    ServiceProductSerializer,
    ShelfSerializer,
    SuggestedItemSerializer,
    SupplierSerializer,
    TransferSerializer,
    TypedSerializer,
)

EDIT = ["get", "post", "patch"]


class StockViewSet(MoneyViewSet):
    """Private stock. The client app has no route to any of it."""

    feature = "stock"

    def branch_from_query(self):
        serializer = serializers.UUIDField()
        try:
            pk = serializer.run_validation(self.request.query_params.get("branch"))
        except serializers.ValidationError as error:
            raise serializers.ValidationError({"branch": error.detail}) from None
        branches = Branch.objects.filter(business=self.access.business)
        return get_object_or_404(self.access.scope(branches, self.permission, "pk"), pk=pk)


class ProductCategoryViewSet(mixins.ListModelMixin, mixins.CreateModelMixin, StockViewSet):
    queryset = ProductCategory.objects.all()
    serializer_class = ProductCategorySerializer
    branch_lookup = None
    any_branch_may_write = frozenset({"create"})
    action_permissions = {"list": "products.sell", "create": "stock.manage"}

    def perform_create(self, serializer):
        serializer.instance, _ = ProductCategory.objects.get_or_create(
            business=self.access.business, name=serializer.validated_data["name"]
        )


class ProductViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    StockViewSet,
):
    """The product list is shared by every branch; each branch has its own shelf."""

    queryset = Product.objects.prefetch_related("stock")
    serializer_class = ProductSerializer
    parser_classes = [JSONParser, MultiPartParser]
    http_method_names = EDIT
    branch_lookup = None
    any_branch_may_write = frozenset({"create"})
    action_permissions = {
        "list": "products.sell",
        "retrieve": "products.sell",
        "create": "stock.manage",
        "partial_update": "stock.manage",
        "expiring": "stock.manage",
    }

    @extend_schema(
        parameters=[
            OpenApiParameter("q", str, description="Name or barcode."),
            OpenApiParameter("kind", str, enum=Product.Kind.values),
            OpenApiParameter("low", OpenApiTypes.BOOL, description="Only what is running out."),
        ]
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def filter_queryset(self, queryset):
        asked = self.request.query_params
        if self.action != "list":
            return queryset
        if text := asked.get("q", "")[:80]:
            queryset = queryset.filter(Q(name__icontains=text) | Q(sku=text))
        if kind := asked.get("kind"):
            queryset = queryset.filter(kind=kind)
        if asked.get("low") in ("true", "1"):
            low = self.access.scope(
                BranchStock.objects.filter(business=self.access.business).exclude(low_since=None),
                self.permission,
            )
            queryset = queryset.filter(is_active=True, pk__in=low.values("product"))
        return queryset

    def perform_create(self, serializer):
        serializer.instance = services.add_product(
            self.access.business, **serializer.validated_data
        )

    def perform_update(self, serializer):
        serializer.instance = services.change_product(
            serializer.instance, access=self.access, **serializer.validated_data
        )

    @extend_schema(
        parameters=[OpenApiParameter("days", int, description="Default 30.")],
        responses=ExpiringSerializer(many=True),
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    def expiring(self, request, *args, **kwargs):
        """A reason to look at the shelf. It never removes stock."""
        days = serializers.IntegerField(min_value=0, max_value=365).run_validation(
            request.query_params.get("days", services.EXPIRY_WARNING_DAYS)
        )
        shelves = self.access.scope(
            BranchStock.objects.filter(business=self.access.business, units__gt=0),
            self.permission,
        ).select_related("product", "branch__business")
        rows = [
            {
                "product": shelf.product_id,
                "name": shelf.product.name,
                "branch": shelf.branch_id,
                "expires_on": day,
                "quantity": packs,
            }
            for shelf, day, packs in services.expiring(shelves, days=days)
        ]
        return Response(ExpiringSerializer(rows, many=True).data)


class ShelfViewSet(mixins.ListModelMixin, mixins.UpdateModelMixin, StockViewSet):
    """One product in one branch. Set the minimum here; stock itself changes by events."""

    queryset = BranchStock.objects.select_related("product", "branch")
    stopped_when_paused = frozenset({"partial_update"})
    serializer_class = ShelfSerializer
    http_method_names = ["get", "patch"]
    action_permissions = dict.fromkeys(["list", "partial_update"], "stock.manage")
    filters = {"branch": "branch"}

    @extend_schema(parameters=[BRANCH])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def perform_update(self, serializer):
        if "min_quantity" in serializer.validated_data:
            serializer.instance = services.set_minimum(
                serializer.instance, serializer.validated_data["min_quantity"]
            )


class MovementViewSet(mixins.ListModelMixin, StockViewSet):
    """Every change to a shelf. POST records waste, damage, something found or opening stock."""

    queryset = StockMovement.objects.select_related("product", "user")
    serializer_class = MovementSerializer
    action_permissions = dict.fromkeys(["list", "create"], "stock.manage")

    @extend_schema(parameters=[BRANCH, OpenApiParameter("product", OpenApiTypes.UUID)])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    filters = {"branch": "branch"}

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        if product := self.request.query_params.get("product"):
            queryset = queryset.filter(product=serializers.UUIDField().run_validation(product))
        return queryset

    @extend_schema(
        request=AdjustSerializer,
        responses={201: MovementSerializer},
        parameters=[IDEMPOTENCY_HEADER],
    )
    def create(self, request, *args, **kwargs):
        data = self.body(AdjustSerializer)
        made = once(self.key(), StockMovement, lambda: services.adjust(access=self.access, **data))
        return self.answer(made, status.HTTP_201_CREATED)


class ServiceProductViewSet(
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    StockViewSet,
):
    """What one visit uses: "20 ml of shampoo"."""

    queryset = ServiceProduct.objects.select_related("product")
    serializer_class = ServiceProductSerializer
    http_method_names = [*EDIT, "delete"]
    branch_lookup = None
    action_permissions = dict.fromkeys(
        ["list", "create", "partial_update", "destroy"], "stock.manage"
    )

    @extend_schema(parameters=[OpenApiParameter("service", OpenApiTypes.UUID)])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def filter_queryset(self, queryset):
        service = self.request.query_params.get("service")
        if self.action == "list" and service:
            queryset = queryset.filter(service=serializers.UUIDField().run_validation(service))
        return queryset

    def perform_create(self, serializer):
        serializer.save(business=self.access.business)


class SupplierViewSet(
    mixins.ListModelMixin, mixins.CreateModelMixin, mixins.UpdateModelMixin, StockViewSet
):
    """Names in the owner's records. They have no account and get no messages from us."""

    queryset = Supplier.objects.all()
    serializer_class = SupplierSerializer
    http_method_names = EDIT
    branch_lookup = None
    any_branch_may_write = frozenset({"create", "partial_update"})
    action_permissions = dict.fromkeys(["list", "create", "partial_update"], "stock.manage")

    def perform_create(self, serializer):
        serializer.save(business=self.access.business)


class PurchaseViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, StockViewSet):
    """`draft`, `ordered`, `received` or `cancelled`. Only receiving changes stock, and only
    paying changes money."""

    stopped_when_paused = frozenset({"partial_update", "order"})
    queryset = Purchase.objects.select_related("branch", "supplier", "business").prefetch_related(
        "items__product", "payments"
    )
    serializer_class = PurchaseSerializer
    http_method_names = [*EDIT, "put"]
    action_permissions = {
        # Reception ticks a delivery, so it sees orders without prices.
        **dict.fromkeys(["list", "retrieve", "receive"], "products.sell"),
        **dict.fromkeys(
            [
                *("create", "partial_update", "order", "cancel", "return_items", "pay"),
                *("photo", "suggested"),
            ],
            "stock.manage",
        ),
    }
    filters = {"branch": "branch"}

    @extend_schema(
        parameters=[
            BRANCH,
            OpenApiParameter("status", str, enum=Purchase.Status.values),
            OpenApiParameter("supplier", OpenApiTypes.UUID),
        ]
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        asked = self.request.query_params
        if self.action == "list" and asked.get("status"):
            queryset = queryset.filter(status=asked["status"])
        if self.action == "list" and asked.get("supplier"):
            supplier = serializers.UUIDField().run_validation(asked["supplier"])
            queryset = queryset.filter(supplier=supplier)
        return queryset

    @extend_schema(responses={201: PurchaseSerializer}, parameters=[IDEMPOTENCY_HEADER])
    def create(self, request, *args, **kwargs):
        data = self.body(PurchaseSerializer)
        made = once(self.key(), Purchase, lambda: services.add_purchase(user=request.user, **data))
        return self.answer(made, status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        """Prices and items are fixed once something has arrived or is paid."""
        found = self.get_object()
        serializer = self.get_serializer(found, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        return self.answer(services.change_purchase(found, **serializer.validated_data))

    @extend_schema(request=None)
    @action(detail=True, methods=["post"])
    def order(self, request, *args, **kwargs):
        return self.answer(services.order_purchase(self.get_object()))

    @extend_schema(request=None)
    @action(detail=True, methods=["post"])
    def cancel(self, request, *args, **kwargs):
        return self.answer(services.cancel_purchase(self.get_object()))

    @extend_schema(request=ReceiveSerializer, parameters=[IDEMPOTENCY_HEADER])
    @action(detail=True, methods=["post"])
    def receive(self, request, *args, **kwargs):
        found, data = self.get_object(), self.body(ReceiveSerializer)
        return self.answer(
            once(
                self.key(),
                Purchase,
                lambda: services.receive_purchase(found, user=request.user, **data),
            )
        )

    @extend_schema(request=ReturnSerializer, parameters=[IDEMPOTENCY_HEADER])
    @action(detail=True, methods=["post"], url_path="return")
    def return_items(self, request, *args, **kwargs):
        found, data = self.get_object(), self.body(ReturnSerializer)
        return self.answer(
            once(
                self.key(),
                Purchase,
                lambda: services.return_purchase(found, user=request.user, **data),
            )
        )

    @extend_schema(request=PaySupplierSerializer, parameters=[IDEMPOTENCY_HEADER])
    @action(detail=True, methods=["post"], url_path="payments")
    def pay(self, request, *args, **kwargs):
        found, data = self.get_object(), self.body(PaySupplierSerializer)
        return self.answer(
            once(
                self.key(),
                Purchase,
                lambda: services.pay_supplier(found, access=self.access, **data),
            )
        )

    @extend_schema(request={"multipart/form-data": InvoicePhotoSerializer})
    @action(detail=True, methods=["put"], parser_classes=[MultiPartParser])
    def photo(self, request, *args, **kwargs):
        found = self.get_object()
        serializer = InvoicePhotoSerializer(found, data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return self.answer(found)

    @extend_schema(
        parameters=[OpenApiParameter("branch", OpenApiTypes.UUID, required=True)],
        responses=SuggestedItemSerializer(many=True),
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    def suggested(self, request, *args, **kwargs):
        """The shopping list: 4 weeks of use, minus the shelf and what is coming."""
        rows = services.suggested_order(self.branch_from_query())
        return Response(SuggestedItemSerializer(rows, many=True).data)


class SaleViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, StockViewSet):
    """Products sold with a visit, or alone. A record, not a till."""

    queryset = ProductSale.objects.prefetch_related("items__product")
    serializer_class = SaleSerializer
    action_permissions = {
        **dict.fromkeys(["list", "retrieve", "create"], "products.sell"),
        "payments": "payments.record",
        "undo": "payments.refund",
    }
    filters = {"branch": "branch"}

    @extend_schema(parameters=[BRANCH])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(responses={201: SaleSerializer}, parameters=[IDEMPOTENCY_HEADER])
    def create(self, request, *args, **kwargs):
        data = self.body(SaleSerializer)
        method = data.pop("method", None)

        def make():
            sale = services.sell(user=request.user, **data)
            if method and sale.total:
                pay_sale(sale, access=self.access, method=method, amount=sale.total)
            return sale

        return self.answer(once(self.key(), ProductSale, make), status.HTTP_201_CREATED)

    @extend_schema(
        methods=["post"],
        request=NewPaymentSerializer,
        responses={201: PaymentSerializer},
        parameters=[IDEMPOTENCY_HEADER],
    )
    @extend_schema(methods=["get"], responses=PaymentSerializer(many=True))
    @action(detail=True, methods=["get", "post"], pagination_class=None)
    def payments(self, request, *args, **kwargs):
        return record_payments(self, pay_sale)

    @extend_schema(request=ReasonNeededSerializer)
    @action(detail=True, methods=["post"])
    def undo(self, request, *args, **kwargs):
        """The product came back. Refund the client first."""
        data = self.body(ReasonNeededSerializer)
        return self.answer(services.reverse_sale(self.get_object(), access=self.access, **data))


def record_payments(view, pay):
    """Shared by visits and sales: list what was paid, or record one more."""
    target = view.get_object()
    if view.request.method == "GET":
        found = target.payments.select_related("recorded_by").order_by("created_at")
        return Response(PaymentSerializer(found, many=True).data)
    data = view.body(NewPaymentSerializer)
    is_refund = data.get("kind") == Payment.Kind.REFUND
    if is_refund and not view.access.can("payments.refund", target.branch_id):
        raise exceptions.PermissionDenied()
    made = once(view.key(), Payment, lambda: pay(target, access=view.access, **data))
    return Response(PaymentSerializer(made).data, status=status.HTTP_201_CREATED)


class CountViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, StockViewSet):
    """Type what is on the shelf, then see the differences, then save them with a reason."""

    queryset = StockCount.objects.prefetch_related("items__product")
    serializer_class = CountSerializer
    http_method_names = ["get", "post", "put"]
    action_permissions = dict.fromkeys(
        ["list", "retrieve", "create", "typed", "review", "save", "cancel"], "stock.manage"
    )
    filters = {"branch": "branch"}

    @extend_schema(parameters=[BRANCH])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(request=NewCountSerializer, responses={201: CountSerializer})
    def create(self, request, *args, **kwargs):
        data = self.body(NewCountSerializer)
        return self.answer(services.start_count(user=request.user, **data), status.HTTP_201_CREATED)

    @extend_schema(request=TypedSerializer)
    @action(detail=True, methods=["put"], url_path="items")
    def typed(self, request, *args, **kwargs):
        items = self.body(TypedSerializer)["items"]
        return self.answer(services.type_count(self.get_object(), items))

    @extend_schema(request=None)
    @action(detail=True, methods=["post"])
    def review(self, request, *args, **kwargs):
        return self.answer(services.review_count(self.get_object()))

    @extend_schema(request=SaveCountSerializer)
    @action(detail=True, methods=["post"])
    def save(self, request, *args, **kwargs):
        data = self.body(SaveCountSerializer)
        return self.answer(services.save_count(self.get_object(), access=self.access, **data))

    @extend_schema(request=None)
    @action(detail=True, methods=["post"])
    def cancel(self, request, *args, **kwargs):
        return self.answer(services.cancel_count(self.get_object()))


class TransferViewSet(mixins.ListModelMixin, StockViewSet):
    """Out of one branch and into another, in one step."""

    feature = "transfers"
    queryset = StockTransfer.objects.prefetch_related("items__product")
    serializer_class = TransferSerializer
    branch_lookup = "from_branch"
    action_permissions = dict.fromkeys(["list", "create"], "stock.manage")

    @extend_schema(responses={201: TransferSerializer}, parameters=[IDEMPOTENCY_HEADER])
    def create(self, request, *args, **kwargs):
        data = self.body(TransferSerializer)
        made = once(self.key(), StockTransfer, lambda: services.transfer(user=request.user, **data))
        return self.answer(made, status.HTTP_201_CREATED)
