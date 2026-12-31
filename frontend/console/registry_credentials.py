"""The saved registry logins, and which of them an image needs.

``registry_views`` changes them, ``image_inspect`` reads images with them, and
``pull_secrets`` hands them to Kubernetes.
"""

from .credential_crypto import decrypt_credentials
from .models import RegistryCredential

DOCKER_HUB = "docker.io"
DOCKER_HUB_HOSTS = {DOCKER_HUB, "index.docker.io", "registry-1.docker.io"}


def registry_name(host):
    """The host as it is saved: lowercase, and Docker Hub's hosts are all the same."""
    host = host.lower()
    return DOCKER_HUB if host in DOCKER_HUB_HOSTS else host


def login_for(host, repository):
    """The most specific login for a repository, or None."""
    matching = [
        login for login in RegistryCredential.objects.filter(registry=registry_name(host))
        if not login.path or f"{repository}/".startswith(f"{login.path}/")
    ]
    return max(matching, key=lambda login: len(login.path), default=None)


def password_of(login):
    """Raises CredentialEncryptionError if it can't be read."""
    return decrypt_credentials(login.encrypted_credentials).get("password", "")
