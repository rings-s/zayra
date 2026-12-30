from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import views

router = SimpleRouter(trailing_slash=False)
router.register("clients", views.ClientViewSet, basename="client")
router.register("offers", views.OfferViewSet, basename="offer")
router.register("campaigns", views.CampaignViewSet, basename="campaign")

shop = "businesses/<uuid:business_id>"

urlpatterns = [
    path(
        f"{shop}/loyalty-program",
        views.LoyaltyViewSet.as_view({"get": "retrieve", "put": "update"}),
    ),
    path(f"{shop}/loyalty-program/summary", views.LoyaltyViewSet.as_view({"get": "summary"})),
    path(f"{shop}/win-back", views.WinBackViewSet.as_view({"get": "retrieve", "put": "update"})),
    path(f"{shop}/performance", views.PerformanceViewSet.as_view({"get": "retrieve"})),
    path(f"{shop}/", include(router.urls)),
    path("public/businesses/<slug:slug>/offers", views.PublicOffersView.as_view()),
    path("me/loyalty", views.MyLoyaltyView.as_view()),
    path("me/share-link", views.ShareLinkView.as_view()),
]
