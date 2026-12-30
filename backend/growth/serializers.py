from bookings.models import Appointment, Service
from businesses.models import Branch, BusinessClient
from common.fields import BusinessRelatedField
from django.utils import timezone
from rest_framework import serializers

from . import retention
from .models import Campaign, LoyaltyProgram, Offer, WinBackSettings


def money(**kwargs):
    return serializers.DecimalField(max_digits=12, decimal_places=2, **kwargs)


# --- Clients ----------------------------------------------------------------------------


class ClientListSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="client_id")
    phone = serializers.CharField(source="client.phone")
    segment = serializers.SerializerMethodField()
    attendance_percent = serializers.SerializerMethodField()
    is_here = serializers.BooleanField()
    next_visit_at = serializers.DateTimeField(allow_null=True)
    usual_staff = serializers.UUIDField(allow_null=True)
    usual_staff_name = serializers.CharField(allow_null=True)
    agreed_to_messages = serializers.BooleanField(source="agreed")

    class Meta:
        model = BusinessClient
        fields = [
            *("id", "name", "phone", "visits", "no_shows", "last_visit_at", "segment", "is_here"),
            *("next_visit_at", "usual_staff", "usual_staff_name", "attendance_percent"),
            "agreed_to_messages",
        ]

    def get_segment(self, known) -> str:
        """`new`, `quiet`, `regular` or empty. The app names each one in words."""
        now = timezone.now()
        days = self.context.get("inactive_days", retention.QUIET_DAYS)
        coming = known.is_here or known.next_visit_at
        if known.visits and not coming and (now - known.last_visit_at).days >= days:
            return "quiet"
        if known.created_at > now - retention.NEW:
            return "new"
        return "regular" if known.visits >= retention.REGULAR_VISITS else ""

    def get_attendance_percent(self, known) -> int | None:
        return retention.attendance(known)


class CardSerializer(serializers.Serializer):
    stamps = serializers.IntegerField()
    visits_needed = serializers.IntegerField()
    rewards_ready = serializers.IntegerField()
    reward_service = serializers.UUIDField()
    reward_name = serializers.CharField()
    ends_at = serializers.DateTimeField(allow_null=True)


class PastVisitSerializer(serializers.ModelSerializer):
    service_name = serializers.CharField(source="service.name")
    staff_name = serializers.CharField(source="staff.name")

    class Meta:
        model = Appointment
        fields = ["id", "start_at", "status", "service_name", "staff_name", "price", "currency"]


class ClientDetailSerializer(ClientListSerializer):
    noted_by = serializers.CharField(source="noted_by.name", default=None)
    weeks_apart = serializers.FloatField(allow_null=True)
    card = CardSerializer(allow_null=True)
    last_visits = PastVisitSerializer(many=True)
    friends_sent = serializers.IntegerField()

    class Meta(ClientListSerializer.Meta):
        fields = [
            *ClientListSerializer.Meta.fields,
            *("notes", "noted_by", "noted_at", "weeks_apart", "card", "last_visits"),
            "friends_sent",
        ]


class ClientEditSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=120, required=False)
    notes = serializers.CharField(max_length=1000, required=False, allow_blank=True)
    stop_messages = serializers.BooleanField(
        required=False, help_text="The client asked at the desk. Only the client can say yes again."
    )


class ClientQuerySerializer(serializers.Serializer):
    q = serializers.CharField(max_length=80, required=False, help_text="Name or phone.")
    inactive_days = serializers.IntegerField(
        min_value=1, max_value=730, required=False, help_text="Not seen for this long."
    )
    segment = serializers.ChoiceField(choices=["new"], required=False)
    staff = serializers.UUIDField(required=False, help_text="The person they usually choose.")


class ClientSummarySerializer(serializers.Serializer):
    clients = serializers.IntegerField()
    new = serializers.IntegerField(help_text="First booked in the last 30 days.")
    quiet = serializers.IntegerField()
    agreed_to_messages = serializers.IntegerField()
    come_back_percent = serializers.IntegerField(allow_null=True)
    come_back_percent_before = serializers.IntegerField(allow_null=True)
    write_first_to = serializers.IntegerField(
        help_text="Quiet clients with 5 visits or more who may get a message now."
    )


# --- Stamp card -------------------------------------------------------------------------


class LoyaltyProgramSerializer(serializers.ModelSerializer):
    reward_service = BusinessRelatedField(queryset=Service.objects.filter(is_active=True))
    reward_name = serializers.CharField(source="reward_service.name", read_only=True)

    class Meta:
        model = LoyaltyProgram
        fields = [
            *("is_active", "visits_needed", "reward_service", "reward_name", "ends_after_months"),
            "friend_stamp",
        ]


