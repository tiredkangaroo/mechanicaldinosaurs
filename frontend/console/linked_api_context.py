import os

from .api_key_permissions import PERMISSION_LABELS, permissions_for_user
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
)


def linked_api_context(active_tab="kubernetes", user=None, **overrides):
    context = {
        "active_tab": active_tab,
        "api_keys": APIKey.objects.filter(user=user, oauth_client__isnull=True).order_by("-created_at")
        if user is not None
        else [],
        "connected_apps": APIKey.objects.filter(
            user=user, oauth_client__isnull=False, revoked_at__isnull=True,
        ).select_related("oauth_client").order_by("-created_at")
        if user is not None
        else [],
        "available_permissions": permissions_for_user(user),
        "permission_labels": PERMISSION_LABELS,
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
