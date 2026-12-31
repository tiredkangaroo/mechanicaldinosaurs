"""Gives Kubernetes the saved registry logins, so that nodes can pull private images.

Each namespace that needs them gets one Secret with all of them. Its name is fixed, so the
console's service account doesn't need access to any other (see kubernetes-rbac.yaml). The
kubelet picks the logins that fit an image by itself.
"""

import json
import logging
from base64 import b64encode

from kubernetes import client
from kubernetes.client.rest import ApiException

from . import k3
from .credential_crypto import CredentialEncryptionError
from .image_inspect import ImageUnavailable, parse_reference
from .models import RegistryCredential, RegistryPullSecret
from .ops import OperationError
from .registry_credentials import DOCKER_HUB, login_for, password_of

logger = logging.getLogger(__name__)

SECRET_NAME = "mechanicaldinosaurs-registries"
CONFIG_KEY = ".dockerconfigjson"
DOCKER_HUB_KEY = "https://index.docker.io/v1/"  # what Docker calls it in its config
TIMEOUT = 5


def _b64(text):
    return b64encode(text.encode()).decode("ascii")


def _secret_data():
    auths = {}
    for login in RegistryCredential.objects.all():
        try:
            password = password_of(login)
        except CredentialEncryptionError as error:
            raise OperationError(f"The registry login {login.name} can't be read. {error}", status=409)
        auths[DOCKER_HUB_KEY if login.registry == DOCKER_HUB else login.scope] = {
            "username": login.username, "password": password, "auth": _b64(f"{login.username}:{password}"),
        }
    return {CONFIG_KEY: _b64(json.dumps({"auths": auths}))}


def _failure(namespace, error):
    """Never includes Kubernetes' whole answer, which can repeat what was sent."""
    status = getattr(error, "status", None)
    if status == 403:
        reason = (
            "Kubernetes doesn't let the console save Secrets. Apply frontend/kubernetes-rbac.yaml again "
            "(see KUBERNETES_ACCESS.md)."
        )
    elif status == 404:
        reason = "The namespace doesn't exist."
    elif status:
        reason = f"Kubernetes answered with HTTP {status} ({error.reason})."
    else:
        reason = f"Kubernetes couldn't be reached ({type(error).__name__})."
    return OperationError(f"Could not save the registry logins in the namespace {namespace}. {reason}", status=503)


def _patch(namespace, data):
    k3.kube_core_api.patch_namespaced_secret(
        name=SECRET_NAME, namespace=namespace, body={"data": data},
        _content_type="application/merge-patch+json", _request_timeout=TIMEOUT,
    )


def save_pull_secret(namespace):
    """Create or update a namespace's Secret."""
    data = _secret_data()
    # first, so that it is never there without being known
    RegistryPullSecret.objects.get_or_create(namespace=namespace)
    k3.configure()
    try:
        try:
            _patch(namespace, data)
        except ApiException as error:
            if error.status != 404:
                raise
            try:
                k3.kube_core_api.create_namespaced_secret(
                    namespace=namespace, _request_timeout=TIMEOUT,
                    body=client.V1Secret(
                        metadata=client.V1ObjectMeta(name=SECRET_NAME),
                        type="kubernetes.io/dockerconfigjson", data=data,
                    ),
                )
            except ApiException as conflict:
                if conflict.status != 409:  # created by someone else meanwhile
                    raise
                _patch(namespace, data)
    except Exception as error:
        raise _failure(namespace, error)


def update_pull_secrets():
    """Bring every namespace that has the logins up to date. Returns what went wrong, or ""."""
    namespaces = list(RegistryPullSecret.objects.order_by("namespace"))
    if not namespaces:
        return ""
    try:
        data = _secret_data()
    except OperationError as error:
        return error.message
    k3.configure()
    for record in namespaces:
        try:
            _patch(record.namespace, data)
        except ApiException as error:
            if error.status != 404:
                return _failure(record.namespace, error).message
            record.delete()  # the Secret or its namespace was deleted
        except Exception as error:
            return _failure(record.namespace, error).message
    return ""


def _needs_login(image):
    try:
        host, repository, _ = parse_reference(image)
    except ImageUnavailable:
        return False
    return login_for(host, repository) is not None


def image_pull_secrets(namespace, images, current=(), required=True):
    """What a pod's ``imagePullSecrets`` have to become for its images, or None to leave them.

    Also brings the namespace's Secret up to date. If that fails and ``required`` is false,
    it is only logged: what already runs has to stay manageable.
    """
    if not any(_needs_login(image) for image in images):
        return None
    try:
        save_pull_secret(namespace)
    except OperationError as error:
        if required:
            raise
        logger.warning("%s", error)
        return None
    names = [reference.name for reference in current or ()]
    return None if SECRET_NAME in names else [{"name": name} for name in (*names, SECRET_NAME)]
