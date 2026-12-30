from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from .keep import needs_choice, team_and_branches
from .models import PAST_DUE_GRACE, Subscription
from .notices import messages_used
from .plans import PLANS


class PlanLimitsSerializer(serializers.Serializer):
    branches = serializers.IntegerField()
    staff = serializers.IntegerField()
    messages = serializers.IntegerField()
    features = serializers.ListField(child=serializers.CharField())


class SubscriptionSerializer(serializers.ModelSerializer):
    has_access = serializers.BooleanField(read_only=True)
    update_card_by = serializers.SerializerMethodField()
    includes = serializers.SerializerMethodField()
    messages_used = serializers.SerializerMethodField()
    needs_choice = serializers.SerializerMethodField()

    class Meta:
        model = Subscription
        fields = [
            *("plan", "interval", "status", "has_access", "trial_ends_at", "current_period_end"),
            *("cancel_at_period_end", "update_card_by", "includes", "messages_used"),
            "needs_choice",
        ]

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_update_card_by(self, subscription):
        since = subscription.past_due_since
        return since + PAST_DUE_GRACE if since else None

    @extend_schema_field(PlanLimitsSerializer)
    def get_includes(self, subscription):
        plan = PLANS[subscription.plan]
        return {**plan, "features": sorted(plan["features"])}

    def get_needs_choice(self, subscription) -> bool:
        """A smaller plan paused someone, and the owner has not chosen yet (`/billing/keep`)."""
        return needs_choice(subscription)

    def get_messages_used(self, subscription) -> int:
        """WhatsApp messages this calendar month. A win-back or an offer counts as four."""
        return messages_used(subscription.business_id)


class KeepLimitsSerializer(serializers.Serializer):
    branches = serializers.IntegerField()
    staff = serializers.IntegerField()


class KeepBranchSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    is_paused = serializers.BooleanField()
    upcoming_visits = serializers.IntegerField()


class KeepStaffSerializer(KeepBranchSerializer):
    branch = serializers.UUIDField(source="branch_id")


class KeepSerializer(serializers.Serializer):
    limits = KeepLimitsSerializer()
    needs_choice = serializers.BooleanField()
    branches = KeepBranchSerializer(many=True)
    staff = KeepStaffSerializer(many=True)

    @classmethod
    def of(cls, subscription):
        branches, staff = team_and_branches(subscription.business)
        plan = PLANS[subscription.plan]
        return cls(
            {
                "limits": {"branches": plan["branches"], "staff": plan["staff"]},
                "needs_choice": needs_choice(subscription),
                "branches": branches,
                "staff": staff,
            }
        )


class ChooseSerializer(serializers.Serializer):
    branches = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)
    staff = serializers.ListField(child=serializers.UUIDField())


class CheckoutSerializer(serializers.Serializer):
    plan = serializers.ChoiceField(choices=Subscription.Plan)
    interval = serializers.ChoiceField(choices=["month", "year"], default="month")


class LinkSerializer(serializers.Serializer):
    url = serializers.URLField()
