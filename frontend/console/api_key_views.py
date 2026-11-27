import hashlib
import secrets

from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .api_key_permissions import API_KEY_PERMISSIONS
from .linked_api_context import linked_api_context
from .models import APIKey


def _settings_context(user, **extra):
    return linked_api_context("api_keys", user=user, **extra)


@login_required
def api_keys(request):
    return render(request, "linked_apis.html", _settings_context(request.user))


@login_required
@require_POST
@never_cache
def create_api_key(request):
    name = request.POST.get("name", "").strip()
    requested_permissions = request.POST.getlist("permissions")
    valid_permissions = {permission for permission, _ in API_KEY_PERMISSIONS}
    selected_permissions = sorted(set(requested_permissions) & valid_permissions)

    if not name:
        return render(
            request,
            "linked_apis.html",
            _settings_context(request.user, error="Give this API key a name."),
            status=400,
        )
    if not selected_permissions:
        return render(
            request,
            "linked_apis.html",
            _settings_context(
                request.user,
                error="Select at least one permission for this API key.",
            ),
            status=400,
        )

    raw_key = f"mdk_{secrets.token_urlsafe(32)}"
    api_key = APIKey.objects.create(
        user=request.user,
        name=name[:100],
        key_prefix=raw_key[:12],
        key_hash=hashlib.sha256(raw_key.encode("utf-8")).hexdigest(),
        permissions=selected_permissions,
    )
    return render(
        request,
        "linked_apis.html",
        _settings_context(
            request.user,
            created_key=raw_key,
            created_key_name=api_key.name,
        ),
    )


@login_required
@require_POST
def revoke_api_key(request, key_id):
    api_key = get_object_or_404(APIKey, id=key_id, user=request.user, revoked_at__isnull=True)
    api_key.revoked_at = timezone.now()
    api_key.save(update_fields=["revoked_at"])
    return redirect("api_keys")
