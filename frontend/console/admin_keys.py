"""The admin pages about everyone's API keys and connected apps."""

import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, F, Q
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import urlencode
from django.views.decorators.http import require_http_methods

from . import audit
from .grants import Actor, grantable_to_key, revoke_key, update_key
from .models import APIKey, AuditLog, OAuthClient
from .oauth import MAX_REDIRECT_URIS, redirect_uris_problem
from .ops import OperationError
from .permissions import KEY_PERMISSIONS, permission_grid, permission_summary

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


def _revoke_all(found):
    """Revoke these, and return their names. Some may go along with the key that created them."""
    names = []
    with transaction.atomic():
        for api_key in found.filter(revoked_at__isnull=True).select_related("user", "oauth_client"):
            if APIKey.objects.filter(pk=api_key.pk, revoked_at__isnull=True).exists():
                revoke_key(api_key.user, api_key.pk, app=api_key.is_oauth_connection)
            names.append(f"{api_key} of {api_key.user.username}")
    return names


def _counted(count, noun):
    return f"{count} {noun}{'' if count == 1 else 's'}"


# --- the list --------------------------------------------------------------------------

def _selected(request):
    chosen = request.POST.getlist("pk")
    if not chosen or not all(pk.isascii() and pk.isdigit() and len(pk) < 19 for pk in chosen):
        raise OperationError("Select something first.")
    return chosen


def _revoke_selected(request):
    names = _revoke_all(APIKey.objects.filter(pk__in=_selected(request)))
    audit.annotate(request, metadata={"revoked": names})
    return f"Revoked {len(names)}, with the keys they created."


def _delete_selected_clients(request):
    clients = OAuthClient.objects.filter(pk__in=_selected(request))
    names = [str(client) for client in clients]
    clients.delete()
    audit.annotate(request, metadata={"deleted": names})
    return f"Deleted {_counted(len(names), 'registered app')}, with their connections."


LIST_ACTIONS = {"revoke_selected": _revoke_selected, "delete_clients": _delete_selected_clients}


def _run(request, actions, *arguments):
    """Do what a form asks. Returns the error, if there is one."""
    try:
        if request.POST.get("action") not in actions:
            raise OperationError("Unknown action.")
        messages.success(request, actions[request.POST["action"]](request, *arguments))
    except OperationError as problem:
        audit.annotate(request, error=problem.message)
        return problem
    return None


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def keys(request):
    problem = None
    if request.method == "POST":
        problem = _run(request, LIST_ACTIONS)
        if problem is None:
            query = request.GET.urlencode()
            return redirect(reverse("admin_keys") + (f"?{query}" if query else ""))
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
            ("Connected apps", "App", "Disconnect", [key for key in found if key.is_oauth_connection]),
            ("API keys", "Key", "Revoke", [key for key in found if not key.is_oauth_connection]),
        ],
        "clients": clients,
        "error": problem.message if problem else "",
    }, status=problem.status if problem else 200)


# --- a key or connected app ------------------------------------------------------------

def _update(request, api_key):
    app = api_key.is_oauth_connection
    update_key(
        Actor.of(request), api_key.pk, app=app, owner=api_key.user,
        name=None if app else request.POST.get("name", ""),
        permissions=request.POST.getlist("permissions"),
    )
    audit.annotate(request, metadata={"permissions_before": api_key.permissions})
    return "Saved."


def _delete(request, api_key):
    """Only once it is revoked, so that what still works isn't deleted by mistake."""
    if api_key.revoked_at is None:
        raise OperationError("Revoke this first.", status=409)
    api_key.delete()
    return f"Deleted {api_key.name}."


KEY_ACTIONS = {"update": _update, "revoke": revoke, "delete": _delete}


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def key(request, key_id):
    api_key = APIKey.objects.select_related("user", "oauth_client", "created_by").filter(pk=key_id).first()
    if api_key is None:
        messages.error(request, "That key or app doesn't exist anymore.")
        return redirect("admin_keys")
    audit.annotate(request, context={"key_name": str(api_key), "username": api_key.user.username})
    problem, name, permissions = None, api_key.name, api_key.permissions
    if request.method == "POST":
        problem = _run(request, KEY_ACTIONS, api_key)
        if problem is None:
            return redirect("admin_keys") if request.POST["action"] == "delete" else redirect("admin_key", key_id)
        if request.POST.get("action") == "update":  # keep what was filled in
            name, permissions = request.POST.get("name", name), request.POST.getlist("permissions")
    return render(request, "admin_panel/key.html", {
        "admin_tab": "keys",
        "key": api_key,
        "form_name": name,
        "grid": permission_grid(grantable_to_key(api_key, KEY_PERMISSIONS), permissions),
        "summary": permission_summary(api_key.permissions),
        "created_keys": api_key.created_keys.order_by("-created_at"),
        "recent": AuditLog.objects.filter(api_key_id=key_id).order_by("-timestamp", "-id")[:RECENT],
        "audit_url": audit_log_url(api_key),
        "error": problem.message if problem else "",
    }, status=problem.status if problem else 200)


# --- a registered app ------------------------------------------------------------------

def _update_client(request, client):
    name = request.POST.get("name", "").strip()[:100]
    uris = request.POST.get("redirect_uris", "").split()
    if not name:
        raise OperationError("Give this app a name.")
    if redirect_uris_problem(uris):
        raise OperationError(
            f"Enter 1 to {MAX_REDIRECT_URIS} addresses, one on each line. They must be https, or http to localhost.")
    before = {"name": client.name, "redirect_uris": client.redirect_uris}
    with transaction.atomic():
        client.name, client.redirect_uris = name, uris
        client.save(update_fields=["name", "redirect_uris"])
        APIKey.objects.filter(oauth_client=client).update(name=name)
    audit.annotate(request, metadata={"before": before, "after": {"name": name, "redirect_uris": uris}})
    return "Saved."


def _disconnect_everyone(request, client):
    names = _revoke_all(APIKey.objects.filter(oauth_client=client))
    audit.annotate(request, metadata={"revoked": names})
    return f"Disconnected {_counted(len(names), 'user')}."


def _delete_client(request, client):
    client.delete()
    return f"Deleted {client.name}."


CLIENT_ACTIONS = {"update": _update_client, "disconnect": _disconnect_everyone, "delete": _delete_client}


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def client(request, client_pk):
    found = OAuthClient.objects.filter(pk=client_pk).first()
    if found is None:
        messages.error(request, "That app doesn't exist anymore.")
        return redirect("admin_keys")
    audit.annotate(request, context={"client_name": found.name, "client_id": found.client_id})
    name, uris, problem = found.name, "\n".join(found.redirect_uris), None
    if request.method == "POST":
        problem = _run(request, CLIENT_ACTIONS, found)
        if problem is None:
            return redirect("admin_keys") if request.POST["action"] == "delete" else redirect("admin_client", client_pk)
        if request.POST.get("action") == "update":
            name, uris = request.POST.get("name", name), request.POST.get("redirect_uris", uris)
    return render(request, "admin_panel/client.html", {
        "admin_tab": "keys",
        "client": found,
        "form_name": name,
        "form_uris": uris,
        "connections": APIKey.objects.filter(
            oauth_client=found, revoked_at__isnull=True).select_related("user").order_by("user__username"),
        "error": problem.message if problem else "",
    }, status=problem.status if problem else 200)
