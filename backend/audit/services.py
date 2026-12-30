from .models import AuditLog


def record(access, action, obj, *, before=None, after=None):
    """Call inside the same transaction as the change, so both are saved or neither is."""
    return AuditLog.objects.create(
        business=access.business,
        user=access.user,
        action=action,
        object_type=obj._meta.label_lower,
        object_id=obj.pk,
        before=before or {},
        after=after or {},
    )
