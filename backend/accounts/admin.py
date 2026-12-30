from django.contrib import admin

from .models import Client, Membership, User


@admin.register(User)
class UserAdmin(admin.ModelAdmin):
    list_display = ["email", "name", "two_step_enabled", "is_active"]
    search_fields = ["email", "name"]
    exclude = ["password"]
    readonly_fields = ["last_login"]


@admin.register(Membership)
class MembershipAdmin(admin.ModelAdmin):
    list_display = ["user", "business", "branch", "role"]
    list_filter = ["role"]
    raw_id_fields = ["user", "business", "branch"]


@admin.register(Client)
class ClientAdmin(admin.ModelAdmin):
    """No phone numbers in the list: open a record only when support needs it."""

    list_display = ["id", "language", "phone_verified_at", "deleted_at"]
    search_fields = ["phone"]
