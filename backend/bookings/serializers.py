from audit.services import record
from businesses.models import Branch, Business, Room
from common.fields import BusinessRelatedField
from common.phone import PhoneField
from django.conf import settings
from django.db import transaction
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from staff.models import Staff

from .models import Appointment, BookingRequest, Service, WaitlistEntry
from .services import change_deadline
from .tickets import make_ticket


class ServiceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Service
        fields = [
            *("id", "name", "description", "photo", "duration_minutes", "price", "needs_room"),
            "is_active",
        ]

    @transaction.atomic
    def update(self, instance, validated_data):
        old_price = instance.price
        service = super().update(instance, validated_data)
        if service.price != old_price:
            record(
                self.context["view"].access,
                "service.price_changed",
                service,
                before={"price": old_price},
                after={"price": service.price},
            )
        return service


class PublicServiceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Service
        fields = ["id", "name", "description", "photo", "duration_minutes", "price"]


# --- Owner dashboard --------------------------------------------------------------------


class VisitClientSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    note = serializers.CharField()
    phone = serializers.CharField(allow_null=True, required=False)


def client_for(view, obj):
    """The name this shop knows, and the phone only for people who may see it."""
    data = {"id": obj.client_id, "name": obj.client_label or "", "note": obj.client_note or ""}
    if view.access.can("clients.phone", obj.branch_id):
        data["phone"] = obj.client.phone
    return data


class AppointmentSerializer(serializers.ModelSerializer):
    client = serializers.SerializerMethodField()
    staff_name = serializers.CharField(source="staff.name")
    service_name = serializers.CharField(source="service.name")
    room_name = serializers.CharField(source="room.name", default=None)
    suggest_no_show = serializers.BooleanField()
    checked_in_manually = serializers.BooleanField(source="ticket.is_manual")

    class Meta:
        model = Appointment
        fields = [
            *("id", "branch", "client", "staff", "staff_name", "service", "service_name", "room"),
            *("room_name", "start_at", "end_at", "blocked_until", "status", "payment_status"),
            *("price", "full_price", "offer", "is_reward", "currency", "source"),
            *("hold_expires_at", "cancel_reason"),
            *("client_confirmed_at", "checked_in_at", "checked_in_manually", "started_at"),
            *("completed_at", "suggest_no_show", "created_at"),
        ]

    @extend_schema_field(VisitClientSerializer)
    def get_client(self, appointment):
        return client_for(self.context["view"], appointment)


class SlotChoiceSerializer(serializers.Serializer):
    """A time, and optionally who. Without a person, the least busy one gets the visit."""

    start_at = serializers.DateTimeField()
    staff = BusinessRelatedField(queryset=Staff.objects.bookable(), required=False, allow_null=True)


class NewAppointmentSerializer(SlotChoiceSerializer):
    branch = BusinessRelatedField(queryset=Branch.objects.all(), branch_lookup="pk")
    service = BusinessRelatedField(queryset=Service.objects.filter(is_active=True))
    client_name = serializers.CharField(max_length=120)
    client_phone = PhoneField(required=False, allow_blank=True, default="")


class CheckInSerializer(serializers.Serializer):
    """A scanned `token` with the `branch` it was scanned in, or an `appointment` found by hand."""

    token = serializers.CharField(max_length=200, required=False)
    branch = BusinessRelatedField(queryset=Branch.objects.all(), branch_lookup="pk", required=False)
    appointment = serializers.UUIDField(required=False)

    def validate(self, attrs):
        if ("token" in attrs) == ("appointment" in attrs):
            raise serializers.ValidationError("Send a scanned token or an appointment, not both.")
        if "token" in attrs and "branch" not in attrs:
            raise serializers.ValidationError({"branch": ["Say which branch is scanning."]})
        return attrs


class ReasonSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")


class RewardChoiceSerializer(serializers.Serializer):
    use = serializers.BooleanField()


class RoomChoiceSerializer(serializers.Serializer):
    room = BusinessRelatedField(queryset=Room.objects.filter(is_active=True))


class QueueSerializer(serializers.ModelSerializer):
    client = serializers.SerializerMethodField()
    service_name = serializers.CharField(source="service.name")
    staff_name = serializers.CharField(source="staff.name", default=None)

    @extend_schema_field(VisitClientSerializer)
    def get_client(self, obj):
        return client_for(self.context["view"], obj)


class BookingRequestSerializer(QueueSerializer):
    visit_start_at = serializers.DateTimeField(source="appointment.start_at", default=None)

    class Meta:
        model = BookingRequest
        fields = [
            *("id", "kind", "status", "branch", "client", "service", "service_name", "staff"),
            *("staff_name", "appointment", "visit_start_at", "people", "wanted_from", "wanted_to"),
            *("note", "offered_appointment", "answer", "answered_at", "created_at"),
        ]


class AcceptRequestSerializer(serializers.Serializer):
    visits = SlotChoiceSerializer(many=True, required=False, default=list, max_length=10)


