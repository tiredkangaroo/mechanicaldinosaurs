from django.contrib import admin
from django.contrib.sessions.models import Session
from django.db.models import Count, Q

from . import audit
from .models import APIKey, AuditLog, Deployment, Machine, OAuthClient, OAuthConnection, ProxySession
from .oauth import revoke_connection

admin.site.register(Machine)
admin.site.register(ProxySession)
admin.site.register(Session)
admin.site.register(Deployment)


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    """The audit log is append-only: nobody can add, edit or delete entries."""

    list_display = ("timestamp", "actor", "api_key_name", "source", "description", "outcome", "ipaddr")
    list_filter = ("source", "outcome", "target_type")
    search_fields = ("action", "description", "actor", "api_key_name", "target_id")
    readonly_fields = ("timestamp",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


def _names(objects, limit=10):
    names = [str(obj.name) for obj in objects[:limit]]
    more = len(objects) - limit
    return ", ".join(names) + (f" and {more} more" if more > 0 else "")


class _ReadOnlyDeletableAdmin(admin.ModelAdmin):
    """Can be viewed and deleted in the admin, but not added or edited."""

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(OAuthClient)
class OAuthClientAdmin(_ReadOnlyDeletableAdmin):
    """Apps registered through the MCP server's OAuth (dynamic client registration).

    Deleting an app also deletes everyone's connections to it and their tokens,
    and frees a slot under ``OAUTH_MAX_REGISTERED_APPS``.
    """

    list_display = ("name", "client_id", "active_connections", "token_endpoint_auth_method", "created_at")
    search_fields = ("name", "client_id")
    readonly_fields = (
        "name", "client_id", "client_uri", "redirect_uris", "token_endpoint_auth_method", "created_at",
    )
    exclude = ("client_secret_hash",)
    ordering = ("-created_at",)

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _active_connections=Count("grants", filter=Q(grants__revoked_at__isnull=True)),
        )

    @admin.display(description="Active connections", ordering="_active_connections")
    def active_connections(self, obj):
        return obj._active_connections

    def delete_model(self, request, obj):
        self.delete_queryset(request, OAuthClient.objects.filter(pk=obj.pk))

    def delete_queryset(self, request, queryset):
        apps = list(queryset)
        connections = APIKey.objects.filter(oauth_client__in=apps).count()
        audit.annotate(
            request,
            action="oauth.app_deleted",
            description=(
                f"Deleted {len(apps)} OAuth app{'s' if len(apps) != 1 else ''} "
                f"({_names(apps)}) and {connections} connection{'s' if connections != 1 else ''}"
            )[:500],
            metadata={"client_ids": [app.client_id for app in apps], "connections_deleted": connections},
        )
        queryset.delete()


@admin.register(OAuthConnection)
class OAuthConnectionAdmin(_ReadOnlyDeletableAdmin):
    """People's OAuth connections to apps. Deleting one disconnects it and
    removes its tokens and the API keys it created; audit entries it made keep
    their user and its name. "Disconnect" keeps the record instead."""

    list_display = ("name", "user", "permission_list", "created_at", "last_used_at", "revoked_at")
    list_filter = (("revoked_at", admin.EmptyFieldListFilter),)
    search_fields = ("name", "user__username", "oauth_client__client_id")
    readonly_fields = ("name", "user", "oauth_client", "permissions", "created_at", "last_used_at", "revoked_at")
    exclude = ("key_prefix", "key_hash")
    ordering = ("-created_at",)
    actions = ("disconnect",)

    def get_queryset(self, request):
        return super().get_queryset(request).filter(oauth_client__isnull=False).select_related("user")

    @admin.display(description="Permissions")
    def permission_list(self, obj):
        return ", ".join(obj.permissions)

    @admin.action(description="Disconnect selected connections (keep the record)")
    def disconnect(self, request, queryset):
        connections = list(queryset.filter(revoked_at__isnull=True))
        for connection in connections:
            revoke_connection(connection.user, connection.id)
        audit.annotate(
            request,
            action="oauth.disconnected",
            description=f"Disconnected {len(connections)} OAuth connection(s) ({_names(connections)})"[:500],
            metadata={"connection_ids": [c.id for c in connections]},
        )
        self.message_user(request, f"Disconnected {len(connections)} connection(s).")

    def delete_model(self, request, obj):
        self.delete_queryset(request, APIKey.objects.filter(pk=obj.pk))

    def delete_queryset(self, request, queryset):
        connections = list(queryset.filter(oauth_client__isnull=False).select_related("user"))
        audit.annotate(
            request,
            action="oauth.connection_deleted",
            description=(
                f"Deleted {len(connections)} OAuth connection{'s' if len(connections) != 1 else ''} "
                f"({', '.join(f'{c.name} for {c.user.get_username()}' for c in connections[:10])})"
            )[:500],
            metadata={"connection_ids": [c.id for c in connections]},
        )
        APIKey.objects.filter(pk__in=[c.pk for c in connections]).delete()
