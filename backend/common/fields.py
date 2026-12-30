from businesses.models import Branch
from rest_framework import serializers

from .viewsets import refuse_paused


class BusinessRelatedField(serializers.PrimaryKeyRelatedField):
    """A foreign key that only accepts records of the current business.

    With `branch_lookup`, it also only accepts branches the member may act on.
    """

    def __init__(self, *, branch_lookup=None, **kwargs):
        self.branch_lookup = branch_lookup
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        found = super().to_internal_value(data)
        view = self.context["view"]
        if isinstance(found, Branch) and view.action not in view.allowed_when_ended:
            refuse_paused(found)  # nothing new starts in a paused branch
        return found

    def get_queryset(self):
        queryset = super().get_queryset()
        view = self.context["view"]
        if not hasattr(view, "access"):  # schema generation
            return queryset.none()
        queryset = queryset.filter(business=view.access.business)
        if self.branch_lookup:
            queryset = view.access.scope(queryset, view.permission, self.branch_lookup)
        return queryset
