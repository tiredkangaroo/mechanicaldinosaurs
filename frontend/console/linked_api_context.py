import os

from django.contrib.auth.models import User

from .credential_crypto import (
    CredentialEncryptionError,
    decrypt_credentials,
    encryption_key_configured,
)
from .models import (
    APIKey,
    CloudflareAccountSettings,
    EmailSettings,
    KubernetesClusterSettings,
    RegistryCredential,
)
from .permissions import (
    KEY_PERMISSIONS, granted_permissions, permission_grid, permission_map, permission_summary, request_permissions,
)

TABS = {
    "kubernetes": "credentials", "cloudflare": "credentials", "registries": "credentials",
    "email": "credentials",
    "api_keys": "api_keys", "connected_apps": "apps", "users": "users",
}
TAB_LABELS = {
    "kubernetes": "Kubernetes", "cloudflare": "Cloudflare", "registries": "Registries", "email": "Email",
    "api_keys": "API keys", "connected_apps": "Connected apps", "users": "Users",
}


def settings_tabs(request):
    """The tabs of the settings that the signed-in user can use."""
    can = permission_map(request_permissions(request))
    return [tab for tab, sector in TABS.items() if can[sector]["any"]]


def _keys(request, *, app):
    """Someone's API keys, or connected apps, with the permissions they could have."""
    from .grants import grantable_to_key

    held = request_permissions(request)
    if f"{'apps' if app else 'api_keys'}:read" not in held:
        return []
    keys = APIKey.objects.filter(user=request.user, oauth_client__isnull=not app).order_by("-created_at")
    if app:
        keys = keys.filter(revoked_at__isnull=True)
    keys = list(keys.select_related("oauth_client", "created_by"))
    for key in keys:
        key.summary = permission_summary(key.permissions)
        if key.revoked_at is None:
            key.grid = permission_grid(grantable_to_key(key, held), key.permissions)
    return keys


def _users(request):
    from .grants import Actor
    from .user_views import cannot_manage

    held = request_permissions(request)
    if "users:read" not in held:
        return []
    actor = Actor.of(request)
    users = list(User.objects.select_related("access").order_by("-is_active", "username"))
    for user in users:
        granted = granted_permissions(user)
        user.is_self = user.pk == request.user.pk
        user.summary = permission_summary(granted)
        user.locked = cannot_manage(actor, user)
        user.grid = None if user.is_self or user.is_superuser else permission_grid(held, granted)
    return users


def _inviting(request):
    from .email_views import email_settings_summary
    from .grants import Actor
    from .invites import pending_invites

    can = permission_map(request_permissions(request))["users"]
    return {
        "invites": pending_invites(Actor.of(request)) if can["read"] or can["create"] else [],
        "invites_ready": email_settings_summary()["credentials_configured"],
    }


def linked_api_context(active_tab, request, **overrides):
    held = request_permissions(request)
    context = {
        "active_tab": active_tab,
        "tabs": [(tab, TAB_LABELS[tab]) for tab in settings_tabs(request)],
        "registry_logins": RegistryCredential.objects.all() if active_tab == "registries" else [],
        "api_keys": _keys(request, app=False) if active_tab == "api_keys" else [],
        "connected_apps": _keys(request, app=True) if active_tab == "connected_apps" else [],
        "users": _users(request) if active_tab == "users" else [],
        "new_key_grid": permission_grid(KEY_PERMISSIONS & held, overrides.pop("new_key_permissions", ())),
        **(_inviting(request) if active_tab == "users" else {}),
        "new_user_grid": permission_grid(held, overrides.pop("new_user_permissions", ())),
        "notice": request.GET.get("notice", ""),
        "api_server": os.environ.get("KUBERNETES_API_URL", ""),
        "kube_credentials_configured": False,
        "kube_encryption_error": "",
        "cf_account_id": "",
        "cf_credentials_configured": False,
        "cf_encryption_error": "",
        "encryption_key_configured": encryption_key_configured(),
        "kube_error_message": "",
        "kube_success_message": "",
        "cf_error_message": "",
        "cf_success_message": "",
        "email_address": "",
        "email_domain": "",
        "email_credentials_configured": False,
        "email_encryption_error": "",
        "email_error_message": "",
        "email_success_message": "",
    }

    if "credentials:write" not in held:
        context.update(overrides)
        return context

    try:
        kube = KubernetesClusterSettings.objects.filter(pk=1).first()
    except Exception:
        kube = None
    if kube:
        context["api_server"] = kube.api_server or context["api_server"]
        try:
            context["kube_credentials_configured"] = bool(
                decrypt_credentials(kube.encrypted_credentials)
            )
        except CredentialEncryptionError as error:
            context["kube_encryption_error"] = str(error)

    try:
        cloudflare = CloudflareAccountSettings.objects.filter(pk=1).first()
    except Exception:
        cloudflare = None
    if cloudflare:
        context["cf_account_id"] = cloudflare.account_id
        try:
            credentials = decrypt_credentials(cloudflare.encrypted_credentials)
            context["cf_credentials_configured"] = bool(
                credentials.get("api_token")
            )
        except CredentialEncryptionError as error:
            context["cf_encryption_error"] = str(error)

    try:
        email = EmailSettings.objects.filter(pk=1).first()
    except Exception:
        email = None
    if email:
        context["email_address"] = email.email_address
        context["email_domain"] = email.domain
        try:
            context["email_credentials_configured"] = bool(
                decrypt_credentials(email.encrypted_credentials).get("api_key")
            )
        except CredentialEncryptionError as error:
            context["email_encryption_error"] = str(error)

    context.update(overrides)
    return context
