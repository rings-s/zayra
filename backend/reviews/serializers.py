from rest_framework import serializers

from .models import Review


class ReviewSerializer(serializers.ModelSerializer):
    """Public: a first name only, never a phone number."""

    client_name = serializers.SerializerMethodField()
    staff_name = serializers.CharField(source="staff.name", read_only=True)

    class Meta:
        model = Review
        fields = [
            *("id", "created_at", "client_name", "staff", "staff_name"),
            *("business_rating", "staff_rating", "comment"),
        ]
        read_only_fields = ["staff"]

    def get_client_name(self, review) -> str:
        return review.client.name.split(" ")[0]
