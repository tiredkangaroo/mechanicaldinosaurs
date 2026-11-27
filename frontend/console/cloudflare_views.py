import requests

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import render

from .cloudflare_credentials import get_cloudflare_credentials
from .credential_crypto import (
    CredentialEncryptionError,
    encryption_key_configured,
    encrypt_credentials,
)
from .models import CloudflareAccountSettings


def _saved_settings():
    try:
        return CloudflareAccountSettings.objects.filter(pk=1).first()
    except Exception:
        return None


@staff_member_required
def cloudflare_settings(request):
    record = _saved_settings()
    saved_credentials = {}
    error_message = None
    success_message = None

    try:
        saved_credentials = get_cloudflare_credentials()
    except CredentialEncryptionError as error:
        error_message = str(error)

    account_id = record.account_id if record else ""
    if request.method == "POST":
        action = request.POST.get("action", "save")
        account_id = request.POST.get("account_id", "").strip()
        clear_saved_credentials = request.POST.get("clear_saved_credentials") == "on"
        if not account_id:
            error_message = "Enter a Cloudflare account ID."
        elif error_message and not clear_saved_credentials:
            # Do not overwrite an unreadable token with an empty value.
            pass
        else:
            error_message = None
            credentials = {} if clear_saved_credentials else dict(saved_credentials)
            token = request.POST.get("api_token", "").strip()
            if token:
                credentials["api_token"] = token

            if action == "test":
                if not credentials.get("api_token"):
                    error_message = "Enter an API token to test the connection."
                else:
                    try:
                        response = requests.get(
                            "https://api.cloudflare.com/client/v4/accounts/"
                            f"{account_id}/cfd_tunnel",
                            headers={
                                "Authorization": f"Bearer {credentials['api_token']}",
                                "Content-Type": "application/json",
                            },
                            timeout=settings.DEFAULT_TIMEOUT,
                        )
                        data = response.json()
                        if response.ok and data.get("success"):
                            count = len(data.get("result", []))
                            success_message = (
                                f"Cloudflare connection succeeded. Found {count} tunnels."
                            )
                        else:
                            errors = data.get("errors", [])
                            message = errors[0].get("message") if errors else response.reason
                            error_message = f"Cloudflare connection failed: {message}"
                    except Exception as error:
                        error_message = (
                            "Cloudflare connection test failed: "
                            f"{type(error).__name__}: {error}"
                        )
            else:
                try:
                    encrypted = encrypt_credentials(credentials) if credentials else ""
                    CloudflareAccountSettings.objects.update_or_create(
                        pk=1,
                        defaults={
                            "account_id": account_id,
                            "encrypted_credentials": encrypted,
                        },
                    )
                    saved_credentials = {
                        "account_id": account_id,
                        "api_token": credentials.get("api_token", ""),
                    }
                    success_message = "Cloudflare settings saved."
                except CredentialEncryptionError as error:
                    error_message = str(error)
                except Exception as error:
                    error_message = f"Could not save settings: {error}"

    return render(
        request,
        "cloudflare_settings.html",
        {
            "account_id": account_id,
            "credentials_configured": bool(saved_credentials.get("api_token")),
            "encryption_key_configured": encryption_key_configured(),
            "error_message": error_message,
            "success_message": success_message,
        },
    )
