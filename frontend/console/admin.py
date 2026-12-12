from django.contrib import admin
from django.contrib.sessions.models import Session

from .models import AuditLog, Deployment, Machine, ProxySession

admin.site.register(Machine)
admin.site.register(ProxySession)
admin.site.register(Session)
admin.site.register(Deployment)


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    """The audit log is append-only: nobody can add, edit or delete entries."""

    list_display = ("timestamp", "actor", "source", "description", "outcome", "ipaddr")
    list_filter = ("source", "outcome", "target_type")
    search_fields = ("action", "description", "actor", "target_id")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
