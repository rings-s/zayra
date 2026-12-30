from django.contrib import admin

from .models import Subscription


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    """Read-only except the trial date: Polar decides everything else."""

    list_display = ["business", "plan", "status", "trial_ends_at", "current_period_end"]
    list_filter = ["plan", "status"]

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in Subscription._meta.fields if f.name != "trial_ends_at"]

    def has_add_permission(self, request):
        return False
