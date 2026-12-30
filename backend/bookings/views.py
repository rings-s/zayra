from accounts.models import Client
from accounts.services import request_phone_code
from accounts.views import ClientView, valid
from billing.access import takes_bookings
from businesses.models import Branch, Business, BusinessClient
from businesses.views import PublicView
from common.exceptions import DomainError
from common.idempotency import IDEMPOTENCY_HEADER, idempotency_key
from common.phone import normalize_phone
from common.viewsets import BusinessViewSet
from django.db.models import OuterRef, Q, Subquery
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from finance.serializers import NewPaymentSerializer, PaymentSerializer, ReasonNeededSerializer
from finance.services import pay_visit
from growth import offers
from inventory.views import record_payments
from rest_framework import exceptions, generics, mixins, serializers, status
from rest_framework.decorators import action
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle
from staff.models import Staff

from . import services
from .availability import Calendar, day_bounds
from .models import Appointment, BookingRequest, Service, WaitlistEntry
from .search import search
from .serializers import (
    AcceptRequestSerializer,
    AppointmentSerializer,
    AvailabilityQuerySerializer,
    BookingRequestSerializer,
    CheckInSerializer,
    ClientAppointmentSerializer,
    ClientBookingSerializer,
    ClientRequestDetailSerializer,
    ClientRequestSerializer,
    ClientRescheduleSerializer,
    ClientWaitlistDetailSerializer,
    ClientWaitlistSerializer,
    HeldAppointmentSerializer,
    NewAppointmentSerializer,
    PublicServiceSerializer,
    ReasonSerializer,
    RewardChoiceSerializer,
    RoomChoiceSerializer,
    SearchQuerySerializer,
    SearchResultSerializer,
    ServiceSerializer,
    SlotChoiceSerializer,
    SlotSerializer,
    WaitlistSerializer,
)

# --- Owner dashboard --------------------------------------------------------------------


class ServiceViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    BusinessViewSet,
):
    """Turn a service off with `is_active`; past visits keep it."""

    queryset = Service.objects.all()
    serializer_class = ServiceSerializer
    parser_classes = [JSONParser, MultiPartParser]
    http_method_names = ["get", "post", "patch"]
    action_permissions = {
        "list": "business.view",
        "retrieve": "business.view",
        "create": "business.manage",
        "partial_update": "business.manage",
    }

    def perform_create(self, serializer):
        serializer.save(business=self.access.business)


def with_client_label(queryset):
    """The client's name as this shop knows it, never another shop's version."""
    known = BusinessClient.objects.filter(business=OuterRef("business"), client=OuterRef("client"))
    return queryset.annotate(
        client_label=Subquery(known.values("name")[:1]),
        client_note=Subquery(known.values("notes")[:1]),
    )


class VisitScopedViewSet(BusinessViewSet):
    """Rows with a branch and a staff member. People with the staff role only reach their own."""

    branch_lookup = "branch"

    def get_queryset(self):
        queryset = with_client_label(super().get_queryset())
        if getattr(self, "swagger_fake_view", False):
            return queryset
        return self.access.scope_visits(queryset, self.permission)

    def answer(self, obj, status_code=status.HTTP_200_OK):
        """Actions return the updated record, so the apps do not have to guess."""
        fresh = with_client_label(self.queryset.all()).get(pk=obj.pk)
        return Response(self.get_serializer(fresh).data, status=status_code)

    def body(self, serializer_class):
        return valid(serializer_class, self.request, context=self.get_serializer_context())

    def in_scope(self, staff, branch):
        """Refuse a staff member from another branch."""
        if staff and staff.branch_id != branch.pk:
            raise serializers.ValidationError({"staff": ["Not at this branch."]})


