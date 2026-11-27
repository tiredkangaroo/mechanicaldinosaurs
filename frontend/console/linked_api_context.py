import os

from .api_key_permissions import API_KEY_PERMISSIONS
from .credential_crypto import (
    CredentialEncryptionError,
    decrypt_credentials,
    encryption_key_configured,
)
from .models import APIKey, CloudflareAccountSettings, KubernetesClusterSettings


def linked_api_context(active_tab="kubernetes", user=None, **overrides):
    context = {
        "active_tab": active_tab,
        "api_keys": APIKey.objects.filter(user=user).order_by("-created_at")
        if user is not None
        else [],
        "available_permissions": API_KEY_PERMISSIONS,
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
    }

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

    context.update(overrides)
    return context
