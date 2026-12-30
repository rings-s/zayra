from billing.access import has_access
from bookings.models import RoomService, Service
from common.fields import BusinessRelatedField
from django.db import transaction
from rest_framework import serializers

from .models import Branch, Business, Room, SocialLink


class BranchSerializer(serializers.ModelSerializer):
    class Meta:
        model = Branch
        fields = [
            *("id", "name", "address", "district", "city", "latitude", "longitude", "timezone"),
            "is_paused",
        ]
        read_only_fields = ["is_paused"]

    def validate(self, attrs):
        both = [
            attrs.get(name, getattr(self.instance, name, None))
            for name in ("latitude", "longitude")
        ]
        if both.count(None) == 1:
            raise serializers.ValidationError(
                {"latitude": ["Send latitude and longitude together."]}
            )
        return attrs


class BusinessSerializer(serializers.ModelSerializer):
    """The page clients see, edited by the owner."""

    class Meta:
        model = Business
        fields = [
            *("id", "name", "slug", "code", "category", "serves", "logo", "description", "phone"),
            *("currency", "charges_vat", "vat_number", "is_listed", "change_limit_hours"),
            *("avg_rating", "total_reviews"),
        ]
        # The slug is printed on QR stands, so it does not change after setup.
        read_only_fields = ["slug", "code", "currency", "avg_rating", "total_reviews"]


class NewBusinessSerializer(serializers.ModelSerializer):
    branch = BranchSerializer()

    class Meta:
        model = Business
        fields = ["name", "slug", "category", "serves", "phone", "branch"]
        extra_kwargs = {"slug": {"required": False}}


class SocialLinkSerializer(serializers.ModelSerializer):
    class Meta:
        model = SocialLink
        fields = ["id", "platform", "url"]

    def validate_platform(self, value):
        links = SocialLink.objects.filter(
            business=self.context["view"].access.business, platform=value
        )
        if self.instance:
            links = links.exclude(pk=self.instance.pk)
        if links.exists():
            raise serializers.ValidationError("This platform already has a link.")
        return value


class RoomSerializer(serializers.ModelSerializer):
    branch = BusinessRelatedField(queryset=Branch.objects.all(), branch_lookup="pk")
    services = BusinessRelatedField(queryset=Service.objects.all(), many=True, required=False)

    class Meta:
        model = Room
        fields = ["id", "branch", "name", "is_active", "services"]

    def validate_branch(self, value):
        if self.instance and value != self.instance.branch:
            raise serializers.ValidationError("A room stays in its branch.")
        return value

    @transaction.atomic
    def create(self, validated_data):
        services = validated_data.pop("services", [])
        room = Room.objects.create(**validated_data)
        self._set_services(room, services)
        return room

    @transaction.atomic
    def update(self, instance, validated_data):
        services = validated_data.pop("services", None)
        room = super().update(instance, validated_data)
        if services is not None:
            RoomService.objects.filter(room=room).delete()
            self._set_services(room, services)
        return room

    def _set_services(self, room, services):
        RoomService.objects.bulk_create(
            RoomService(business=room.business, room=room, service=service)
            for service in set(services)
        )


# --- Public: never add stock, cost, commission, attendance or client details here ---


class PublicBranchSerializer(BranchSerializer):
    class Meta(BranchSerializer.Meta):
        fields = [name for name in BranchSerializer.Meta.fields if name != "is_paused"]


class PublicSocialLinkSerializer(serializers.ModelSerializer):
    class Meta:
        model = SocialLink
        fields = ["platform", "url"]


class PublicBusinessSerializer(serializers.ModelSerializer):
    branches = PublicBranchSerializer(many=True)
    social_links = PublicSocialLinkSerializer(many=True)
    takes_bookings = serializers.SerializerMethodField()

    class Meta:
        model = Business
        fields = [
            *("id", "name", "slug", "category", "serves", "logo", "description", "phone"),
            *("currency", "change_limit_hours", "avg_rating", "total_reviews"),
            *("branches", "social_links", "takes_bookings"),
        ]

    def get_takes_bookings(self, business) -> bool:
        return has_access(business)
