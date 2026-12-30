from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import views

router = SimpleRouter(trailing_slash=False)
router.register("branches", views.BranchViewSet, basename="branch")
router.register("social-links", views.SocialLinkViewSet, basename="social-link")
router.register("rooms", views.RoomViewSet, basename="room")

urlpatterns = [
    path("businesses", views.BusinessListView.as_view()),
    path(
        "businesses/<uuid:business_id>/profile",
        views.ProfileViewSet.as_view({"get": "retrieve", "patch": "partial_update"}),
    ),
    path("businesses/<uuid:business_id>/export", views.ExportViewSet.as_view({"post": "create"})),
    path("businesses/<uuid:business_id>/", include(router.urls)),
    path("public/businesses/by-code/<str:code>", views.PublicBusinessByCodeView.as_view()),
    path("public/businesses/<slug:slug>", views.PublicBusinessView.as_view()),
]
