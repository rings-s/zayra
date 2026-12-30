from rest_framework import serializers

from .models import AuditLog


class AuditLogSerializer(serializers.ModelSerializer):
    user_name = serializers.CharField(source="user.name", default=None)

    class Meta:
        model = AuditLog
        fields = [
            *("id", "created_at", "user", "user_name", "action", "object_type", "object_id"),
            *("before", "after"),
        ]
