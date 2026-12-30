from django.contrib import admin

from .models import VatRate


@admin.register(VatRate)
class VatRateAdmin(admin.ModelAdmin):
    """The government changes this rate. A new row applies from its date on."""

    list_display = ["rate", "valid_from"]