class NearRewardSerializer(serializers.Serializer):
    client = serializers.UUIDField()
    name = serializers.CharField()
    stamps = serializers.IntegerField()
    last_visit_at = serializers.DateTimeField(allow_null=True)
    next_visit_at = serializers.DateTimeField(allow_null=True)


class LoyaltySummarySerializer(serializers.Serializer):
    collecting = serializers.IntegerField()
    one_visit_away = serializers.IntegerField()
    rewards_ready = serializers.IntegerField(help_text="Clients who can use a reward now.")
    nearest = NearRewardSerializer(many=True)
    rewards_used = serializers.IntegerField(help_text="This month.")
    worth = money(help_text="What those visits normally cost the client.")
    cost = money(allow_null=True, help_text="Products and commission. Empty without money access.")
    friends_came = serializers.IntegerField(help_text="New clients through a friend, this month.")
    come_back_percent_with_card = serializers.IntegerField(allow_null=True)
    come_back_percent_without = serializers.IntegerField(allow_null=True)


# --- Offers -----------------------------------------------------------------------------


class ResultSerializer(serializers.Serializer):
    booked = serializers.IntegerField()
    came = serializers.IntegerField()
    sales = money(allow_null=True)
    kept = money(allow_null=True, help_text="After VAT, products and commission.")


class OfferSerializer(serializers.ModelSerializer):
    services = BusinessRelatedField(queryset=Service.objects.filter(is_active=True), many=True)
    branch = BusinessRelatedField(queryset=Branch.objects.all(), required=False, allow_null=True)
    days = serializers.ListField(
        child=serializers.IntegerField(min_value=0, max_value=6), min_length=1, max_length=7
    )
    status = serializers.SerializerMethodField()
    results = serializers.SerializerMethodField()

    class Meta:
        model = Offer
        fields = [
            *("id", "name", "percent", "services", "branch", "days", "from_time", "to_time"),
            *("start_on", "end_on", "status", "stopped_at", "results", "created_at"),
        ]
        read_only_fields = ["stopped_at"]

    def validate(self, attrs):
        start, end = attrs.get("from_time"), attrs.get("to_time")
        if (start is None) != (end is None) or (start and end <= start):
            raise serializers.ValidationError({"to_time": ["Send a start and a later end."]})
        if not attrs["services"]:
            raise serializers.ValidationError({"services": ["Choose at least one."]})
        first, last = attrs["start_on"], attrs["end_on"]
        today = timezone.now().astimezone(self.context["view"].access.business.zone).date()
        if last < max(first, today):
            raise serializers.ValidationError({"end_on": ["Choose a later day."]})
        if (last - first).days > 90:
            raise serializers.ValidationError({"end_on": ["An offer lasts up to 90 days."]})
        attrs["days"] = sorted(set(attrs["days"]))
        return attrs

    def get_status(self, offer) -> str:
        today = timezone.now().astimezone(self.context["view"].access.business.zone).date()
        if offer.stopped_at or offer.end_on < today:
            return "ended"
        return "planned" if offer.start_on > today else "running"

    def get_results(self, offer) -> ResultSerializer:
        from .campaigns import offer_results

        return ResultSerializer(
            offer_results(offer, with_money=self.context["view"].access.has("money.view"))
        ).data


class OfferCheckSerializer(serializers.Serializer):
    services = BusinessRelatedField(queryset=Service.objects.filter(is_active=True), many=True)
    percent = serializers.IntegerField(min_value=1, max_value=90)


class OfferMarginSerializer(serializers.Serializer):
    service = serializers.UUIDField()
    name = serializers.CharField()
    price = money()
    offer_price = money()
    kept = money(help_text="What one visit leaves today, before rent and salaries.")
    kept_with_offer = money()
    loses_money = serializers.BooleanField()


class QuietHourSerializer(serializers.Serializer):
    branch = serializers.UUIDField()
    branch_name = serializers.CharField()
    day = serializers.IntegerField(help_text="0 is Monday, 6 is Sunday.")
    part = serializers.ChoiceField(choices=["morning", "afternoon", "evening"])
    booked_percent = serializers.IntegerField()


class PublicOfferSerializer(serializers.ModelSerializer):
    class Meta:
        model = Offer
        fields = [
            *("id", "percent", "services", "branch", "days", "from_time", "to_time"),
            *("start_on", "end_on"),
        ]


# --- Messages to many clients -----------------------------------------------------------


