from .credential_crypto import decrypt_credentials
from .models import CloudflareAccountSettings


def get_cloudflare_credentials():
    """Return the saved Cloudflare account ID and decrypted API token."""
    try:
        record = CloudflareAccountSettings.objects.filter(pk=1).first()
    except Exception:
        # Before the settings migration is applied, callers can show their
        # normal unconfigured state instead of failing module initialization.
        return {}
    if not record:
        return {}

    credentials = decrypt_credentials(record.encrypted_credentials)
    return {
        "account_id": record.account_id,
        "api_token": credentials.get("api_token", ""),
    }