class WaitlistSerializer(QueueSerializer):
    class Meta:
        model = WaitlistEntry
        fields = [
            *("id", "status", "branch", "client", "service", "service_name", "staff"),
            *("staff_name", "wanted_from", "wanted_to", "offered_appointment", "created_at"),
        ]


# --- Client app -------------------------------------------------------------------------


class AvailabilityQuerySerializer(serializers.Serializer):
    service = serializers.UUIDField()
    staff = serializers.UUIDField(required=False)
    date = serializers.DateField()


class SlotSerializer(serializers.Serializer):
    start_at = serializers.DateTimeField()
    staff = serializers.ListField(child=serializers.UUIDField())
    price = serializers.DecimalField(max_digits=10, decimal_places=2)
    full_price = serializers.DecimalField(max_digits=10, decimal_places=2)


class ClientAppointmentSerializer(serializers.ModelSerializer):
    business_name = serializers.CharField(source="business.name")
    business_slug = serializers.CharField(source="business.slug")
    business_phone = serializers.CharField(source="business.phone")
    branch_name = serializers.CharField(source="branch.name")
    branch_address = serializers.CharField(source="branch.address")
    timezone = serializers.CharField(source="branch.timezone")
    staff_name = serializers.CharField(source="staff.name")
    service_name = serializers.CharField(source="service.name")
    ticket = serializers.SerializerMethodField()
    change_until = serializers.SerializerMethodField()
    can_review = serializers.SerializerMethodField()

    class Meta:
        model = Appointment
        fields = [
            *("id", "status", "start_at", "end_at", "price", "full_price", "is_reward"),
            *("currency", "payment_status"),
            *("business_name", "business_slug", "business_phone", "branch", "branch_name"),
            *("branch_address", "timezone", "staff", "staff_name", "service", "service_name"),
            *("hold_expires_at", "client_confirmed_at", "ticket", "change_until", "can_review"),
        ]

    def get_ticket(self, appointment) -> str | None:
        """The QR value. The app saves it, so it opens without internet."""
        if appointment.status in ("confirmed", "checked_in", "in_progress"):
            return make_ticket(appointment)
        return None

    @extend_schema_field(serializers.DateTimeField())
    def get_change_until(self, appointment):
        return change_deadline(appointment)

    def get_can_review(self, appointment) -> bool:
        return appointment.status == "completed" and not hasattr(appointment, "review")


class HeldAppointmentSerializer(serializers.Serializer):
    """All a caller learns before proving the phone is theirs."""

    id = serializers.UUIDField()
    status = serializers.CharField()
    start_at = serializers.DateTimeField()
    hold_expires_at = serializers.DateTimeField()


class PublicChoiceSerializer(serializers.Serializer):
    """Branch, service and staff from the client app. They must belong to one business."""

    branch = serializers.PrimaryKeyRelatedField(queryset=Branch.objects.select_related("business"))
    service = serializers.PrimaryKeyRelatedField(queryset=Service.objects.filter(is_active=True))
    staff = serializers.PrimaryKeyRelatedField(
        queryset=Staff.objects.bookable(), required=False, allow_null=True
    )

    def validate(self, attrs):
        branch, staff = attrs.get("branch"), attrs.get("staff")
        if branch and attrs["service"].business_id != branch.business_id:
            raise serializers.ValidationError({"service": ["Not offered at this branch."]})
        if branch and staff and staff.branch_id != branch.pk:
            raise serializers.ValidationError({"staff": ["Not at this branch."]})
        return attrs


class ClientBookingSerializer(PublicChoiceSerializer):
    start_at = serializers.DateTimeField()
    name = serializers.CharField(max_length=120, required=False)
    phone = PhoneField(required=False, help_text="First booking only, when not signed in.")
    device = serializers.CharField(max_length=100, required=False, default="")
    language = serializers.ChoiceField(choices=settings.LANGUAGES, default="ar")
    referral = serializers.CharField(max_length=20, required=False, default="", allow_blank=True)
    use_reward = serializers.BooleanField(default=False, help_text="Only when signed in.")
    expected_price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        required=False,
        help_text="The price on the screen. If it changed, the answer is `price_changed`.",
    )


class ClientRescheduleSerializer(serializers.Serializer):
    start_at = serializers.DateTimeField()
    staff = serializers.PrimaryKeyRelatedField(
        queryset=Staff.objects.bookable(), required=False, allow_null=True
    )


def check_window(attrs):
    start, end = attrs.get("wanted_from"), attrs.get("wanted_to")
    if not start or not end or end <= start:
        raise serializers.ValidationError({"wanted_to": ["Send a start and a later end."]})


