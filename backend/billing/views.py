from ipaddress import ip_address
from uuid import UUID

from common.viewsets import BusinessViewSet
from django.conf import settings
from django.db import transaction
from drf_spectacular.utils import extend_schema
from polar.webhooks import PolarWebhookError, PolarWebhookUnknownTypeError, validate_event
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView

from . import services
from .keep import choose
from .models import PolarEvent, Subscription
from .serializers import (
    CheckoutSerializer,
    ChooseSerializer,
    KeepSerializer,
    LinkSerializer,
    SubscriptionSerializer,
)
from .tasks import process_polar_event

HANDLED = frozenset({"customer.state_changed", "subscription.past_due", "subscription.revoked"})


class BillingViewSet(BusinessViewSet):
    """Owners paying Zayra. Client payments to shops never come here."""

    queryset = Subscription.objects.all()
    serializer_class = SubscriptionSerializer
    action_permissions = dict.fromkeys(
        ["retrieve", "checkout", "portal", "keep", "choose"], "billing.manage"
    )
    allowed_when_ended = frozenset({"checkout", "portal"})

    def retrieve(self, request, *args, **kwargs):
        return Response(self.get_serializer(self.access.business.subscription).data)

    @extend_schema(request=CheckoutSerializer, responses=LinkSerializer)
    def checkout(self, request, *args, **kwargs):
        serializer = CheckoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        url = services.start_checkout(
            business=self.access.business,
            user=request.user,
            ip_address=_public_ip(request),
            **serializer.validated_data,
        )
        return Response({"url": url})

    @extend_schema(responses=KeepSerializer)
    def keep(self, request, *args, **kwargs):
        """Who works and who is paused, with the visits each still has."""
        return Response(KeepSerializer.of(self.access.business.subscription).data)

    @extend_schema(request=ChooseSerializer, responses=KeepSerializer)
    def choose(self, request, *args, **kwargs):
        """Send every branch and person to keep. The others are paused, never deleted."""
        serializer = ChooseSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        choose(access=self.access, **serializer.validated_data)
        subscription = self.get_queryset().select_related("business").get()
        return Response(KeepSerializer.of(subscription).data)

    @extend_schema(request=None, responses=LinkSerializer)
    def portal(self, request, *args, **kwargs):
        return Response({"url": services.open_portal(self.access.business)})


class PolarWebhookView(APIView):
    """Verify, save once, answer, and do the work in a job."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(exclude=True)
    def post(self, request):
        try:
            # The versioned `validate_event` also builds readers for every event type, which
            # holds the first webhook of each process for seconds. We need only two fields.
            event = validate_event(
                request.body, dict(request.headers), settings.POLAR_WEBHOOK_SECRET, HANDLED, dict
            )
        except PolarWebhookUnknownTypeError:
            return Response(status=status.HTTP_202_ACCEPTED)
        except PolarWebhookError:
            return Response(status=status.HTTP_403_FORBIDDEN)
        saved, _ = PolarEvent.objects.get_or_create(
            webhook_id=request.headers["webhook-id"],
            defaults={"type": event["type"], "business_id": _business_id(event.get("data") or {})},
        )
        if saved.processed_at is None:
            # If the queue is down this fails, and Polar sends the event again.
            transaction.on_commit(lambda: process_polar_event.delay(saved.webhook_id))
        return Response(status=status.HTTP_202_ACCEPTED)


def _public_ip(request):
    """The owner's address, read the same way as for throttling (see NUM_PROXIES)."""
    try:
        found = ip_address(BaseThrottle().get_ident(request))
    except ValueError, TypeError:
        return None
    return str(found) if found.is_global else None


def _business_id(data):
    external_id = data.get("external_id") or (data.get("customer") or {}).get("external_id")
    try:
        return UUID(external_id)
    except TypeError, ValueError, AttributeError:
        return None
