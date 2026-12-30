from accounts.access import get_access
from billing.access import has_access
from billing.plans import has_feature
from django.conf import settings
from rest_framework import exceptions, permissions, viewsets

from .exceptions import DomainError


def refuse_paused(branch):
    if branch.is_paused:
        raise DomainError(
            "branch_paused", "Your plan does not include this branch right now.", status=403
        )


class BusinessViewSet(viewsets.GenericViewSet):
    """Base for every route under /businesses/{business_id}/.

    It starts from the signed-in user's memberships, so another business is always a 404.
    Do not bypass it without a review (docs/development/security.md).
    """

    # Action name -> permission from accounts.access. A missing action is a programming error.
    action_permissions: dict[str, str] = {}
    # Path from the model to its branch. None means the record belongs to the whole business.
    branch_lookup: str | None = None
    # Writes that keep working after a subscription ends, so the front desk never stops.
    allowed_when_ended: frozenset[str] = frozenset()
    # Plan feature needed to change things, for the whole viewset or per action. Reading stays
    # open, so a shop that moves to a smaller plan keeps its records.
    feature: str | None = None
    action_features: dict[str, str] = {}
    # Actions that change something in a branch. They stop while a smaller plan pauses it.
    # Finishing what already began, such as a visit or a bill, is never listed here.
    stopped_when_paused: frozenset[str] = frozenset()
    # Shared records that a manager of one branch may still add, such as a supplier.
    any_branch_may_write: frozenset[str] = frozenset()

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.access = get_access(request.user, kwargs["business_id"])
        if self.action in (None, "metadata"):
            raise exceptions.MethodNotAllowed(request.method)
        if (
            self.access.is_owner
            and settings.REQUIRE_OWNER_TWO_STEP
            and not request.user.two_step_enabled
        ):
            raise DomainError("two_step_required", "Turn on two-step sign-in first.", status=403)
        self.permission = self.action_permissions[self.action]
        writes = request.method not in permissions.SAFE_METHODS
        allowed = self.access.has(self.permission)
        if writes and self.branch_lookup is None and self.action not in self.any_branch_may_write:
            # A manager of one branch cannot change something every branch shares.
            allowed = self.access.can(self.permission, None)
        if not allowed:
            raise exceptions.PermissionDenied()
        if (
            writes
            and self.action not in self.allowed_when_ended
            and not has_access(self.access.business)
        ):
            raise DomainError(
                "subscription_ended", "Your plan has ended. Restart it to continue.", status=403
            )
        feature = self.action_features.get(self.action, self.feature)
        if writes and feature and not has_feature(self.access.business, feature):
            raise DomainError(
                "plan_feature",
                "Your plan does not include this.",
                status=403,
                fields={"feature": feature},
            )

    def get_object(self):
        found = super().get_object()
        if (
            self.action in self.stopped_when_paused
            and self.request.method not in permissions.SAFE_METHODS
        ):
            refuse_paused(found if self.branch_lookup is None else found.branch)
        return found

    def get_queryset(self):
        queryset = super().get_queryset()
        if getattr(self, "swagger_fake_view", False):
            return queryset.none()
        queryset = queryset.filter(business=self.access.business)
        if self.branch_lookup:
            queryset = self.access.scope(queryset, self.permission, self.branch_lookup)
        return queryset
