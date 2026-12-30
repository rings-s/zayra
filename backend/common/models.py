import uuid

from django.db import models


class BaseModel(models.Model):
    """Time-ordered UUID key and a creation time."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid7, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True


class BusinessModel(BaseModel):
    """Every business-owned row carries `business_id`, so tenant filters never need a join."""

    business = models.ForeignKey("businesses.Business", on_delete=models.CASCADE, related_name="+")

    class Meta:
        abstract = True
