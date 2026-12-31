"""Which permission each of the console's own pages needs.

``ROUTES`` maps a URL name to a permission, a tuple of alternatives (any one is enough),
or a dict of HTTP method to either (``"*"`` is any other method). The middleware checks it
before the view runs, so views don't have to. Routes that are missing here are refused, and
``test_permissions`` fails if there are any.

The v1 API and the MCP server aren't in it: their endpoints name their permissions in
``api/views.py``.
"""

from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import resolve, reverse
from django.utils.functional import SimpleLazyObject

from . import audit
from .errors import error_page
from .permissions import SECTORS, permission_map, request_permissions


def _any(sector):
    return next(tuple(f"{name}:{action}" for action in actions) for name, _, actions in SECTORS if name == sector)


SIGNED_IN = ()  # everyone who is signed in; the page itself shows only what they can see
# Signed-in superusers. Not a permission, so it can't be granted, and API keys never have it.
SUPERUSER = "superuser"

ROUTES = {
    "index": SIGNED_IN,
    "index_data": SIGNED_IN,
    "machines": SIGNED_IN,

    # Settings
    "console_settings": SIGNED_IN,
    "linked_apis": SIGNED_IN,
    "kubernetes_settings": "credentials:write",
    "cloudflare_settings": "credentials:write",
    "email_settings": "credentials:write",
    "registries": "credentials:write",
    "create_registry": "credentials:write",
    "update_registry": "credentials:write",
    "delete_registry": "credentials:write",
    "test_registry": "credentials:write",
    "api_keys": _any("api_keys"),
    "create_api_key": "api_keys:create",
    "update_api_key": "api_keys:update",
    "revoke_api_key": "api_keys:delete",
    "update_app": "apps:update",
    "disconnect_app": "apps:delete",
    "users": _any("users"),
    "invite_user": "users:create",
    "resend_invite": "users:create",
    "withdraw_invite": "users:create",
    "update_user": "users:update",
    "deactivate_user": "users:deactivate",
    "activate_user": "users:deactivate",
    "delete_user": "users:delete",

    # Machines. Changing one includes everything that is as good as root on it, and what
    # shows its secrets: the shell, services and processes (with their command lines).
    "add_machine": "machines:create",
    "machine_detail": "machines:read",
    "machine_detail_data": "machines:read",
    "machine_metrics_history": "machines:read",
    "machine_delete": "machines:delete",
    "shell": "machines:update",
    "kill_shell_session": "machines:update",
    "processes_data": "machines:update",
    "services": "machines:update",
    "services_data": "machines:update",
    "create_service": "machines:update",
    "service_detail": "machines:update",
    "service_data": "machines:update",
    "service_action": "machines:update",
    "service_logs": "machines:update",

    # Virtual machines
    "launch": "vms:create",
    "launch_options_data": "vms:create",
    "launch_vms": "vms:create",
    "vm_launch": {"GET": ("vms:read", "vms:create"), "*": "vms:create"},
    "vm_launch_content": "vms:create",
    "create_vm": "vms:create",
    "download_iso": "vms:create",
    "vm_detail": "vms:read",
    "vm_edit": "vms:update",
    "vm_start": "vms:update",
    "vm_stop": "vms:update",
    "vm_restart": "vms:update",
    "vm_connect": "vms:update",
    "vm_display": "vms:update",
    "vm_disconnect": "vms:update",
    "vm_delete": "vms:delete",
    "vm_shared_folder": {"GET": "vms:read", "*": "vms:update"},
    "vm_shared_files": {"GET": "vms:read", "*": "vms:update"},
    "vm_shared_content": {"GET": "vms:read", "*": "vms:update"},

    # Deployments
    "deploy": "deployments:create",
    "deploy_image": "deployments:create",
    "deploy_routes": "networks:create",
    "deploy_address": "networks:create",
    "deployment_detail": "deployments:read",
    "deployment_detail_data": "deployments:read",
    "deployment_metrics": "deployments:read",
    "deployment_metrics_history": "deployments:read",
    "pod_logs": "deployments:read",
    "update_deployment": "deployments:update",
    "update_deployment_health_check": "deployments:update",
    "start_deployment": "deployments:update",
    "stop_deployment": "deployments:update",
    "delete_deployment": "deployments:delete",

    # Automations. Their actions need permissions too (see automation_views.py).
    "create_automation": "automations:create",
    "automation_detail": "automations:read",
    "edit_automation": "automations:update",
    "run_automation": "automations:update",
    "dry_run_automation": "automations:update",
    "enable_automation": "automations:update",
    "disable_automation": "automations:update",
    "regenerate_automation_webhook": "automations:update",
    "clear_automation_error_logs": "automations:update",
    "delete_automation": "automations:delete",

    # Networks: public addresses are created and deleted; linking a tunnel changes a machine's
    "tunnels": "networks:read",
    "tunnels_data": "networks:read",
    "tunnels_public_route_options": ("networks:read", "networks:create"),
    "deployment_public_route_options": ("networks:read", "networks:create"),
    "create_machine_public_route": "networks:create",
    "create_deployment_public_route": "networks:create",
    "delete_machine_public_route": "networks:delete",
    "delete_deployment_public_route": "networks:delete",
    "add_tunnel": "networks:update",
    "remove_tunnel": "networks:update",
    "network_log": "network_logs:read",
    "network_log_data": "network_logs:read",

    # The admin pages
    "admin_overview": SUPERUSER,
    "admin_audit_log": SUPERUSER,
    "admin_audit_log_data": SUPERUSER,
    "admin_users": SUPERUSER,
    "admin_user": SUPERUSER,
    "admin_database": SUPERUSER,
    "admin_table": SUPERUSER,
    "admin_cell": SUPERUSER,
    "admin_record": SUPERUSER,
    "admin_delete": SUPERUSER,
}

