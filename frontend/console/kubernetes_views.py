import os

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from kubernetes.client.rest import ApiException

from . import audit, k3
from .ops import OperationError
from .credential_crypto import (
    CredentialEncryptionError,
    decrypt_credentials,
    encrypt_credentials,
)
from .models import KubernetesClusterSettings
from .linked_api_context import linked_api_context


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


def _truthy(value):
    return value in (True, "on", "true", "1", 1)


def _text(data, key):
    value = data.get(key)
    return "" if value is None else str(value).strip()


def kubernetes_settings_summary():
    """Non-secret view of the saved Kubernetes connection."""
    record = _saved_settings()
    summary = {
        "api_server": record.api_server if record else os.environ.get("KUBERNETES_API_URL", ""),
        "credentials_configured": False,
        "error": "",
    }
    try:
        summary["credentials_configured"] = bool(_current_credentials(record))
    except CredentialEncryptionError as error:
        summary["error"] = str(error)
    return summary


def apply_kubernetes_settings(data, test=False):
    """Save (or just test) the Kubernetes API URL and credentials.

    ``data``: api_server, optional token / ca_cert / client_cert / client_key
    (blank keeps the saved value) and clear_saved_credentials. Returns a
    success message; raises OperationError.
    """
    record = _saved_settings()
    try:
        saved_credentials = _current_credentials(record)
        unreadable = None
    except CredentialEncryptionError as error:
        saved_credentials, unreadable = {}, str(error)

    clear_saved_credentials = _truthy(data.get("clear_saved_credentials"))
    api_server = _text(data, "api_server")
    if not api_server.startswith("https://"):
        raise OperationError("Enter an HTTPS Kubernetes API URL, including port 6443.")
    if unreadable and not clear_saved_credentials:
        # Don't overwrite credentials that cannot be decrypted with the
        # currently configured application key.
        raise OperationError(unreadable, status=409)

    credentials = {} if clear_saved_credentials else dict(saved_credentials)
    for field in SECRET_FIELDS:
        value = _text(data, field)
        if value:
            credentials[field] = value

    if bool(credentials.get("client_cert")) != bool(credentials.get("client_key")):
        raise OperationError("Provide both a client certificate and its matching private key.")

    if test:
        try:
            deployment_count = k3.test_connection(
                api_server, {**k3.environment_credentials(), **credentials}
            )
        except ApiException as error:
            if error.status == 401:
                message = (
                    "The Kubernetes API rejected this token (401). Paste the "
                    "raw token without a 'Bearer ' prefix, confirm its Secret "
                    "has a populated data.token, and make sure the API URL is "
                    "for the same cluster that issued it. Saved UI credentials "
                    "take precedence over environment credentials."
                )
            elif error.status == 403:
                message = (
                    "The token was accepted, but Kubernetes denied access "
                    "(403). Apply/check the console ServiceAccount RBAC rules."
                )
            else:
                message = f"Kubernetes returned HTTP {error.status}: {error.reason}"
            raise OperationError(message, status=502)
        except Exception as error:
            raise OperationError(
                f"Kubernetes connection test failed: {type(error).__name__}: {error}",
                status=502,
            )
        return f"Connection succeeded. Found {deployment_count} Kubernetes deployments."

    try:
        encrypted = encrypt_credentials(credentials) if credentials else ""
        KubernetesClusterSettings.objects.update_or_create(
            pk=1,
            defaults={"api_server": api_server, "encrypted_credentials": encrypted},
        )
        k3.configure(force=True)
    except CredentialEncryptionError as error:
        raise OperationError(str(error), status=409)
    except Exception as error:
        raise OperationError(f"Could not save settings: {error}", status=500)
    return "Kubernetes connection settings saved."


@login_required
def kubernetes_settings(request):
    summary = kubernetes_settings_summary()
    api_server = summary["api_server"]
    error_message = summary["error"]
    success_message = ""

    if request.method == "POST":
        api_server = request.POST.get("api_server", "").strip()
        test = request.POST.get("action", "save") == "test"
        try:
            success_message = apply_kubernetes_settings(request.POST, test=test)
            error_message = ""
        except OperationError as error:
            error_message = error.message
            audit.annotate(request, error=error.message)

    return render(
        request,
        "linked_apis.html",
        linked_api_context(
            "kubernetes",
            user=request.user,
            api_server=api_server,
            kube_error_message=error_message or "",
            kube_success_message=success_message or "",
        ),
    )
