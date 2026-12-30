from django.contrib import admin

from .models import Campaign, LoyaltyProgram, Offer


@admin.register(LoyaltyProgram)
class LoyaltyProgramAdmin(admin.ModelAdmin):
    list_display = ["business", "visits_needed", "is_active"]
    raw_id_fields = ["business", "reward_service"]


@admin.register(Offer)
class OfferAdmin(admin.ModelAdmin):
    list_display = ["name", "business", "percent", "start_on", "end_on", "stopped_at"]
    raw_id_fields = ["business", "branch", "services"]


@admin.register(Campaign)
class CampaignAdmin(admin.ModelAdmin):
    list_display = ["created_at", "business", "kind", "automatic_month"]
    raw_id_fields = ["business", "offer", "created_by"]
