from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import views

router = SimpleRouter(trailing_slash=False)
router.register("staff", views.StaffViewSet, basename="staff")

urlpatterns = [
    path("businesses/<uuid:business_id>/", include(router.urls)),
    path("public/businesses/<slug:slug>/staff", views.PublicStaffView.as_view()),
]
