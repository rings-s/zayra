from django.contrib import admin

from .models import Notification


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ["created_at", "business", "kind", "channel", "status", "error_code", "cost"]
    list_filter = ["channel", "status", "kind"]
    raw_id_fields = ["business", "client", "appointment"]
