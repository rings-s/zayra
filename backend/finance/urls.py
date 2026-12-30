from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import views

router = SimpleRouter(trailing_slash=False)
router.register("payments", views.PaymentViewSet, basename="payment")
router.register("expenses", views.ExpenseViewSet, basename="expense")
router.register("expense-categories", views.ExpenseCategoryViewSet, basename="expense-category")
router.register("recurring-expenses", views.RecurringExpenseViewSet, basename="recurring-expense")
router.register("cash-days", views.CashDayViewSet, basename="cash-day")
router.register("ledger", views.LedgerViewSet, basename="ledger")
router.register("commissions", views.CommissionViewSet, basename="commission")
router.register("payouts", views.PayoutViewSet, basename="payout")
router.register("periods", views.MonthViewSet, basename="period")
router.register("reports", views.ReportViewSet, basename="report")

urlpatterns = [
    path("businesses/<uuid:business_id>/owed", views.OwedViewSet.as_view({"get": "retrieve"})),
    path("businesses/<uuid:business_id>/", include(router.urls)),
]
