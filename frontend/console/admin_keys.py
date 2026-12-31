"""The admin pages about everyone's API keys and connected apps."""

import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, F, Q
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import urlencode
from django.views.decorators.http import require_GET, require_http_methods

from . import audit
from .grants import revoke_key
from .models import APIKey, AuditLog, OAuthClient
from .ops import OperationError
from .permissions import permission_summary

RECENT = 10


def audit_log_url(api_key):
    """The audit log with only what was done with this key or app."""
    filters = [{"field": "api_key", "op": "any", "values": [f"/key/{api_key.pk}"]}]
    return f"{reverse('admin_audit_log')}?{urlencode({'filters': json.dumps(filters)})}"


def revoke(request, api_key):
    """Revoke anyone's key or connection. Returns what to say about it."""
    revoked = revoke_key(api_key.user, api_key.pk, app=api_key.is_oauth_connection)
    audit.annotate(request, metadata={"also_revoked": revoked.also_revoked} if revoked.also_revoked else None)
    done = "Disconnected" if api_key.is_oauth_connection else "Revoked"
    return f"{done} {api_key.name}{', and revoked the keys it created' if revoked.also_revoked else ''}."


@login_required
@require_GET
def keys(request):
    search = request.GET.get("q", "").strip().replace("\0", "")
    with_revoked = request.GET.get("revoked") == "1"
    found = APIKey.objects.select_related("user", "oauth_client", "created_by")
    clients = OAuthClient.objects.annotate(
        connections=Count("grants", filter=Q(grants__revoked_at__isnull=True)),
    ).order_by("-created_at")
    if not with_revoked:
        found = found.filter(revoked_at__isnull=True)
    if search:
        found = found.filter(
            Q(name__icontains=search) | Q(key_prefix__icontains=search) | Q(user__username__icontains=search)
            | Q(oauth_client__client_id=search)
        )
        clients = clients.filter(Q(name__icontains=search) | Q(client_id=search))
    # the ones used last first, and those never used at the end
    found = list(found.order_by(F("last_used_at").desc(nulls_last=True), "-created_at"))
    for key in found:
        key.summary = permission_summary(key.permissions)
    return render(request, "admin_panel/keys.html", {
        "admin_tab": "keys",
        "search": search,
        "with_revoked": with_revoked,
        "groups": [
            ("Connected apps", "App", [key for key in found if key.is_oauth_connection]),
            ("API keys", "Key", [key for key in found if not key.is_oauth_connection]),
        ],
        "clients": clients,
    })


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def key(request, key_id):
    api_key = APIKey.objects.select_related("user", "oauth_client", "created_by").filter(pk=key_id).first()
    if api_key is None:
        messages.error(request, "That key or app doesn't exist anymore.")
        return redirect("admin_keys")
    audit.annotate(request, context={"key_name": str(api_key), "username": api_key.user.username})
    error, status = "", 200
    if request.method == "POST":
        try:
            if request.POST.get("action") != "revoke":
                raise OperationError("Unknown action.")
            messages.success(request, revoke(request, api_key))
            return redirect("admin_key", key_id)
        except OperationError as problem:
            error, status = problem.message, problem.status
            audit.annotate(request, error=error)
    return render(request, "admin_panel/key.html", {
        "admin_tab": "keys",
        "key": api_key,
        "summary": permission_summary(api_key.permissions),
        "created_keys": api_key.created_keys.order_by("-created_at"),
        "recent": AuditLog.objects.filter(api_key=api_key).order_by("-timestamp", "-id")[:RECENT],
        "audit_url": audit_log_url(api_key),
        "error": error,
    }, status=status)
