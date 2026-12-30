from accounts.views import ClientView
from bookings.models import Appointment
from businesses.models import Business
from businesses.views import PublicView
from common.viewsets import BusinessViewSet
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import generics, mixins, status
from rest_framework.response import Response

from .models import Review
from .serializers import ReviewSerializer
from .services import add_review


class ReviewViewSet(mixins.ListModelMixin, BusinessViewSet):
    queryset = Review.objects.select_related("client", "staff")
    serializer_class = ReviewSerializer
    branch_lookup = "staff__branch"
    action_permissions = {"list": "reviews.view"}


class PublicReviewsView(PublicView, generics.ListAPIView):
    queryset = Review.objects.select_related("client", "staff")
    serializer_class = ReviewSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Review.objects.none()
        business = get_object_or_404(Business, slug=self.kwargs["slug"])
        return super().get_queryset().filter(business=business)


class ClientReviewView(ClientView):
    @extend_schema(request=ReviewSerializer, responses={201: ReviewSerializer})
    def post(self, request, appointment_id):
        appointment = get_object_or_404(
            Appointment.objects.select_related("client", "staff"),
            pk=appointment_id,
            client=request.user,
        )
        serializer = ReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        review = add_review(appointment, **serializer.validated_data)
        return Response(ReviewSerializer(review).data, status=status.HTTP_201_CREATED)
