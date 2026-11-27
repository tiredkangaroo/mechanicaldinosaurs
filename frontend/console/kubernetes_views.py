import os

from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import render
from kubernetes.client.rest import ApiException

from . import k3
from .credential_crypto import (
    CredentialEncryptionError,
    decrypt_credentials,
    encrypt_credentials,
)
from .models import KubernetesClusterSettings


SECRET_FIELDS = ("token", "ca_cert", "client_cert", "client_key")


def _saved_settings():
    try:
        return KubernetesClusterSettings.objects.filter(pk=1).first()
    except Exception:
        # The settings screen should explain an unavailable table/key rather
        # than taking down the rest of the console before migrations are run.
        return None


def _current_credentials(record):
    if not record:
        return {}
    return decrypt_credentials(record.encrypted_credentials)


@staff_member_required
def kubernetes_settings(request):
    record = _saved_settings()
    saved_credentials = {}
    error_message = None
    success_message = None
    try:
        saved_credentials = _current_credentials(record)
    except CredentialEncryptionError as error:
        error_message = str(error)

    api_server = (
        record.api_server
        if record
        else os.environ.get("KUBERNETES_API_URL", "")
    )

    if request.method == "POST":
        action = request.POST.get("action", "save")
        clear_saved_credentials = (
            request.POST.get("clear_saved_credentials") == "on"
        )
        api_server = request.POST.get("api_server", "").strip()
        if not api_server.startswith("https://"):
            error_message = "Enter an HTTPS Kubernetes API URL, including port 6443."
        elif error_message and not clear_saved_credentials:
            # Don't overwrite credentials that cannot be decrypted with the
            # currently configured application key.
            pass
        else:
            error_message = None
            credentials = {} if clear_saved_credentials else dict(saved_credentials)
            for field in SECRET_FIELDS:
                value = request.POST.get(field, "").strip()
                if value:
                    credentials[field] = value

            if bool(credentials.get("client_cert")) != bool(credentials.get("client_key")):
                error_message = "Provide both a client certificate and its matching private key."
            elif action == "test":
                try:
                    test_credentials = {
                        **k3.environment_credentials(),
                        **credentials,
                    }
                    deployment_count = k3.test_connection(
                        api_server, test_credentials
                    )
                    success_message = (
                        "Connection succeeded. "
                        f"Found {deployment_count} Kubernetes deployments."
                    )
                except ApiException as error:
                    if error.status == 401:
                        error_message = (
                            "The Kubernetes API rejected this token (401). Paste the "
                            "raw token without a 'Bearer ' prefix, confirm its Secret "
                            "has a populated data.token, and make sure the API URL is "
                            "for the same cluster that issued it. Saved UI credentials "
                            "take precedence over environment credentials."
                        )
                    elif error.status == 403:
                        error_message = (
                            "The token was accepted, but Kubernetes denied access "
                            "(403). Apply/check the console ServiceAccount RBAC rules."
                        )
                    else:
                        error_message = (
                            f"Kubernetes returned HTTP {error.status}: {error.reason}"
                        )
                except Exception as error:
                    error_message = (
                        "Kubernetes connection test failed: "
                        f"{type(error).__name__}: {error}"
                    )
            else:
                try:
                    encrypted = encrypt_credentials(credentials) if credentials else ""
                    record, _ = KubernetesClusterSettings.objects.update_or_create(
                        pk=1,
                        defaults={
                            "api_server": api_server,
                            "encrypted_credentials": encrypted,
                        },
                    )
                    saved_credentials = credentials
                    k3.configure(force=True)
                    success_message = "Kubernetes connection settings saved."
                except CredentialEncryptionError as error:
                    error_message = str(error)
                except Exception as error:
                    error_message = f"Could not save settings: {error}"

    return render(
        request,
        "kubernetes_settings.html",
        {
            "api_server": api_server,
            "credentials_configured": bool(saved_credentials),
            "encryption_key_configured": bool(
                os.environ.get("KUBERNETES_CREDENTIALS_ENCRYPTION_KEY", "").strip()
            ),
            "error_message": error_message,
            "success_message": success_message,
        },
    )
