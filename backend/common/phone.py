import hashlib
import hmac
import re

from django.conf import settings
from rest_framework import serializers

_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def normalize_phone(value):
    """Return a Saudi mobile number as +9665XXXXXXXX. Only Saudi numbers are allowed at launch."""
    digits = re.sub(r"[\s\-()]", "", value.translate(_ARABIC_DIGITS))
    match = re.fullmatch(r"(?:\+?966|00966|0)?(5\d{8})", digits)
    if not match:
        raise ValueError("Not a Saudi mobile number.")
    return f"+966{match[1]}"


def phone_hash(phone):
    """A stable value for counting people without storing or logging their number."""
    return hmac.new(settings.SECRET_KEY.encode(), phone.encode(), hashlib.sha256).hexdigest()


class PhoneField(serializers.CharField):
    default_error_messages = {"phone": "Enter a Saudi mobile number, such as 05xxxxxxxx."}

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if not value:
            return value
        try:
            return normalize_phone(value)
        except ValueError:
            self.fail("phone")
