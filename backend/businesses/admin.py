from django.contrib import admin

from .models import Branch, Business


class BranchInline(admin.TabularInline):
    model = Branch
    extra = 0


@admin.register(Business)
class BusinessAdmin(admin.ModelAdmin):
    list_display = ["name", "slug", "code", "is_listed", "created_at"]
    search_fields = ["name", "slug", "code"]
    readonly_fields = ["code", "avg_rating", "total_reviews"]
    inlines = [BranchInline]
