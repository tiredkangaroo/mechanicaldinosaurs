import hashlib
import secrets

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from . import audit
from .api_key_permissions import VALID_PERMISSIONS, permissions_for_user
from .ops import NotFound, OperationError
from .linked_api_context import linked_api_context
from .models import APIKey


def _settings_context(user, **extra):
    return linked_api_context("api_keys", user=user, **extra)


@login_required
def api_keys(request):
    return render(request, "linked_apis.html", _settings_context(request.user))


def issue_api_key(user, name, permissions, allowed=None):
    """Create a key for ``user``; returns ``(api_key, raw_key)``.

    The raw key is never stored (only its SHA-256), so it can be shown once.
    ``allowed`` optionally limits which permissions may be granted (an API
    key can't mint a key more powerful than itself).
    """
    name = (name or "").strip()
    if not isinstance(permissions, (list, tuple)):
        raise OperationError("permissions must be a list.")
    requested = {str(permission) for permission in permissions}
    grantable = {value for value, _ in permissions_for_user(user)}
    if allowed is not None:
        grantable &= set(allowed)
    if not name:
        raise OperationError("Give this API key a name.")
    unknown = requested - VALID_PERMISSIONS
    if unknown:
        raise OperationError(f"Unknown permissions: {', '.join(sorted(unknown))}.")
    if not requested:
        raise OperationError("Select at least one permission for this API key.")
    forbidden = requested - grantable
    if forbidden:
        raise OperationError(
            f"You can't grant these permissions: {', '.join(sorted(forbidden))}.", status=403,
        )

    raw_key = f"mdk_{secrets.token_urlsafe(32)}"
    api_key = APIKey.objects.create(
        user=user,
        name=name[:100],
        key_prefix=raw_key[:12],
        key_hash=hashlib.sha256(raw_key.encode("utf-8")).hexdigest(),
        permissions=sorted(requested),
    )
    return api_key, raw_key


def revoke_key(user, key_id):
    api_key = APIKey.objects.filter(id=key_id, user=user, revoked_at__isnull=True).first()
    if api_key is None:
        raise NotFound("API key not found.")
    api_key.revoked_at = timezone.now()
    api_key.save(update_fields=["revoked_at"])
    return api_key


@login_required
@require_POST
@never_cache
def create_api_key(request):
    try:
        api_key, raw_key = issue_api_key(
            request.user, request.POST.get("name", ""), request.POST.getlist("permissions"),
        )
    except OperationError as error:
        audit.annotate(request, error=error.message)
        return render(
            request,
            "linked_apis.html",
            _settings_context(request.user, error=error.message),
            status=error.status,
        )
    audit.annotate(request, context={"key_id": api_key.id}, metadata={"key_prefix": api_key.key_prefix})
    return render(
        request,
        "linked_apis.html",
        _settings_context(request.user, created_key=raw_key, created_key_name=api_key.name),
    )


@login_required
@require_POST
def revoke_api_key(request, key_id):
    try:
        api_key = revoke_key(request.user, key_id)
    except OperationError as error:
        audit.annotate(request, error=error.message)
        return HttpResponse(error.message, status=error.status)
    audit.annotate(request, context={"key_name": api_key.name})
    return redirect("api_keys")
