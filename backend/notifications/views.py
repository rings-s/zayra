import json
import logging

from accounts.views import ClientView
from common.phone import normalize_phone
from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .content import STOP_WORDS
from .models import MessagePreference, TelnyxEvent
from .sender import telnyx_client
from .serializers import ClientDeviceSerializer, MessagePreferenceSerializer
from .services import stop_marketing
from .tasks import process_telnyx_event

logger = logging.getLogger(__name__)


class ClientDeviceView(ClientView):
    @extend_schema(request=ClientDeviceSerializer, responses={204: None})
    def put(self, request):
        serializer = ClientDeviceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(client=request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MessagePreferenceView(ClientView):
    @extend_schema(responses=MessagePreferenceSerializer(many=True))
    def get(self, request):
        preferences = MessagePreference.objects.filter(client=request.user)
        return Response(MessagePreferenceSerializer(preferences, many=True).data)

    @extend_schema(request=MessagePreferenceSerializer, responses=MessagePreferenceSerializer)
    def put(self, request):
        serializer = MessagePreferenceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        preference, _ = MessagePreference.objects.update_or_create(
            client=request.user,
            business=serializer.validated_data["business"],
            defaults={
                "marketing_allowed": serializer.validated_data.get("marketing_allowed", False)
            },
        )
        return Response(MessagePreferenceSerializer(preference).data)


class TelnyxWebhookView(APIView):
    """Delivery updates. Verify, save once, answer, and do the work in a job."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(exclude=True)
    def post(self, request):
        try:
            body = request.body.decode()
            telnyx_client().webhooks.unwrap(body, headers=request.headers)
        except ValueError:  # bad signature, old timestamp or unreadable body
            return Response(status=status.HTTP_403_FORBIDDEN)
        event = json.loads(body).get("data") or {}
        payload = event.get("payload") or {}
        if event.get("event_type") == "message.received":
            self.read_answer(payload)
            return Response(status=status.HTTP_202_ACCEPTED)
        recipients = payload.get("to")
        if (
            event.get("event_type") not in ("message.sent", "message.finalized")
            or not event.get("id")
            or not payload.get("id")
            or not isinstance(recipients, list)
            or not recipients
        ):
            return Response(status=status.HTTP_202_ACCEPTED)
        cost = payload.get("cost") or {}
        errors = [
            " ".join(str(error.get(key) or "") for key in ("code", "title", "detail"))
            for error in payload.get("errors") or []
        ]
        saved, _ = TelnyxEvent.objects.get_or_create(
            event_id=event["id"],
            defaults={
                "type": event["event_type"],
                "data": {
                    "message_id": payload["id"],
                    "status": recipients[0].get("status") or "",
                    "cost": cost.get("amount"),
                    "cost_currency": cost.get("currency"),
                    "errors": "; ".join(errors)[:300],
                },
            },
        )
        if saved.processed_at is None:
            transaction.on_commit(lambda: process_telnyx_event.delay(saved.event_id))
        return Response(status=status.HTTP_202_ACCEPTED)

    def read_answer(self, payload):
        """The one chat reply we act on: STOP. Nothing from the message is stored or logged."""
        body = payload.get("body") or {}
        text = payload.get("text") or body.get("text") or ""
        if isinstance(text, dict):
            text = text.get("body") or ""
        sent_from = payload.get("from") or {}
        phone = sent_from.get("phone_number") or body.get("from") or ""
        if str(text).strip(" .!").casefold() not in STOP_WORDS:
            return
        try:
            stop_marketing(normalize_phone(phone))
        except ValueError:
            logger.warning("Someone asked to stop messages from a number we cannot read")