# These check who calls them on their own: with a password, a token in the URL or a secret.
OWN_CHECKS = {
    "health", "login", "logout", "accept_invite", "mcp",
    "oauth_protected_resource", "oauth_authorization_server",
    "oauth_register", "oauth_authorize", "oauth_token", "oauth_revoke",
    "automation_webhook", "automation_engine_state", "automation_engine_action",
    "network_engine_workloads", "network_engine_routes",
}


def required_permissions(url_name, method="GET"):
    """The alternatives that allow this, or None for a route nobody registered."""
    needed = ROUTES.get(url_name)
    if isinstance(needed, dict):
        needed = needed.get("GET" if method == "HEAD" else method, needed.get("*"))
    return (needed,) if isinstance(needed, str) else needed


def is_superuser(request):
    """Whether a superuser is signed in. Not true for their API keys."""
    user = getattr(request, "user", None)
    return bool(user and user.is_active and user.is_superuser and getattr(request, "api_key", None) is None)


def allowed(request, url_name, method="GET"):
    needed = required_permissions(url_name, method)
    if needed == (SUPERUSER,):
        return is_superuser(request)
    return needed is not None and (not needed or bool(set(needed) & request_permissions(request)))


def redirect_if_allowed(request, url_name, **kwargs):
    """Go to a page, or to the dashboard for those who can change something but not see it."""
    return redirect(reverse(url_name, kwargs=kwargs) if allowed(request, url_name) else "index")


class AccessMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view, args, kwargs):
        match = request.resolver_match or resolve(request.path_info)
        if (
            hasattr(view, "api_methods") or match.url_name in OWN_CHECKS
            or not request.user.is_authenticated  # the view asks them to sign in
        ):
            return None
        if allowed(request, match.url_name, request.method):
            return None
        needed = " or ".join(required_permissions(match.url_name, request.method) or ())
        audit.annotate(request, metadata={"required_permission": needed or "none allows this"})
        message = "Nobody can do this."
        if needed:
            message = f"You don't have permission to do this. It needs {needed}."
        if needed == SUPERUSER:
            message = "Only superusers can do this."
        if getattr(view, "answers_json", False) or "application/json" in request.headers.get("Accept", ""):
            return JsonResponse({"error": message}, status=403)
        return error_page(request, message, status=403)


def permissions_context(request):
    """``can`` in every template: ``{% if can.vms.update %}``, and ``is_superuser``."""
    return {
        "can": SimpleLazyObject(lambda: permission_map(request_permissions(request))),
        "is_superuser": is_superuser(request),
    }