class ClientRequestSerializer(PublicChoiceSerializer):
    """`move` and `cancel` need an appointment. `group` and `outside_hours` need a branch,
    service and time window."""

    kind = serializers.ChoiceField(choices=BookingRequest.Kind)
    appointment = serializers.UUIDField(required=False)
    branch = serializers.PrimaryKeyRelatedField(
        queryset=Branch.objects.select_related("business"), required=False
    )
    service = serializers.PrimaryKeyRelatedField(
        queryset=Service.objects.filter(is_active=True), required=False
    )
    people = serializers.IntegerField(min_value=1, max_value=10, default=1)
    wanted_from = serializers.DateTimeField(required=False)
    wanted_to = serializers.DateTimeField(required=False)
    note = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")

    def validate(self, attrs):
        kinds = BookingRequest.Kind
        if attrs["kind"] in (kinds.MOVE, kinds.CANCEL):
            if "appointment" not in attrs:
                raise serializers.ValidationError({"appointment": ["Say which visit."]})
            attrs.pop("branch", None)
            attrs.pop("service", None)
            attrs["people"] = 1
            if attrs["kind"] == kinds.MOVE:
                check_window(attrs)
            return attrs
        missing = {
            name: ["This field is required."] for name in ("branch", "service") if name not in attrs
        }
        if missing:
            raise serializers.ValidationError(missing)
        attrs.pop("appointment", None)
        if attrs["kind"] == kinds.GROUP and attrs["people"] < 2:
            raise serializers.ValidationError({"people": ["A group has two or more people."]})
        if attrs["kind"] == kinds.OUTSIDE_HOURS:
            attrs["people"] = 1
        check_window(attrs)
        return super().validate(attrs)


class ClientRequestDetailSerializer(serializers.ModelSerializer):
    business_name = serializers.CharField(source="business.name")

    class Meta:
        model = BookingRequest
        fields = [
            *("id", "kind", "status", "business_name", "branch", "service", "staff", "people"),
            *("appointment", "wanted_from", "wanted_to", "note", "answer", "offered_appointment"),
            "created_at",
        ]


class ClientWaitlistSerializer(PublicChoiceSerializer):
    wanted_from = serializers.DateTimeField()
    wanted_to = serializers.DateTimeField()

    def validate(self, attrs):
        check_window(attrs)
        return super().validate(attrs)


class ClientWaitlistDetailSerializer(serializers.ModelSerializer):
    business_name = serializers.CharField(source="business.name")

    class Meta:
        model = WaitlistEntry
        fields = [
            *("id", "status", "business_name", "branch", "service", "staff", "wanted_from"),
            *("wanted_to", "offered_appointment", "created_at"),
        ]


# --- Find a salon -----------------------------------------------------------------------


class SearchQuerySerializer(serializers.Serializer):
    q = serializers.CharField(max_length=80, required=False)
    lat = serializers.FloatField(min_value=-90, max_value=90, required=False)
    lng = serializers.FloatField(min_value=-180, max_value=180, required=False)
    radius = serializers.FloatField(min_value=1, max_value=25, required=False, help_text="In km.")
    type = serializers.ChoiceField(choices=Business.Category, required=False)
    # `for` is a Python keyword, so this field is added below.
    date = serializers.DateField(required=False)
    part = serializers.ChoiceField(choices=["morning", "afternoon", "evening"], required=False)
    min_rating = serializers.DecimalField(max_digits=2, decimal_places=1, required=False)
    min_reviews = serializers.IntegerField(min_value=0, required=False)
    max_price = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)
    open_now = serializers.BooleanField(required=False, default=False)
    sort = serializers.ChoiceField(choices=["soonest", "nearest", "best_rated"], required=False)

    def get_fields(self):
        return {
            **super().get_fields(),
            "for": serializers.ChoiceField(choices=Business.Serves, required=False),
        }

    def validate(self, attrs):
        if ("lat" in attrs) != ("lng" in attrs):
            raise serializers.ValidationError({"lat": ["Send lat and lng together."]})
        if "lat" not in attrs and ("radius" in attrs or attrs.get("sort") == "nearest"):
            raise serializers.ValidationError({"lat": ["This needs a location."]})
        return attrs


class SearchResultSerializer(serializers.Serializer):
    branch = serializers.UUIDField(source="id")
    branch_name = serializers.CharField(source="name")
    district = serializers.CharField()
    city = serializers.CharField()
    latitude = serializers.FloatField(allow_null=True)
    longitude = serializers.FloatField(allow_null=True)
    business_name = serializers.CharField(source="business.name")
    slug = serializers.CharField(source="business.slug")
    logo = serializers.ImageField(source="business.logo")
    category = serializers.ListField(child=serializers.CharField(), source="business.category")
    avg_rating = serializers.DecimalField(
        max_digits=3, decimal_places=2, source="business.avg_rating"
    )
    total_reviews = serializers.IntegerField(source="business.total_reviews")
    price_from = serializers.DecimalField(max_digits=10, decimal_places=2, allow_null=True)
    distance_km = serializers.FloatField(allow_null=True)
    next_free_at = serializers.DateTimeField(allow_null=True)
