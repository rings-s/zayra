from bookings.models import Service
from businesses.models import Branch
from common.fields import BusinessRelatedField
from common.phone import PhoneField
from rest_framework import serializers

from .models import Staff, StaffSchedule, TimeOff


class ShiftSerializer(serializers.ModelSerializer):
    class Meta:
        model = StaffSchedule
        fields = ["day_of_week", "start_time", "end_time", "buffer_minutes"]

    def validate_day_of_week(self, value):
        if value > 6:
            raise serializers.ValidationError("Use 0 for Monday to 6 for Sunday.")
        return value

    def validate(self, attrs):
        if attrs["start_time"] == attrs["end_time"]:
            raise serializers.ValidationError({"end_time": ["A shift needs a length."]})
        return attrs


class TimeOffSerializer(serializers.ModelSerializer):
    class Meta:
        model = TimeOff
        fields = ["id", "start_at", "end_at", "reason"]

    def validate(self, attrs):
        if attrs["end_at"] <= attrs["start_at"]:
            raise serializers.ValidationError({"end_at": ["This ends before it starts."]})
        return attrs


class StaffSerializer(serializers.ModelSerializer):
    branch = BusinessRelatedField(queryset=Branch.objects.all(), branch_lookup="pk")
    services = BusinessRelatedField(queryset=Service.objects.all(), many=True, required=False)
    phone = PhoneField(required=False, allow_blank=True)
    schedule = ShiftSerializer(many=True, read_only=True)

    class Meta:
        model = Staff
        fields = [
            *("id", "branch", "name", "phone", "photo", "bio", "commission_rate", "is_active"),
            "is_paused",
            *("avg_rating", "total_reviews", "services", "schedule"),
        ]
        read_only_fields = ["is_paused"]

    def to_representation(self, staff):
        data = super().to_representation(staff)
        if not self.context["view"].access.can("team.manage", staff.branch_id):
            # Everyone sees who is on the team, but not each other's pay or phone.
            del data["commission_rate"], data["phone"]
        return data


class PublicStaffSerializer(serializers.ModelSerializer):
    """What clients see. Never add phone or commission here."""

    services = serializers.PrimaryKeyRelatedField(many=True, read_only=True)

    class Meta:
        model = Staff
        fields = [
            *("id", "branch", "name", "photo", "bio", "avg_rating", "total_reviews", "services")
        ]
