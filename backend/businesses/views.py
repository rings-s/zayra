from common.viewsets import BusinessViewSet
from django.db.models import Prefetch
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, status
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import services
from .export import export_business
from .models import Branch, Business, Room, SocialLink
from .serializers import (
    BranchSerializer,
    BusinessSerializer,
    NewBusinessSerializer,
    PublicBusinessSerializer,
    RoomSerializer,
    SocialLinkSerializer,
)


class BusinessListView(APIView):
    @extend_schema(responses=BusinessSerializer(many=True), operation_id="businesses_mine")
    def get(self, request):
        businesses = Business.objects.filter(memberships__user=request.user).distinct()
        return Response(BusinessSerializer(businesses, many=True).data)

    @extend_schema(request=NewBusinessSerializer, responses={201: BusinessSerializer})
    def post(self, request):
        serializer = NewBusinessSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        business = services.create_business(owner=request.user, **serializer.validated_data)
        return Response(BusinessSerializer(business).data, status=status.HTTP_201_CREATED)


class ProfileViewSet(BusinessViewSet):
    """The business itself: what clients see on its page."""

    queryset = Business.objects.all()
    serializer_class = BusinessSerializer
    parser_classes = [JSONParser, MultiPartParser]
    action_permissions = {"retrieve": "business.view", "partial_update": "business.manage"}

    def retrieve(self, request, *args, **kwargs):
        return Response(self.get_serializer(self.access.business).data)

    def partial_update(self, request, *args, **kwargs):
        serializer = self.get_serializer(self.access.business, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class ExportViewSet(BusinessViewSet):
    """The owner's data belongs to the owner, so this works after the plan ends too."""

    queryset = Business.objects.all()
    action_permissions = {"create": "data.export"}
    allowed_when_ended = frozenset({"create"})

    @extend_schema(request=None, responses={(200, "application/zip"): OpenApiTypes.BINARY})
    def create(self, request, *args, **kwargs):
        """A ZIP of CSV files: clients, visits, team, stock, money, stamps, offers, reviews."""
        business = self.access.business
        return FileResponse(
            export_business(self.access, request.user.language),
            as_attachment=True,
            filename=f"zayra-{business.slug}-{timezone.now():%Y-%m-%d}.zip",
            content_type="application/zip",
        )


class BranchViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    BusinessViewSet,
):
    queryset = Branch.objects.all()
    serializer_class = BranchSerializer
    stopped_when_paused = frozenset({"partial_update"})
    http_method_names = ["get", "post", "patch"]
    action_permissions = {
        "list": "business.view",
        "retrieve": "business.view",
        "create": "branches.manage",
        "partial_update": "branches.manage",
    }

    def perform_create(self, serializer):
        serializer.instance = services.add_branch(self.access.business, **serializer.validated_data)


class SocialLinkViewSet(
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    BusinessViewSet,
):
    queryset = SocialLink.objects.all()
    serializer_class = SocialLinkSerializer
    http_method_names = ["get", "post", "patch", "delete"]
    action_permissions = {
        "list": "business.view",
        "create": "business.manage",
        "partial_update": "business.manage",
        "destroy": "business.manage",
    }

    def perform_create(self, serializer):
        serializer.save(business=self.access.business)


class RoomViewSet(
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    BusinessViewSet,
):
    """Rooms, chairs and beds (DESK-2). Turn one off with `is_active`; visits keep their room."""

    queryset = Room.objects.prefetch_related("services")
    serializer_class = RoomSerializer
    http_method_names = ["get", "post", "patch"]
    branch_lookup = "branch"
    stopped_when_paused = frozenset({"partial_update"})
    action_permissions = {
        "list": "business.view",
        "create": "team.manage",
        "partial_update": "team.manage",
    }

    def perform_create(self, serializer):
        serializer.save(business=self.access.business)


class PublicView(APIView):
    """Browsing never asks for sign-in."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "public"


class PublicBusinessView(PublicView):
    @extend_schema(responses=PublicBusinessSerializer)
    def get(self, request, slug):
        business = get_object_or_404(
            Business.objects.select_related("subscription").prefetch_related(
                Prefetch("branches", queryset=Branch.objects.filter(is_paused=False)),
                "social_links",
            ),
            slug=slug,
        )
        return Response(PublicBusinessSerializer(business, context={"request": request}).data)


class PublicBusinessByCodeView(PublicBusinessView):
    """For a client who installed the app and types the short code from the salon's link."""

    @extend_schema(responses=PublicBusinessSerializer)
    def get(self, request, code):
        business = get_object_or_404(Business, code=code.upper())
        return super().get(request, business.slug)
