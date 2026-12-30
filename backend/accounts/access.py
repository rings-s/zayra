"""Who may do what (docs/development/security.md, "Roles")."""

from dataclasses import dataclass
from functools import cached_property

from django.db.models import Q
from django.http import Http404

from .models import Membership

OWNER, MANAGER, RECEPTIONIST, STAFF = "owner", "manager", "receptionist", "staff"
FRONT_DESK = {OWNER, MANAGER, RECEPTIONIST}
EVERYONE = FRONT_DESK | {STAFF}

PERMISSIONS = {
    "business.view": EVERYONE,
    "business.manage": {OWNER, MANAGER},
    "branches.manage": {OWNER},
    "team.view": EVERYONE,
    "team.manage": {OWNER, MANAGER},
    "visits.view": EVERYONE,  # staff: their own
    "visits.run": EVERYONE,  # check in, start, complete. Staff: their own
    "visits.book": FRONT_DESK,
    "clients.phone": FRONT_DESK,
    "attendance.correct": {OWNER, MANAGER},
    "queue.answer": EVERYONE,  # staff: their own
    "reviews.view": {OWNER, MANAGER},
    "members.manage": {OWNER},
    "billing.manage": {OWNER},
    "activity.view": {OWNER},
    "data.export": {OWNER},
    # Money and stock
    "payments.record": FRONT_DESK,
    "payments.refund": {OWNER, MANAGER},  # and reversing a finished visit
    "commission.own": EVERYONE,
    "commission.view": {OWNER, MANAGER},
    "payouts.manage": {OWNER},
    "cash.count": FRONT_DESK,
    "cash.manage": {OWNER, MANAGER},  # see differences, take cash out
    "money.view": {OWNER, MANAGER},  # managers only if the owner allows: see _granting
    "months.close": {OWNER},
    "products.sell": FRONT_DESK,  # and tick a delivery
    "stock.manage": {OWNER, MANAGER},
    "reports.view": {OWNER, MANAGER},
    # Growth
    "growth.view": FRONT_DESK,  # offers and stamp cards, to answer clients
    "growth.manage": {OWNER, MANAGER},
    "performance.view": {OWNER, MANAGER, STAFF},  # staff: their own numbers
}


@dataclass
class Access:
    user: object
    business: object
    memberships: list

    @cached_property
    def is_owner(self):
        return any(m.role == OWNER for m in self.memberships)

    def _granting(self, permission):
        return [
            m
            for m in self.memberships
            if m.role in PERMISSIONS[permission]
            and (permission != "money.view" or m.role == OWNER or m.sees_money)
        ]

    def has(self, permission):
        """True if the user holds this permission in at least one branch."""
        return bool(self._granting(permission))

    def can(self, permission, branch_id):
        """True for that branch. `None` asks about the whole business."""
        return any(m.branch_id in (None, branch_id) for m in self._granting(permission))

    def scope(self, queryset, permission, branch_lookup="branch"):
        """Keep only rows in branches where the user holds this permission."""
        branches = {m.branch_id for m in self._granting(permission)}
        if None in branches:
            return queryset
        return queryset.filter(**{f"{branch_lookup}__in": branches})

    def scope_visits(self, queryset, permission, own="staff__user"):
        """Like `scope`, but people with the staff role only reach their own visits."""
        allowed = Q(pk__in=[])
        for membership in self._granting(permission):
            rule = Q() if membership.branch_id is None else Q(branch=membership.branch_id)
            if membership.role == STAFF:
                rule &= Q(**{own: self.user})
            elif membership.branch_id is None:
                return queryset
            allowed |= rule
        return queryset.filter(allowed)


def get_access(user, business_id):
    memberships = list(
        Membership.objects.filter(user=user, business=business_id).select_related(
            "business__subscription"
        )
    )
    if not memberships:
        raise Http404
    return Access(user=user, business=memberships[0].business, memberships=memberships)