class AudienceSerializer(serializers.Serializer):
    inactive_days = serializers.IntegerField(min_value=30, max_value=365, required=False)
    clients = serializers.ListField(
        child=serializers.UUIDField(), required=False, max_length=500, default=list
    )


class NewCampaignSerializer(AudienceSerializer):
    kind = serializers.ChoiceField(choices=Campaign.Kind)
    offer = BusinessRelatedField(queryset=Offer.objects.all(), required=False)

    def validate(self, attrs):
        if (attrs["kind"] == Campaign.Kind.OFFER) != ("offer" in attrs):
            raise serializers.ValidationError({"offer": ["Only an offer message has an offer."]})
        if attrs["kind"] == Campaign.Kind.WIN_BACK and not (
            attrs.get("inactive_days") or attrs["clients"]
        ):
            raise serializers.ValidationError({"inactive_days": ["Say who to write to."]})
        return attrs


class AudiencePreviewSerializer(serializers.Serializer):
    clients = serializers.IntegerField()
    agreed = serializers.IntegerField()
    ready = serializers.IntegerField(help_text="Agreed, and got nothing from you for 30 days.")
    messages_at_most = serializers.IntegerField(help_text="If none of them allow notifications.")
    messages_left = serializers.IntegerField()


class CampaignResultSerializer(ResultSerializer):
    chosen = serializers.IntegerField()
    sent = serializers.IntegerField()


class CampaignSerializer(serializers.ModelSerializer):
    offer_name = serializers.CharField(source="offer.name", default=None)
    is_automatic = serializers.SerializerMethodField()
    results = serializers.SerializerMethodField()

    class Meta:
        model = Campaign
        fields = [
            *("id", "kind", "offer", "offer_name", "inactive_days", "is_automatic", "results"),
            "created_at",
        ]

    def get_is_automatic(self, campaign) -> bool:
        return campaign.automatic_month is not None

    def get_results(self, campaign) -> CampaignResultSerializer:
        from .campaigns import campaign_results

        return CampaignResultSerializer(
            campaign_results(campaign, with_money=self.context["view"].access.has("money.view"))
        ).data


class WinBackSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = WinBackSettings
        fields = ["is_on", "inactive_days"]


# --- Performance ------------------------------------------------------------------------


class PerformanceQuerySerializer(serializers.Serializer):
    start = serializers.DateField(required=False, help_text="Default: the first of this month.")
    end = serializers.DateField(required=False, help_text="Included. Default: end of that month.")
    branch = serializers.UUIDField(required=False)


class PersonSerializer(serializers.Serializer):
    staff = serializers.UUIDField()
    name = serializers.CharField()
    visits = serializers.IntegerField()
    sales = money(allow_null=True)
    commission = money()
    product_sales = money(help_text="Products sold with their visits.")
    rating = serializers.FloatField(allow_null=True)
    reviews = serializers.IntegerField()
    come_back_percent = serializers.IntegerField(allow_null=True)
    timed_visits = serializers.IntegerField(help_text="Visits where Start was pressed.")
    late_starts = serializers.IntegerField(help_text="Over 10 minutes late with the client there.")
    no_shows = serializers.IntegerField()
    working_minutes = serializers.IntegerField()
    booked_minutes = serializers.IntegerField()
    booked_percent = serializers.IntegerField(allow_null=True)


class TeamSerializer(serializers.Serializer):
    visits = serializers.IntegerField()
    timed_visits = serializers.IntegerField()
    late_starts = serializers.IntegerField()
    no_shows = serializers.IntegerField()
    reviews = serializers.IntegerField()
    rating = serializers.FloatField(allow_null=True)
    come_back_percent = serializers.IntegerField(allow_null=True)
    booked_percent = serializers.IntegerField(allow_null=True)
    workload_gap = serializers.IntegerField(
        allow_null=True, help_text="Busiest minus quietest, in percent points."
    )


class PerformanceSerializer(serializers.Serializer):
    start = serializers.DateField()
    end = serializers.DateField()
    team = TeamSerializer(allow_null=True, help_text="Empty for someone who sees only themselves.")
    before = TeamSerializer(allow_null=True)
    people = PersonSerializer(many=True)


# --- Client app -------------------------------------------------------------------------


class MyCardSerializer(CardSerializer):
    business = serializers.UUIDField()
    business_name = serializers.CharField()
    business_slug = serializers.CharField()
    friend_stamp = serializers.BooleanField()


class ShareLinkRequestSerializer(serializers.Serializer):
    business = serializers.UUIDField()


class ShareLinkSerializer(serializers.Serializer):
    code = serializers.CharField()
    link = serializers.CharField()
