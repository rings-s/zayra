from common.viewsets import BusinessViewSet
from rest_framework import mixins

from .models import AuditLog
from .serializers import AuditLogSerializer


class ActivityViewSet(mixins.ListModelMixin, BusinessViewSet):
    queryset = AuditLog.objects.select_related("user")
    serializer_class = AuditLogSerializer
    action_permissions = {"list": "activity.view"}
