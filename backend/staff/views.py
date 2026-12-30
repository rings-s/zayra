from businesses.models import Business
from businesses.views import PublicView
from common.viewsets import BusinessViewSet
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, status
from rest_framework.decorators import action
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response

from . import services
from .models import Staff, TimeOff
from .serializers import (
    PublicStaffSerializer,
    ShiftSerializer,
    StaffSerializer,
    TimeOffSerializer,
)


class StaffViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    BusinessViewSet,
):
    """The team (STAFF-1). Nobody is deleted: turn `is_active` off, and past visits stay correct."""

    queryset = Staff.objects.prefetch_related("services", "schedule")
    serializer_class = StaffSerializer
    parser_classes = [JSONParser, MultiPartParser]
    http_method_names = ["get", "post", "patch", "put", "delete"]
    branch_lookup = "branch"
    action_permissions = {
        "list": "team.view",
        "retrieve": "team.view",
        "create": "team.manage",
        "partial_update": "team.manage",
        "schedule": "team.manage",
        "time_off": "team.manage",
        "remove_time_off": "team.manage",
    }

    @extend_schema(exclude=True)
    def update(self, request, *args, **kwargs):
        if not kwargs.get("partial"):
            self.http_method_not_allowed(request)
        return super().update(request, *args, **kwargs)

    def perform_create(self, serializer):
        serializer.instance = services.add_staff(access=self.access, **serializer.validated_data)

    def perform_update(self, serializer):
        serializer.instance = services.change_staff(
            access=self.access, staff=serializer.instance, **serializer.validated_data
        )

    @extend_schema(request=ShiftSerializer(many=True), responses=StaffSerializer)
    @action(detail=True, methods=["put"])
    def schedule(self, request, *args, **kwargs):
        """Replace the whole week. Send two shifts for a day to make a split shift."""
        staff = self.get_object()
        services.refuse_paused(staff)
        shifts = ShiftSerializer(data=request.data, many=True, max_length=28)
        shifts.is_valid(raise_exception=True)
        services.set_schedule(staff, shifts.validated_data)
        return Response(self.get_serializer(self.get_object()).data)

    @extend_schema(methods=["get"], responses=TimeOffSerializer(many=True))
    @extend_schema(methods=["post"], request=TimeOffSerializer, responses={201: TimeOffSerializer})
    @action(detail=True, methods=["get", "post"], url_path="time-off", pagination_class=None)
    def time_off(self, request, *args, **kwargs):
        staff = self.get_object()
        if request.method == "GET":
            return Response(TimeOffSerializer(staff.time_off.order_by("start_at"), many=True).data)
        services.refuse_paused(staff)
        serializer = TimeOffSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(staff=staff, business=self.access.business)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @extend_schema(parameters=[OpenApiParameter("time_off_id", str, "path")], responses={204: None})
    @action(detail=True, methods=["delete"], url_path="time-off/(?P<time_off_id>[0-9a-f-]{36})")
    def remove_time_off(self, request, time_off_id, *args, **kwargs):
        staff = self.get_object()
        services.refuse_paused(staff)
        get_object_or_404(TimeOff, staff=staff, pk=time_off_id).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class PublicStaffView(PublicView):
    @extend_schema(responses=PublicStaffSerializer(many=True))
    def get(self, request, slug):
        business = get_object_or_404(Business, slug=slug)
        team = Staff.objects.bookable().filter(business=business).prefetch_related("services")
        return Response(PublicStaffSerializer(team, many=True, context={"request": request}).data)
