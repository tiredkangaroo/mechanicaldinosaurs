import re

import requests
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.shortcuts import render

from .credential_crypto import (
    CredentialEncryptionError,
    decrypt_credentials,
    encrypt_credentials,
)
from .linked_api_context import linked_api_context
from .models import EmailSettings


def _saved_settings():
    try:
        return EmailSettings.objects.filter(pk=1).first()
    except Exception:
        return None


@login_required
def email_settings(request):
    record = _saved_settings()
    credentials = {}
    error_message = ""
    success_message = ""
    try:
        if record:
            credentials = decrypt_credentials(record.encrypted_credentials)
    except CredentialEncryptionError as error:
        error_message = str(error)

    email_address = record.email_address if record else ""
    domain = record.domain if record else ""
    test_email = ""
    test_requested = False

    if request.method == "POST":
        action = request.POST.get("action", "save")
        test_requested = action == "test"
        test_email = request.POST.get("test_email", "").strip()
        api_key = request.POST.get("api_key", "").strip()
        email_address = request.POST.get("email_address", "").strip()
        domain = request.POST.get("domain", "").strip().lower().rstrip(".")
        clear_saved_credentials = request.POST.get("clear_saved_credentials") == "on"
        if clear_saved_credentials and action != "test":
            error_message = ""
        elif action == "test" and api_key:
            # A new key can be tested even if the saved key cannot be
            # decrypted. Testing must not overwrite that saved value.
            error_message = ""

        if not domain or not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*",
            domain,
        ):
            error_message = "Enter a valid sending domain."
        elif error_message and not clear_saved_credentials:
            # Do not overwrite a secret that cannot be decrypted with the
            # currently configured application key.
            if action != "test" or not api_key:
                pass
            else:
                error_message = ""

        if not error_message and ("@" not in email_address and re.fullmatch(
            r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+", email_address
        )):
            email_address = f"{email_address}@{domain}"

        if not error_message:
            try:
                validate_email(email_address)
                if email_address.rsplit("@", 1)[1].lower() != domain:
                    error_message = (
                        "The sender email address must use the configured sending domain."
                    )
            except ValidationError:
                error_message = "Enter a valid sender email address."

        if not error_message and action == "test":
            recipient = test_email
            try:
                validate_email(recipient)
            except ValidationError:
                error_message = "Enter a valid recipient email address for the test."

            test_api_key = api_key or credentials.get("api_key", "")
            if not error_message and not test_api_key:
                error_message = "Enter a Resend API key or save one before testing."

            if not error_message:
                try:
                    response = requests.post(
                        "https://api.resend.com/emails",
                        headers={
                            "Authorization": f"Bearer {test_api_key}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "from": f"Infrastructure Automation Engine <{email_address}>",
                            "to": [recipient],
                            "subject": "Test email from Mechanical Dinosaurs",
                            "text": "Your email settings are working.",
                        },
                        timeout=settings.DEFAULT_TIMEOUT,
                    )
                    if response.ok:
                        success_message = f"Test email sent to {recipient}."
                    else:
                        try:
                            response_data = response.json()
                        except ValueError:
                            response_data = {}
                        detail = response_data.get("message") or response.reason
                        error_message = f"Resend rejected the test email: {detail}"
                except requests.RequestException as error:
                    error_message = (
                        "Could not send the test email: "
                        f"{type(error).__name__}: {error}"
                    )
        elif not error_message:
            updated_credentials = {} if clear_saved_credentials else dict(credentials)
            if api_key:
                updated_credentials["api_key"] = api_key

            try:
                encrypted = (
                    encrypt_credentials(updated_credentials)
                    if updated_credentials
                    else ""
                )
                EmailSettings.objects.update_or_create(
                    pk=1,
                    defaults={
                        "email_address": email_address,
                        "domain": domain,
                        "encrypted_credentials": encrypted,
                    },
                )
                credentials = updated_credentials
                success_message = "Email settings saved."
            except CredentialEncryptionError as error:
                error_message = str(error)
            except Exception as error:
                error_message = f"Could not save settings: {error}"

    encryption_error = (
        error_message
        if "cannot be decrypted" in error_message.lower()
        else ""
    )
    return render(
        request,
        "linked_apis.html",
        linked_api_context(
            "email",
            user=request.user,
            email_address=email_address,
            email_domain=domain,
            test_email=test_email,
            email_test_requested=test_requested and bool(error_message),
            email_test_error_message=error_message if test_requested else "",
            email_credentials_configured=bool(credentials.get("api_key")),
            email_encryption_error=encryption_error,
            email_error_message="" if encryption_error else error_message,
            email_success_message=success_message,
        ),
    )