@extend_schema(responses=AppointmentSerializer)
class AppointmentViewSet(mixins.RetrieveModelMixin, mixins.ListModelMixin, VisitScopedViewSet):
    """The calendar. A status changes only through an action, never by writing it."""

    queryset = Appointment.objects.select_related("client", "staff", "service", "room", "ticket")
    serializer_class = AppointmentSerializer
    cursor_ordering = ("start_at", "pk")
    action_permissions = {
        "list": "visits.view",
        "retrieve": "visits.view",
        "create": "visits.book",
        "reschedule": "visits.book",
        "move_room": "visits.book",
        "check_in": "visits.run",
        "start": "visits.run",
        "complete": "visits.run",
        "no_show": "visits.run",
        "excuse": "attendance.correct",
        "reward": "visits.book",
        "cancel": "visits.book",
        "waitlist_matches": "visits.book",
        "payments": "payments.record",
        "reverse": "payments.refund",
    }
    action_features = {"payments": "payments"}
    # A billing problem must not become a front-desk problem.
    allowed_when_ended = frozenset({"check_in", "start", "complete", "no_show", "cancel"})

    @extend_schema(
        parameters=[
            OpenApiParameter("branch", str),
            OpenApiParameter("date", str, description="Local day of the branch. Needs `branch`."),
            OpenApiParameter("staff", str),
            OpenApiParameter("q", str, description="Client name or phone, to check in by hand."),
            OpenApiParameter("unpaid", bool, description="Finished visits still to be paid."),
        ],
        responses=AppointmentSerializer(many=True),
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def filter_queryset(self, queryset):
        if self.action != "list":
            return queryset
        query = AppointmentFilterSerializer(data=self.request.query_params)
        query.is_valid(raise_exception=True)
        filters = query.validated_data
        if "branch" in filters:
            branch = get_object_or_404(Branch, pk=filters["branch"], business=self.access.business)
            queryset = queryset.filter(branch=branch)
            if "date" in filters:
                start, end = day_bounds(branch, filters["date"])
                queryset = queryset.filter(start_at__gte=start, start_at__lt=end)
        if "staff" in filters:
            queryset = queryset.filter(staff=filters["staff"])
        if filters.get("unpaid"):
            queryset = queryset.filter(
                status=Appointment.Status.COMPLETED,
                payment_status__in=["unpaid", "partially_paid"],
            )
        if text := filters.get("q"):
            match = Q(client_label__icontains=text)
            if self.access.has("clients.phone"):
                match |= phone_match(text, "client__phone")
            queryset = queryset.filter(match)
        return queryset

    @extend_schema(
        request=NewAppointmentSerializer,
        responses={201: AppointmentSerializer},
        parameters=[IDEMPOTENCY_HEADER],
    )
    def create(self, request, *args, **kwargs):
        """Phone and walk-in bookings. They share one calendar with the app."""
        data = self.body(NewAppointmentSerializer)
        self.in_scope(data.get("staff"), data["branch"])
        key = idempotency_key(request, f"user:{request.user.pk}:{self.access.business.pk}")
        existing = key and Appointment.objects.filter(idempotency_key=key).first()
        if existing:
            return self.answer(existing, status.HTTP_201_CREATED)
        phone = data["client_phone"]
        if phone:
            client, _ = Client.objects.get_or_create(phone=phone)
        else:
            client = Client.objects.create()  # a walk-in who gave no number
        appointment = services.book(
            branch=data["branch"],
            service=data["service"],
            staff=data.get("staff"),
            client=client,
            client_name=data["client_name"],
            start_at=data["start_at"],
            source=Appointment.Source.RECEPTION,
            idempotency_key=key,
        )
        return self.answer(appointment, status.HTTP_201_CREATED)

    @extend_schema(request=CheckInSerializer)
    def check_in(self, request, *args, **kwargs):
        """A scan records arrival. It is not completion and not payment."""
        data = self.body(CheckInSerializer)
        manual = "appointment" in data
        if manual:
            appointment = get_object_or_404(self.get_queryset(), pk=data["appointment"])
        else:
            found = services.find_by_ticket(
                data["token"], business=self.access.business, branch=data["branch"]
            )
            appointment = self.get_queryset().filter(pk=found.pk).first()
            if appointment is None:
                raise exceptions.PermissionDenied("This visit is with someone else.")
        return self.answer(services.check_in(appointment, by=request.user, manual=manual))

    @extend_schema(request=None)
    @action(detail=True, methods=["post"])
    def start(self, request, *args, **kwargs):
        return self.answer(services.start(self.get_object()))

    @extend_schema(request=None)
    @action(detail=True, methods=["post"])
    def complete(self, request, *args, **kwargs):
        return self.answer(services.complete_visit(self.get_object(), by=request.user))

    @extend_schema(request=ReasonNeededSerializer)
    @action(detail=True, methods=["post"])
    def reverse(self, request, *args, **kwargs):
        """Completed by mistake: commission and products go back. Money needs a refund."""
        return self.answer(
            services.reverse_visit(
                self.get_object(), access=self.access, **self.body(ReasonNeededSerializer)
            )
        )

    def key(self):
        return idempotency_key(
            self.request, f"user:{self.request.user.pk}:{self.access.business.pk}:visit-payment"
        )

    @extend_schema(
        methods=["post"],
        request=NewPaymentSerializer,
        responses={201: PaymentSerializer},
        parameters=[IDEMPOTENCY_HEADER],
    )
    @extend_schema(methods=["get"], responses=PaymentSerializer(many=True))
    @action(detail=True, methods=["get", "post"], pagination_class=None)
    def payments(self, request, *args, **kwargs):
        """Money the shop took for this visit, or gave back. Never the same thing as the visit."""
        return record_payments(self, pay_visit)

    @extend_schema(request=None)
    @action(detail=True, methods=["post"], url_path="no-show")
    def no_show(self, request, *args, **kwargs):
        return self.answer(services.mark_no_show(self.get_object()))

    @extend_schema(request=ReasonNeededSerializer)
    @action(detail=True, methods=["post"])
    def excuse(self, request, *args, **kwargs):
        """This no-show should not count against the client."""
        return self.answer(
            services.excuse_no_show(
                self.get_object(), access=self.access, **self.body(ReasonNeededSerializer)
            )
        )

    @extend_schema(request=RewardChoiceSerializer)
    @action(detail=True, methods=["post"])
    def reward(self, request, *args, **kwargs):
        """Pay for this visit with stamps, or take that back."""
        return self.answer(
            services.set_reward(self.get_object(), **self.body(RewardChoiceSerializer))
        )

    @extend_schema(request=ReasonSerializer)
    @action(detail=True, methods=["post"])
    def cancel(self, request, *args, **kwargs):
        return self.answer(services.cancel(self.get_object(), **self.body(ReasonSerializer)))

    @extend_schema(request=SlotChoiceSerializer)
    @action(detail=True, methods=["post"])
    def reschedule(self, request, *args, **kwargs):
        appointment, data = self.get_object(), self.body(SlotChoiceSerializer)
        self.in_scope(data.get("staff"), appointment.branch)
        return self.answer(services.reschedule(appointment, **data))

    @extend_schema(request=RoomChoiceSerializer)
    @action(detail=True, methods=["post"], url_path="move-room")
    def move_room(self, request, *args, **kwargs):
        return self.answer(services.move_room(self.get_object(), **self.body(RoomChoiceSerializer)))

    @extend_schema(responses=WaitlistSerializer(many=True))
    @action(detail=True, methods=["get"], url_path="waitlist-matches", pagination_class=None)
    def waitlist_matches(self, request, *args, **kwargs):
        """Who could take this time now that it is free, longest wait first."""
        found = services.waitlist_matches(self.get_object())
        entries = with_client_label(found.select_related("client", "service", "staff"))
        return Response(
            WaitlistSerializer(entries, many=True, context=self.get_serializer_context()).data
        )


class AppointmentFilterSerializer(serializers.Serializer):
    branch = serializers.UUIDField(required=False)
    date = serializers.DateField(required=False)
    staff = serializers.UUIDField(required=False)
    q = serializers.CharField(max_length=80, required=False)
    unpaid = serializers.BooleanField(required=False)

    def validate(self, attrs):
        if "date" in attrs and "branch" not in attrs:
            raise serializers.ValidationError({"branch": ["A day needs a branch."]})
        return attrs


def phone_match(text, field):
    try:
        return Q(**{field: normalize_phone(text)})
    except ValueError:
        digits = "".join(character for character in text if character.isdigit())
        # Short fragments would let someone list everybody's number.
        return Q(**{f"{field}__endswith": digits}) if len(digits) >= 4 else Q(pk__in=[])


class RequestViewSet(mixins.ListModelMixin, VisitScopedViewSet):
    """Questions that need a person (DESK-6), oldest first."""

    queryset = BookingRequest.objects.select_related("client", "service", "staff", "appointment")
    serializer_class = BookingRequestSerializer
    cursor_ordering = ("created_at", "pk")
    action_permissions = dict.fromkeys(["list", "accept", "offer", "decline"], "queue.answer")

    @extend_schema(parameters=[OpenApiParameter("status", str, enum=BookingRequest.Status.values)])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def filter_queryset(self, queryset):
        if self.action == "list":
            wanted = self.request.query_params.get("status", BookingRequest.Status.OPEN)
            queryset = queryset.filter(status=wanted)
        return queryset

    def _check_people(self, booking_request, choices):
        """Staff may only give a visit to themselves."""
        everyone = self.access.can("visits.book", booking_request.branch_id)
        for choice in choices:
            staff = choice.get("staff")
            self.in_scope(staff, booking_request.branch)
            if not everyone and staff and staff.user_id != self.request.user.pk:
                raise exceptions.PermissionDenied()

    @extend_schema(request=AcceptRequestSerializer, responses=BookingRequestSerializer)
    @action(detail=True, methods=["post"])
    def accept(self, request, *args, **kwargs):
        found, data = self.get_object(), self.body(AcceptRequestSerializer)
        self._check_people(found, data["visits"])
        return self.answer(services.accept_request(found, by=request.user, **data))

    @extend_schema(request=SlotChoiceSerializer, responses=BookingRequestSerializer)
    @action(detail=True, methods=["post"])
    def offer(self, request, *args, **kwargs):
        found, data = self.get_object(), self.body(SlotChoiceSerializer)
        data["staff"] = data.get("staff") or found.staff
        self._check_people(found, [data])
        return self.answer(services.offer_for_request(found, by=request.user, **data))

    @extend_schema(request=ReasonSerializer, responses=BookingRequestSerializer)
    @action(detail=True, methods=["post"])
    def decline(self, request, *args, **kwargs):
        reason = self.body(ReasonSerializer)["reason"]
        return self.answer(
            services.decline_request(self.get_object(), by=request.user, reason=reason)
        )


class WaitlistViewSet(mixins.ListModelMixin, mixins.DestroyModelMixin, VisitScopedViewSet):
    """People waiting for a time (DESK-7), longest wait first."""

    queryset = WaitlistEntry.objects.select_related("client", "service", "staff")
    serializer_class = WaitlistSerializer
    cursor_ordering = ("created_at", "pk")
    action_permissions = dict.fromkeys(["list", "offer", "destroy"], "queue.answer")

    def filter_queryset(self, queryset):
        if self.action == "list":
            queryset = queryset.filter(
                status__in=[WaitlistEntry.Status.WAITING, WaitlistEntry.Status.OFFERED]
            )
        return queryset

    @extend_schema(request=SlotChoiceSerializer, responses=WaitlistSerializer)
    @action(detail=True, methods=["post"])
    def offer(self, request, *args, **kwargs):
        """Hold this time for 10 minutes and tell the client."""
        entry, data = self.get_object(), self.body(SlotChoiceSerializer)
        self.in_scope(data.get("staff"), entry.branch)
        staff = data.get("staff") or entry.staff
        if not self.access.can("visits.book", entry.branch_id) and (
            staff is None or staff.user_id != request.user.pk
        ):
            raise exceptions.PermissionDenied()
        return self.answer(services.offer_waitlist(entry, start_at=data["start_at"], staff=staff))

    def perform_destroy(self, instance):
        services.leave_waitlist(instance)


# --- Client app: public -----------------------------------------------------------------


class PublicServicesView(PublicView):
    @extend_schema(responses=PublicServiceSerializer(many=True))
    def get(self, request, slug):
        business = get_object_or_404(Business, slug=slug)
        found = Service.objects.filter(business=business, is_active=True).order_by("created_at")
        return Response(
            PublicServiceSerializer(found, many=True, context={"request": request}).data
        )


class AvailabilityView(PublicView):
    @extend_schema(parameters=[AvailabilityQuerySerializer], responses=SlotSerializer(many=True))
    def get(self, request, branch_id):
        """Free times on one local day of the branch, with who is free at each."""
        query = AvailabilityQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        data = query.validated_data
        branch = get_object_or_404(
            Branch.objects.select_related("business__subscription"), pk=branch_id
        )
        if not takes_bookings(branch):
            raise DomainError(
                "not_taking_bookings", "Not taking bookings here right now.", status=403
            )
        service = get_object_or_404(
            Service, pk=data["service"], business=branch.business_id, is_active=True
        )
        staff = None
        if "staff" in data:
            staff = get_object_or_404(Staff.objects.bookable(), pk=data["staff"], branch=branch)
        slots = Calendar(branch, service, data["date"], staff=staff).slots()
        running = offers.live(branch.business)
        return Response(
            SlotSerializer(
                [
                    {
                        "start_at": start,
                        "staff": people,
                        "price": offers.best(running, service, branch, start)[0],
                        "full_price": service.price,
                    }
                    for start, people in slots.items()
                ],
                many=True,
            ).data
        )


class SearchView(PublicView):
    @extend_schema(parameters=[SearchQuerySerializer], responses=SearchResultSerializer(many=True))
    def get(self, request):
        """Up to 50 branches. Sorted by free time, distance or rating, and never by payment."""
        query = SearchQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response(
            SearchResultSerializer(
                search(query.validated_data), many=True, context={"request": request}
            ).data
        )


# --- Client app: signed in --------------------------------------------------------------


MINE = Appointment.objects.select_related("business", "branch", "staff", "service", "review")


class ClientAppointmentListView(ClientView, generics.ListAPIView):
    queryset = MINE
    serializer_class = ClientAppointmentSerializer
    cursor_ordering = ("-start_at", "pk")

    def get_permissions(self):
        # A first booking comes from someone who has not signed in yet.
        return [AllowAny()] if self.request.method == "POST" else super().get_permissions()

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return MINE.none()
        return MINE.filter(client=self.request.user).exclude(
            status=Appointment.Status.CANCELLED,
            cancel_reason__in=[services.HOLD_EXPIRED, "replaced"],
        )

    @extend_schema(
        request=ClientBookingSerializer,
        responses={201: ClientAppointmentSerializer, 202: HeldAppointmentSerializer},
        parameters=[IDEMPOTENCY_HEADER],
    )
    def post(self, request):
        """Book. Signed in: confirmed at once (201).

        First booking: send `phone` and `name`. The time is held for 5 minutes and a code is sent
        (202). `/auth/otp/verify` then confirms the visit and signs the client in.
        """
        data = valid(ClientBookingSerializer, request)
        names = ("branch", "service", "staff", "start_at", "referral", "expected_price")
        choice = {name: data.get(name) for name in names}
        if isinstance(request.user, Client):
            appointment = services.book(
                client=request.user,
                client_name=data.get("name", ""),
                source=Appointment.Source.APP,
                use_reward=data["use_reward"],
                idempotency_key=idempotency_key(request, f"client:{request.user.pk}"),
                **choice,
            )
            found = MINE.get(pk=appointment.pk)
            return Response(ClientAppointmentSerializer(found).data, status=status.HTTP_201_CREATED)
        missing = {
            name: ["This field is required."] for name in ("phone", "name") if not data.get(name)
        }
        if missing:
            raise serializers.ValidationError(missing)
        appointment = services.hold_first_booking(
            phone=data["phone"],
            name=data["name"],
            idempotency_key=idempotency_key(request, f"phone:{data['phone']}"),
            **choice,
        )
        try:
            request_phone_code(
                data["phone"],
                ip=BaseThrottle().get_ident(request) or "",
                device=data["device"],
                language=data["language"],
            )
        except DomainError as error:
            if error.code != "code_just_sent":  # the code they already have still works
                services.release_hold(appointment)
                raise
        return Response(
            HeldAppointmentSerializer(appointment).data, status=status.HTTP_202_ACCEPTED
        )


class ClientAppointmentBase(ClientView):
    def mine(self, appointment_id):
        return get_object_or_404(MINE, pk=appointment_id, client=self.request.user)

    def answer(self, appointment):
        return Response(ClientAppointmentSerializer(MINE.get(pk=appointment.pk)).data)


class ClientAppointmentView(ClientAppointmentBase):
    @extend_schema(responses=ClientAppointmentSerializer)
    def get(self, request, appointment_id):
        return Response(ClientAppointmentSerializer(self.mine(appointment_id)).data)


class ClientConfirmView(ClientAppointmentBase):
    @extend_schema(request=None, responses=ClientAppointmentSerializer)
    def post(self, request, appointment_id):
        """Answer a reminder, or accept a time the shop offered."""
        return self.answer(services.client_confirm(self.mine(appointment_id)))


class ClientRescheduleView(ClientAppointmentBase):
    @extend_schema(request=ClientRescheduleSerializer, responses=ClientAppointmentSerializer)
    def post(self, request, appointment_id):
        appointment = self.mine(appointment_id)
        data = valid(ClientRescheduleSerializer, request)
        staff = data.get("staff")
        if staff and staff.branch_id != appointment.branch_id:
            raise serializers.ValidationError({"staff": ["Not at this branch."]})
        return self.answer(services.client_reschedule(appointment, **data))


class ClientCancelView(ClientAppointmentBase):
    @extend_schema(request=ReasonSerializer, responses=ClientAppointmentSerializer)
    def post(self, request, appointment_id):
        data = valid(ReasonSerializer, request)
        return self.answer(services.client_cancel(self.mine(appointment_id), **data))


class ClientRequestsView(ClientView):
    @extend_schema(responses=ClientRequestDetailSerializer(many=True))
    def get(self, request):
        mine = request.user.requests.select_related("business").order_by("-created_at")[:50]
        return Response(ClientRequestDetailSerializer(mine, many=True).data)

    @extend_schema(request=ClientRequestSerializer, responses={201: ClientRequestDetailSerializer})
    def post(self, request):
        data = valid(ClientRequestSerializer, request)
        if "appointment" in data:
            data["appointment"] = get_object_or_404(
                MINE, pk=data["appointment"], client=request.user
            )
            staff = data.get("staff")
            if staff and staff.branch_id != data["appointment"].branch_id:
                raise serializers.ValidationError({"staff": ["Not at this branch."]})
        sent = services.send_request(client=request.user, **data)
        return Response(ClientRequestDetailSerializer(sent).data, status=status.HTTP_201_CREATED)


class ClientWaitlistListView(ClientView):
    @extend_schema(responses=ClientWaitlistDetailSerializer(many=True))
    def get(self, request):
        mine = request.user.waitlist.select_related("business").exclude(
            status=WaitlistEntry.Status.REMOVED
        )
        return Response(
            ClientWaitlistDetailSerializer(mine.order_by("-created_at")[:50], many=True).data
        )

    @extend_schema(
        request=ClientWaitlistSerializer, responses={201: ClientWaitlistDetailSerializer}
    )
    def post(self, request):
        entry = services.join_waitlist(
            client=request.user, **valid(ClientWaitlistSerializer, request)
        )
        return Response(ClientWaitlistDetailSerializer(entry).data, status=status.HTTP_201_CREATED)


class ClientWaitlistView(ClientView):
    @extend_schema(responses={204: None})
    def delete(self, request, entry_id):
        services.leave_waitlist(get_object_or_404(request.user.waitlist, pk=entry_id))
        return Response(status=status.HTTP_204_NO_CONTENT)
