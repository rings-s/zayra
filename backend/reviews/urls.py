from django.urls import path

from . import views

urlpatterns = [
    path("businesses/<uuid:business_id>/reviews", views.ReviewViewSet.as_view({"get": "list"})),
    path("public/businesses/<slug:slug>/reviews", views.PublicReviewsView.as_view()),
    path("me/appointments/<uuid:appointment_id>/review", views.ClientReviewView.as_view()),
]
