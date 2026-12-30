from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import views

router = SimpleRouter(trailing_slash=False)
router.register("services", views.ServiceViewSet, basename="service")
router.register("appointments", views.AppointmentViewSet, basename="appointment")
router.register("requests", views.RequestViewSet, basename="request")
router.register("waitlist", views.WaitlistViewSet, basename="waitlist")

mine = "me/appointments/<uuid:appointment_id>"

urlpatterns = [
    path(
        "businesses/<uuid:business_id>/check-ins",
        views.AppointmentViewSet.as_view({"post": "check_in"}),
    ),
    path("businesses/<uuid:business_id>/", include(router.urls)),
    path("public/search", views.SearchView.as_view()),
    path("public/businesses/<slug:slug>/services", views.PublicServicesView.as_view()),
    path("public/branches/<uuid:branch_id>/availability", views.AvailabilityView.as_view()),
    path("me/appointments", views.ClientAppointmentListView.as_view()),
    path(mine, views.ClientAppointmentView.as_view()),
    path(f"{mine}/confirm", views.ClientConfirmView.as_view()),
    path(f"{mine}/reschedule", views.ClientRescheduleView.as_view()),
    path(f"{mine}/cancel", views.ClientCancelView.as_view()),
    path("me/requests", views.ClientRequestsView.as_view()),
    path("me/waitlist", views.ClientWaitlistListView.as_view()),
    path("me/waitlist/<uuid:entry_id>", views.ClientWaitlistView.as_view()),
]
