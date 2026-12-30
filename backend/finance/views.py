import csv
from datetime import date

from businesses.export import safe_cell
from businesses.models import Branch
from common.idempotency import IDEMPOTENCY_HEADER, idempotency_key
from common.viewsets import BusinessViewSet
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import exceptions, mixins, serializers, status
from rest_framework.decorators import action
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response

from . import ledger, reports, services
from .models import (
    CashDay,
    Expense,
    ExpenseCategory,
    LedgerEntry,
    Payment,
    RecurringExpense,
    StaffPayout,
)
from .serializers import (
    CashDaySerializer,
    CashMoveSerializer,
    CloseDrawerSerializer,
    CommissionSerializer,
    ConfirmBillSerializer,
    DueBillSerializer,
    ExpenseCategorySerializer,
    ExpenseNoteSerializer,
    ExpenseSerializer,
    LedgerEntrySerializer,
    MonthSerializer,
    NewPayoutSerializer,
    OpenDrawerSerializer,
    OwedSerializer,
    PaymentSerializer,
    PayoutSerializer,
    RecurringExpenseSerializer,
    ReportQuerySerializer,
    ReportSerializer,
)

FROM, TO = OpenApiParameter("from", OpenApiTypes.DATE), OpenApiParameter("to", OpenApiTypes.DATE)
BRANCH, STAFF = (
    OpenApiParameter("branch", OpenApiTypes.UUID),
    OpenApiParameter("staff", OpenApiTypes.UUID),
)


class ListFilterSerializer(serializers.Serializer):
    branch = serializers.UUIDField(required=False)
    staff = serializers.UUIDField(required=False)
    unpaid = serializers.BooleanField(required=False)
    kind = serializers.CharField(required=False)
    method = serializers.CharField(required=False)
    type = serializers.CharField(required=False)

    def get_fields(self):
        dates = {name: serializers.DateField(required=False) for name in ("from", "to")}
        return {**super().get_fields(), **dates}


class MoneyViewSet(BusinessViewSet):
    feature = "payments"
    branch_lookup = "branch"
    # Which of ListFilterSerializer's fields filter this list, and by which lookup.
    filters: dict[str, str] = {}

    def body(self, serializer_class, **kwargs):
        serializer = serializer_class(
            data=self.request.data, context=self.get_serializer_context(), **kwargs
        )
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def key(self):
        user = f"user:{self.request.user.pk}:{self.access.business.pk}"
        return idempotency_key(self.request, f"{user}:{self.basename}:{self.action}")

    def answer(self, obj, status_code=status.HTTP_200_OK):
        fresh = self.queryset.all().get(pk=obj.pk)
        return Response(self.get_serializer(fresh).data, status=status_code)

    def query(self):
        # As a plain dict: a form without "unpaid" would mean unpaid=false.
        query = ListFilterSerializer(data=self.request.query_params.dict())
        query.is_valid(raise_exception=True)
        return query.validated_data

    def filter_queryset(self, queryset):
        if self.action != "list":
            return queryset
        asked = self.query()
        return queryset.filter(
            **{lookup: asked[name] for name, lookup in self.filters.items() if name in asked}
        )


DATES = {"from": "date__gte", "to": "date__lte"}


class PaymentViewSet(mixins.ListModelMixin, MoneyViewSet):
    """Money in, newest first. Record one on a visit or a sale."""

    queryset = Payment.objects.select_related("recorded_by")
    serializer_class = PaymentSerializer
    action_permissions = {"list": "payments.record"}
    filters = {**DATES, "branch": "branch", "kind": "kind", "method": "method"}

    @extend_schema(
        parameters=[
            *(FROM, TO, BRANCH),
            OpenApiParameter("kind", str, enum=Payment.Kind.values),
            OpenApiParameter("method", str, enum=Payment.Method.values),
        ]
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)


class ExpenseCategoryViewSet(mixins.ListModelMixin, mixins.CreateModelMixin, MoneyViewSet):
    queryset = ExpenseCategory.objects.all()
    serializer_class = ExpenseCategorySerializer
    branch_lookup = None
    any_branch_may_write = frozenset({"create"})
    action_permissions = dict.fromkeys(["list", "create"], "money.view")

    def perform_create(self, serializer):
        name = serializer.validated_data["name"]
        serializer.instance, _ = ExpenseCategory.objects.get_or_create(
            business=self.access.business, name=name
        )


class ExpenseViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin, MoneyViewSet
):
    """Three fields are enough: amount, kind and date. Undo one to correct it."""

    queryset = Expense.objects.select_related("recorded_by")
    serializer_class = ExpenseSerializer
    parser_classes = [JSONParser, MultiPartParser]
    cursor_ordering = ("-date", "-created_at")
    action_permissions = dict.fromkeys(
        ["list", "retrieve", "create", "partial_update", "undo"], "money.view"
    )
    filters = {**DATES, "branch": "branch", "kind": "kind"}

    @extend_schema(
        parameters=[FROM, TO, BRANCH, OpenApiParameter("kind", str, description="Such as rent.")]
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(parameters=[IDEMPOTENCY_HEADER])
    def create(self, request, *args, **kwargs):
        data = self.body(ExpenseSerializer)
        made = services.once(
            self.key(), Expense, lambda: services.add_expense(access=self.access, **data)
        )
        return self.answer(made, status.HTTP_201_CREATED)

    @extend_schema(request=ExpenseNoteSerializer, responses=ExpenseSerializer)
    def partial_update(self, request, *args, **kwargs):
        """Only the note and the photo. The money part is final."""
        expense = self.get_object()
        serializer = ExpenseNoteSerializer(expense, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return self.answer(expense)

    @extend_schema(request=None)
    @action(detail=True, methods=["post"])
    def undo(self, request, *args, **kwargs):
        return self.answer(services.undo_expense(self.get_object(), access=self.access))


class RecurringExpenseViewSet(
    mixins.ListModelMixin, mixins.CreateModelMixin, mixins.UpdateModelMixin, MoneyViewSet
):
    """Monthly bills. We suggest them; nothing is recorded until someone confirms."""

    queryset = RecurringExpense.objects.all()
    serializer_class = RecurringExpenseSerializer
    http_method_names = ["get", "post", "patch"]
    action_permissions = dict.fromkeys(
        ["list", "create", "partial_update", "due", "confirm"], "money.view"
    )

    def perform_create(self, serializer):
        serializer.save(business=self.access.business)

    @extend_schema(responses=DueBillSerializer(many=True))
    @action(detail=False, methods=["get"], pagination_class=None)
    def due(self, request, *args, **kwargs):
        """This month's bills that nobody has recorded yet."""
        today = ledger.local_today(self.access.business)
        found = services.bills_to_confirm(self.get_queryset(), today)
        rows = [{"bill": bill, "due": day} for bill, day in found]
        return Response(
            DueBillSerializer(rows, many=True, context=self.get_serializer_context()).data
        )

    @extend_schema(request=ConfirmBillSerializer, responses={201: ExpenseSerializer})
    @action(detail=True, methods=["post"])
    def confirm(self, request, *args, **kwargs):
        bill, data = self.get_object(), self.body(ConfirmBillSerializer)
        made = services.confirm_bill(bill, access=self.access, **data)
        return Response(
            ExpenseSerializer(made, context=self.get_serializer_context()).data,
            status=status.HTTP_201_CREATED,
        )


class CashDayViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, MoneyViewSet):
    """One drawer per branch. The day opens by itself; a person counts and closes it."""

    queryset = CashDay.objects.prefetch_related("moves")
    serializer_class = CashDaySerializer
    cursor_ordering = ("-date", "pk")
    action_permissions = {
        **dict.fromkeys(["list", "retrieve", "create", "moves", "close"], "cash.count"),
    }
    filters = {**DATES, "branch": "branch"}

    @extend_schema(parameters=[FROM, TO, BRANCH])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(request=OpenDrawerSerializer, responses={201: CashDaySerializer})
    def create(self, request, *args, **kwargs):
        """Only for a branch's first day: how much cash is in the drawer now."""
        data = self.body(OpenDrawerSerializer)
        day = services.open_drawer(data["branch"], opening=data["opening"])
        return self.answer(day, status.HTTP_201_CREATED)

    @extend_schema(request=CashMoveSerializer)
    @action(detail=True, methods=["post"])
    def moves(self, request, *args, **kwargs):
        day, data = self.get_object(), self.body(CashMoveSerializer)
        if data["direction"] == "out" and not self.access.can("cash.manage", day.branch_id):
            raise exceptions.PermissionDenied()
        return self.answer(services.move_cash(day, access=self.access, **data))

    @extend_schema(request=CloseDrawerSerializer)
    @action(detail=True, methods=["post"])
    def close(self, request, *args, **kwargs):
        data = self.body(CloseDrawerSerializer)
        return self.answer(services.close_drawer(self.get_object(), access=self.access, **data))


class LedgerViewSet(mixins.ListModelMixin, MoneyViewSet):
    """The money history behind every number."""

    queryset = LedgerEntry.objects.select_related("staff")
    serializer_class = LedgerEntrySerializer
    cursor_ordering = ("-date", "-created_at", "pk")
    action_permissions = {"list": "money.view"}
    filters = {**DATES, "branch": "branch", "staff": "staff", "type": "type"}

    @extend_schema(
        parameters=[
            *(FROM, TO, BRANCH, STAFF),
            OpenApiParameter("type", str, enum=LedgerEntry.Type.values),
        ]
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)


class CommissionViewSet(mixins.ListModelMixin, MoneyViewSet):
    """The visits behind someone's pay. Without `commission.view`, only your own."""

    queryset = LedgerEntry.objects.filter(type="commission").select_related(
        "staff", "appointment__service", "payout_entry"
    )
    serializer_class = CommissionSerializer
    cursor_ordering = ("-date", "-created_at", "pk")
    action_permissions = {"list": "commission.own"}
    filters = {**DATES, "branch": "branch", "staff": "staff", "unpaid": "payout_entry__isnull"}

    def get_queryset(self):
        queryset = super().get_queryset()
        if getattr(self, "swagger_fake_view", False):
            return queryset
        own = queryset.filter(staff__user=self.request.user)
        if not self.access.has("commission.view"):
            return own
        return own | self.access.scope(queryset, "commission.view")

    @extend_schema(
        parameters=[FROM, TO, BRANCH, STAFF, OpenApiParameter("unpaid", OpenApiTypes.BOOL)]
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)


class PayoutViewSet(mixins.ListModelMixin, MoneyViewSet):
    feature = "commission"
    queryset = StaffPayout.objects.select_related("staff")
    serializer_class = PayoutSerializer
    branch_lookup = None
    action_permissions = dict.fromkeys(["list", "create"], "payouts.manage")
    filters = {"staff": "staff"}

    @extend_schema(parameters=[STAFF])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(
        request=NewPayoutSerializer,
        responses={201: PayoutSerializer},
        parameters=[IDEMPOTENCY_HEADER],
    )
    def create(self, request, *args, **kwargs):
        """Pays everything unpaid up to a day, so nothing is paid twice or forgotten."""
        data = self.body(NewPayoutSerializer)
        made = services.once(
            self.key(), StaffPayout, lambda: services.pay_staff(access=self.access, **data)
        )
        return self.answer(made, status.HTTP_201_CREATED)


class OwedViewSet(BusinessViewSet):
    """What we owe, and what clients owe us (MONEY-8)."""

    queryset = LedgerEntry.objects.none()
    branch_lookup = "branch"
    action_permissions = {"retrieve": "money.view"}

    @extend_schema(responses=OwedSerializer)
    def retrieve(self, request, *args, **kwargs):
        return Response(OwedSerializer(reports.owed(self.access)).data)


class MonthViewSet(BusinessViewSet):
    """Look over a month, then finish it. After that it never changes."""

    queryset = LedgerEntry.objects.none()
    lookup_field = "month"
    action_permissions = {"retrieve": "months.close", "close": "months.close"}
    feature = "payments"

    def month(self):
        try:
            return date.fromisoformat(f"{self.kwargs['month']}-01")
        except ValueError:
            raise Http404 from None

    @extend_schema(responses=MonthSerializer, parameters=[OpenApiParameter("month", str, "path")])
    def retrieve(self, request, *args, **kwargs):
        return Response(
            MonthSerializer(services.month_review(self.access.business, self.month())).data
        )

    @extend_schema(
        request=None,
        responses=MonthSerializer,
        parameters=[OpenApiParameter("month", str, "path")],
    )
    @action(detail=True, methods=["post"])
    def close(self, request, *args, **kwargs):
        services.close_month(self.month(), access=self.access)
        return self.retrieve(request)


class ReportViewSet(BusinessViewSet):
    queryset = LedgerEntry.objects.none()
    lookup_field = "name"
    branch_lookup = "branch"
    action_permissions = {"retrieve": "reports.view"}

    @extend_schema(
        parameters=[
            OpenApiParameter("name", str, "path", enum=list(reports.REPORTS)),
            ReportQuerySerializer,
        ],
        responses=ReportSerializer,
    )
    def retrieve(self, request, name, *args, **kwargs):
        """One question per report. Add `export=csv` for a file."""
        if name not in reports.REPORTS:
            raise Http404
        run, permission = reports.REPORTS[name]
        if not self.access.has(permission):
            raise exceptions.PermissionDenied()
        query = ReportQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        asked, branch = query.validated_data, None
        if "branch" in asked:
            branch = get_object_or_404(
                self.access.scope(
                    Branch.objects.filter(business=self.access.business), permission, "pk"
                ),
                pk=asked["branch"],
            )
        today = ledger.local_today(self.access.business, branch)
        start = asked.get("start") or ledger.month_of(asked.get("end") or today)
        end = asked.get("end") or reports.month_end(start)
        if end < start or (end - start).days > 366:
            raise serializers.ValidationError({"end": ["Choose up to one year."]})
        scope = reports.Scope(self.access, permission, start, end, branch)
        summary, rows = run(scope)
        if "export" in asked:
            return self.as_csv(name, scope, rows)
        return Response(
            {
                "report": name,
                "start": start,
                "end": end,
                "is_estimated": reports.is_estimated(scope),
                "summary": summary,
                "rows": rows,
            }
        )

    def as_csv(self, name, scope, rows):
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = (
            f'attachment; filename="zayra-{name}-{scope.start}-{scope.end}.csv"'
        )
        response.write("\ufeff")  # makes Excel read Arabic correctly
        writer = csv.writer(response)
        columns = list(rows[0]) if rows else []
        arabic = self.request.user.language == "ar"
        writer.writerow(
            [reports.TITLES_AR[c] if arabic else c.replace("_", " ").capitalize() for c in columns]
        )
        writer.writerows([safe_cell(row[column]) for column in columns] for row in rows)
        return response
