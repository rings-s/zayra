from django.urls import path

from .views import BillingViewSet, PolarWebhookView

urlpatterns = [
    path("businesses/<uuid:business_id>/billing", BillingViewSet.as_view({"get": "retrieve"})),
    path(
        "businesses/<uuid:business_id>/billing/checkout",
        BillingViewSet.as_view({"post": "checkout"}),
    ),
    path(
        "businesses/<uuid:business_id>/billing/portal", BillingViewSet.as_view({"post": "portal"})
    ),
    path(
        "businesses/<uuid:business_id>/billing/keep",
        BillingViewSet.as_view({"get": "keep", "put": "choose"}),
    ),
    path("webhooks/polar", PolarWebhookView.as_view()),
]
