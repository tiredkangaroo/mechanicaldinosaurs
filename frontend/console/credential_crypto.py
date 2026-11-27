import json
import os
from base64 import urlsafe_b64encode
from hashlib import sha256

class CredentialEncryptionError(Exception):
    pass


def encryption_key_configured():
    return bool(os.environ.get("CONSOLE_CREDENTIALS_ENCRYPTION_KEY", "").strip())


def _fernet():
    try:
        from cryptography.fernet import Fernet
    except ModuleNotFoundError as error:
        raise CredentialEncryptionError(
            "The cryptography package is missing. Install frontend/requirements.txt "
            "with the same Python interpreter that runs the console."
        ) from error

    key = os.environ.get("CONSOLE_CREDENTIALS_ENCRYPTION_KEY", "").strip()
    if not key:
        raise CredentialEncryptionError(
            "CONSOLE_CREDENTIALS_ENCRYPTION_KEY is not configured."
        )

    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        # Also accept a passphrase, deriving a Fernet key from this dedicated
        # environment secret. This keeps encryption independent of SECRET_KEY.
        derived_key = urlsafe_b64encode(sha256(key.encode("utf-8")).digest())
        return Fernet(derived_key)


def encrypt_credentials(credentials):
    payload = json.dumps(credentials, separators=(",", ":")).encode("utf-8")
    return _fernet().encrypt(payload).decode("ascii")


def decrypt_credentials(encrypted_credentials):
    if not encrypted_credentials:
        return {}
    try:
        from cryptography.fernet import InvalidToken
    except ModuleNotFoundError as error:
        raise CredentialEncryptionError(
            "The cryptography package is missing. Install frontend/requirements.txt "
            "with the same Python interpreter that runs the console."
        ) from error
    try:
        payload = _fernet().decrypt(encrypted_credentials.encode("ascii"))
        credentials = json.loads(payload.decode("utf-8"))
    except (InvalidToken, UnicodeEncodeError, ValueError) as error:
        raise CredentialEncryptionError(
            "Saved credentials cannot be decrypted. Verify the "
            "CONSOLE_CREDENTIALS_ENCRYPTION_KEY used by this application."
        ) from error
    if not isinstance(credentials, dict):
        raise CredentialEncryptionError("Saved Kubernetes credentials are invalid.")
    return credentials
