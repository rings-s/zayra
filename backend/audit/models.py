from common.models import BaseModel
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models


class AuditLog(BaseModel):
    """Who changed what, and when (OPS-3). A database trigger refuses edits and deletes."""

    business = models.ForeignKey("businesses.Business", on_delete=models.PROTECT, related_name="+")
    user = models.ForeignKey("accounts.User", on_delete=models.PROTECT, null=True, related_name="+")
    action = models.CharField(max_length=60)
    object_type = models.CharField(max_length=60)
    object_id = models.UUIDField()
    before = models.JSONField(default=dict, encoder=DjangoJSONEncoder)
    after = models.JSONField(default=dict, encoder=DjangoJSONEncoder)

    class Meta:
        indexes = [models.Index(fields=["business", "-created_at"])]

    def __str__(self):
        return self.action
