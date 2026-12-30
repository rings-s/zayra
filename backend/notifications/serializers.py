from django.db import transaction
from rest_framework import serializers

from .models import ClientDevice, MessagePreference


class ClientDeviceSerializer(serializers.Serializer):
    push_token = serializers.RegexField(r"^Expo(nent)?PushToken\[[^\]\s]+\]$", max_length=200)
    platform = serializers.ChoiceField(choices=ClientDevice.Platform)

    @transaction.atomic
    def save(self, **kwargs):
        # A phone passed to someone else must stop getting the first person's messages.
        ClientDevice.objects.update_or_create(
            push_token=self.validated_data["push_token"],
            defaults={
                "client": kwargs["client"],
                "platform": self.validated_data["platform"],
            },
        )


class MessagePreferenceSerializer(serializers.ModelSerializer):
    class Meta:
        model = MessagePreference
        fields = ["business", "marketing_allowed"]
