from django.contrib import admin

from .models import Staff, StaffSchedule, TimeOff


class ScheduleInline(admin.TabularInline):
    model = StaffSchedule
    exclude = ["business"]
    extra = 0
    can_delete = False
    max_num = 0


@admin.register(Staff)
class StaffAdmin(admin.ModelAdmin):
    list_display = ["name", "business", "branch", "is_active"]
    raw_id_fields = ["business", "branch", "user"]
    inlines = [ScheduleInline]


admin.site.register(TimeOff)
