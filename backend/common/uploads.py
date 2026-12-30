import uuid
from pathlib import PurePath

from django.core.exceptions import ValidationError
from django.utils.deconstruct import deconstructible

MAX_IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


@deconstructible
class RandomName:
    """Store uploads under a random name, so the original file name never leaks."""

    def __init__(self, folder):
        self.folder = folder

    def __call__(self, instance, filename):
        return f"{self.folder}/{uuid.uuid4().hex}{PurePath(filename).suffix.lower()}"


def validate_image(file):
    if PurePath(file.name).suffix.lower() not in IMAGE_EXTENSIONS:
        raise ValidationError("Use a JPG, PNG or WebP image.", code="image_type")
    if file.size > MAX_IMAGE_BYTES:
        raise ValidationError("Images can be up to 5 MB.", code="image_size")
