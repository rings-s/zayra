from django.contrib import admin

from .models import Review


@admin.register(Review)
class ReviewAdmin(admin.ModelAdmin):
    list_display = ["created_at", "business", "staff", "business_rating", "staff_rating"]
    raw_id_fields = ["business", "appointment", "client", "staff"]
