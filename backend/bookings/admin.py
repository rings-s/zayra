from django.contrib import admin

from .models import Appointment, Service


@admin.register(Appointment)
class AppointmentAdmin(admin.ModelAdmin):
    """Read-only: a visit changes only through the services, which keep messages correct."""

    list_display = ["start_at", "business", "branch", "staff", "status", "source"]
    list_filter = ["status", "source"]
    list_select_related = ["business", "branch", "staff"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Service)
class ServiceAdmin(admin.ModelAdmin):
    list_display = ["name", "business", "duration_minutes", "price", "is_active"]
    raw_id_fields = ["business"]
