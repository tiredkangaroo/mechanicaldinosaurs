import requests

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.shortcuts import render

from . import audit
from .cloudflare_credentials import get_cloudflare_credentials
from .ops import OperationError
from .credential_crypto import (
    CredentialEncryptionError,
    encrypt_credentials,
)
from .linked_api_context import linked_api_context
from .models import CloudflareAccountSettings


def _saved_settings():
    try:
        return CloudflareAccountSettings.objects.filter(pk=1).first()
    except Exception:
        return None


def _truthy(value):
    return value in (True, "on", "true", "1", 1)


def _text(data, key):
    value = data.get(key)
    return "" if value is None else str(value).strip()


def cloudflare_settings_summary():
    """Non-secret view of the saved Cloudflare account."""
    record = _saved_settings()
    summary = {
        "account_id": record.account_id if record else "",
        "credentials_configured": False,
        "error": "",
    }
    try:
        summary["credentials_configured"] = bool(get_cloudflare_credentials().get("api_token"))
    except CredentialEncryptionError as error:
        summary["error"] = str(error)
    return summary


def apply_cloudflare_settings(data, test=False):
    """Save (or just test) the Cloudflare account ID and API token.

    ``data``: account_id, optional api_token (blank keeps the saved one) and
    clear_saved_credentials. Returns a success message; raises OperationError.
    """
    try:
        saved_credentials = get_cloudflare_credentials()
        unreadable = None
    except CredentialEncryptionError as error:
        saved_credentials, unreadable = {}, str(error)

    account_id = _text(data, "account_id")
    clear_saved_credentials = _truthy(data.get("clear_saved_credentials"))
    if not account_id:
        raise OperationError("Enter a Cloudflare account ID.")
    if unreadable and not clear_saved_credentials:
        # Do not overwrite an unreadable token with an empty value.
        raise OperationError(unreadable, status=409)

    credentials = {} if clear_saved_credentials else dict(saved_credentials)
    credentials.pop("account_id", None)
    token = _text(data, "api_token")
    if token:
        credentials["api_token"] = token

    if test:
        if not credentials.get("api_token"):
            raise OperationError("Enter an API token to test the connection.")
        try:
            response = requests.get(
                f"https://api.cloudflare.com/client/v4/accounts/{account_id}/cfd_tunnel",
                headers={
                    "Authorization": f"Bearer {credentials['api_token']}",
                    "Content-Type": "application/json",
                },
                timeout=settings.DEFAULT_TIMEOUT,
            )
            data = response.json()
        except Exception as error:
            raise OperationError(
                f"Cloudflare connection test failed: {type(error).__name__}: {error}",
                status=502,
            )
        if response.ok and data.get("success"):
            return f"Cloudflare connection succeeded. Found {len(data.get('result', []))} tunnels."
        errors = data.get("errors", [])
        message = errors[0].get("message") if errors else response.reason
        raise OperationError(f"Cloudflare connection failed: {message}", status=502)

    try:
        encrypted = encrypt_credentials(credentials) if credentials else ""
        CloudflareAccountSettings.objects.update_or_create(
            pk=1,
            defaults={"account_id": account_id, "encrypted_credentials": encrypted},
        )
    except CredentialEncryptionError as error:
        raise OperationError(str(error), status=409)
    except Exception as error:
        raise OperationError(f"Could not save settings: {error}", status=500)
    return "Cloudflare settings saved."


@login_required
def cloudflare_settings(request):
    summary = cloudflare_settings_summary()
    account_id = summary["account_id"]
    error_message = summary["error"]
    success_message = ""

    if request.method == "POST":
        account_id = request.POST.get("account_id", "").strip()
        test = request.POST.get("action", "save") == "test"
        try:
            success_message = apply_cloudflare_settings(request.POST, test=test)
            error_message = ""
        except OperationError as error:
            error_message = error.message
            audit.annotate(request, error=error.message)

    return render(
        request,
        "linked_apis.html",
        linked_api_context(
            "cloudflare",
            user=request.user,
            cf_account_id=account_id,
            cf_error_message=error_message or "",
            cf_success_message=success_message or "",
        ),
    )
