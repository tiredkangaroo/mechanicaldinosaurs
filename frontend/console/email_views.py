import re

import requests
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.shortcuts import render

from . import audit
from .ops import OperationError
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


DOMAIN_PATTERN = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*"
)
LOCAL_PART_PATTERN = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+")


def _truthy(value):
    return value in (True, "on", "true", "1", 1)


def _text(data, key):
    value = data.get(key)
    return "" if value is None else str(value).strip()


def email_settings_summary():
    """Non-secret view of the saved Resend sender settings."""
    record = _saved_settings()
    summary = {
        "email_address": record.email_address if record else "",
        "domain": record.domain if record else "",
        "credentials_configured": False,
        "error": "",
    }
    if record:
        try:
            summary["credentials_configured"] = bool(
                decrypt_credentials(record.encrypted_credentials).get("api_key")
            )
        except CredentialEncryptionError as error:
            summary["error"] = str(error)
    return summary


def _send(api_key, message, what):
    try:
        response = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=message,
            timeout=settings.DEFAULT_TIMEOUT,
        )
    except requests.RequestException as error:
        raise OperationError(f"Could not send the {what}: {type(error).__name__}: {error}", status=502)
    if not response.ok:
        try:
            detail = response.json().get("message")
        except (ValueError, AttributeError):
            detail = ""
        raise OperationError(f"Resend rejected the {what}: {detail or response.reason}", status=502)


def send_email(to, subject, text, html, what="email"):
    """Send an email with the saved settings, or raise OperationError."""
    record = _saved_settings()
    try:
        api_key = decrypt_credentials(record.encrypted_credentials).get("api_key") if record else None
    except CredentialEncryptionError as error:
        raise OperationError(str(error), status=409)
    if not api_key:
        raise OperationError("Email isn't set up yet. Set it up in the settings under Email first.", status=409)
    _send(api_key, {
        "from": f"Mechanical Dinosaurs <{record.email_address}>",
        "to": [to], "subject": subject, "text": text, "html": html,
    }, what)


def apply_email_settings(data, test=False):
    """Save the Resend sender settings, or send a test email with them.

    ``data``: email_address (or a bare local part), domain, optional api_key
    (blank keeps the saved key), clear_saved_credentials, and test_email when
    testing. Returns ``(message, email_address)``; raises OperationError.
    """
    record = _saved_settings()
    credentials = {}
    unreadable = ""
    try:
        if record:
            credentials = decrypt_credentials(record.encrypted_credentials)
    except CredentialEncryptionError as error:
        unreadable = str(error)

    api_key = _text(data, "api_key")
    email_address = _text(data, "email_address")
    domain = _text(data, "domain").lower().rstrip(".")
    clear_saved_credentials = _truthy(data.get("clear_saved_credentials"))

    if not domain or not DOMAIN_PATTERN.fullmatch(domain):
        raise OperationError("Enter a valid sending domain.")
    # A new key can be tested (and the saved one cleared) even if the saved
    # key cannot be decrypted; otherwise never overwrite an unreadable secret.
    if unreadable and not ((clear_saved_credentials and not test) or (test and api_key)):
        raise OperationError(unreadable, status=409)

    if "@" not in email_address and LOCAL_PART_PATTERN.fullmatch(email_address):
        email_address = f"{email_address}@{domain}"
    try:
        validate_email(email_address)
    except ValidationError:
        raise OperationError("Enter a valid sender email address.")
    if email_address.rsplit("@", 1)[1].lower() != domain:
        raise OperationError("The sender email address must use the configured sending domain.")

    if test:
        recipient = _text(data, "test_email")
        try:
            validate_email(recipient)
        except ValidationError:
            raise OperationError("Enter a valid recipient email address for the test.")
        test_api_key = api_key or credentials.get("api_key", "")
        if not test_api_key:
            raise OperationError("Enter a Resend API key or save one before testing.")
        _send(test_api_key, {
            "from": f"Infrastructure Automation Engine <{email_address}>",
            "to": [recipient],
            "subject": "Test email from Mechanical Dinosaurs",
            "text": "Your email settings are working.",
        }, "test email")
        return f"Test email sent to {recipient}.", email_address

    updated_credentials = {} if clear_saved_credentials else dict(credentials)
    if api_key:
        updated_credentials["api_key"] = api_key
    try:
        encrypted = encrypt_credentials(updated_credentials) if updated_credentials else ""
        EmailSettings.objects.update_or_create(
            pk=1,
            defaults={
                "email_address": email_address,
                "domain": domain,
                "encrypted_credentials": encrypted,
            },
        )
    except CredentialEncryptionError as error:
        raise OperationError(str(error), status=409)
    except Exception as error:
        raise OperationError(f"Could not save settings: {error}", status=500)
    return "Email settings saved.", email_address


@login_required
def email_settings(request):
    summary = email_settings_summary()
    email_address = summary["email_address"]
    domain = summary["domain"]
    credentials_configured = summary["credentials_configured"]
    error_message = summary["error"]
    success_message = ""
    test_email = ""
    test_requested = False

    if request.method == "POST":
        test_requested = request.POST.get("action", "save") == "test"
        test_email = request.POST.get("test_email", "").strip()
        email_address = request.POST.get("email_address", "").strip()
        domain = request.POST.get("domain", "").strip().lower().rstrip(".")
        try:
            success_message, email_address = apply_email_settings(request.POST, test=test_requested)
            error_message = ""
            if not test_requested:
                credentials_configured = email_settings_summary()["credentials_configured"]
        except OperationError as error:
            error_message = error.message
            audit.annotate(request, error=error.message)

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
            request,
            email_address=email_address,
            email_domain=domain,
            test_email=test_email,
            email_test_requested=test_requested and bool(error_message),
            email_test_error_message=error_message if test_requested else "",
            email_credentials_configured=credentials_configured,
            email_encryption_error=encryption_error,
            email_error_message="" if encryption_error else error_message,
            email_success_message=success_message,
        ),
    )
