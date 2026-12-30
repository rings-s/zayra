from drf_spectacular.utils import OpenApiParameter
from rest_framework import serializers

IDEMPOTENCY_HEADER = OpenApiParameter(
    "Idempotency-Key", str, OpenApiParameter.HEADER, description="A retry never records twice."
)


def idempotency_key(request, who):
    key = request.headers.get("Idempotency-Key", "")
    if len(key) > 100:
        raise serializers.ValidationError({"Idempotency-Key": ["Use up to 100 characters."]})
    return f"{who}:{key}" if key else None
