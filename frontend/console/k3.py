import atexit
import logging
import os
import tempfile
from os import path
from urllib.parse import urlsplit

from django.conf import settings
from kubernetes import client, config

from .credential_crypto import CredentialEncryptionError, decrypt_credentials

logger = logging.getLogger(__name__)

k3_config_path = path.join(settings.BASE_DIR, "k3s-config.yaml")
kube_core_api = None
kube_app_api = None
_configured_key = None
_credential_files = []


def _write_private_file(contents):
    fd, file_path = tempfile.mkstemp(prefix="mechanicaldinosaurs-kube-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(contents)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(file_path)
        except OSError:
            pass
        raise
    _credential_files.append(file_path)
    return file_path


def _cleanup_credential_files():
    for file_path in _credential_files:
        try:
            os.unlink(file_path)
        except OSError:
            pass


atexit.register(_cleanup_credential_files)


def environment_credentials():
    credentials = {}
    token = os.environ.get("KUBERNETES_TOKEN") or os.environ.get(
        "KUBERNETES_BEARER_TOKEN"
    )
    if token:
        credentials["token"] = token

    for field, env_name in (
        ("ca_cert", "KUBERNETES_CA_CERT"),
        ("client_cert", "KUBERNETES_CLIENT_CERT"),
        ("client_key", "KUBERNETES_CLIENT_KEY"),
    ):
        value = os.environ.get(env_name)
        file_path = os.environ.get(f"{env_name}_FILE")
        if value:
            credentials[field] = value
        elif file_path:
            credentials[f"{field}_file"] = file_path
    return credentials


def _client_pair(api_server, credentials):
    if urlsplit(api_server).scheme != "https":
        raise ValueError("The Kubernetes API URL must use HTTPS.")
    configuration = client.Configuration()
    configuration.host = api_server.rstrip("/")
    configuration.verify_ssl = True

    ca_cert = credentials.get("ca_cert")
    ca_cert_file = credentials.get("ca_cert_file")
    if ca_cert:
        configuration.ssl_ca_cert = _write_private_file(ca_cert)
    elif ca_cert_file:
        configuration.ssl_ca_cert = ca_cert_file

    client_cert = credentials.get("client_cert")
    client_key = credentials.get("client_key")
    client_cert_file = credentials.get("client_cert_file")
    client_key_file = credentials.get("client_key_file")
    if client_cert or client_key:
        if not client_cert or not client_key:
            raise ValueError("Both client certificate and client key are required.")
        configuration.cert_file = _write_private_file(client_cert)
        configuration.key_file = _write_private_file(client_key)
    elif client_cert_file or client_key_file:
        if not client_cert_file or not client_key_file:
            raise ValueError("Both client certificate and client key files are required.")
        configuration.cert_file = client_cert_file
        configuration.key_file = client_key_file

    token = credentials.get("token")
    if token:
        # kubernetes-client 36 uses the canonical BearerToken auth key. The
        # old "authorization" alias is recognized, but its prefix is not used
        # by get_api_key_with_prefix in v36, resulting in a rejected raw token.
        configuration.api_key["BearerToken"] = token
        configuration.api_key_prefix["BearerToken"] = "Bearer"

    api_client = client.ApiClient(configuration=configuration)
    return client.CoreV1Api(api_client), client.AppsV1Api(api_client)


def _load_database_settings():
    try:
        from .models import KubernetesClusterSettings

        return KubernetesClusterSettings.objects.filter(pk=1).first()
    except Exception as error:
        # App startup and migration commands must remain usable before this
        # optional settings table has been migrated.
        logger.debug("Kubernetes DB settings unavailable: %s", error)
        return None


def configure(force=False):
    """Refresh Kubernetes clients from DB settings, env, or a kubeconfig file."""
    global kube_core_api, kube_app_api, _configured_key

    database_settings = _load_database_settings()
    env_api_server = os.environ.get("KUBERNETES_API_URL", "").strip()
    env_credentials = environment_credentials()

    if database_settings:
        try:
            db_credentials = decrypt_credentials(
                database_settings.encrypted_credentials
            )
        except CredentialEncryptionError as error:
            logger.error("%s", error)
            db_credentials = {}
        credentials = {**env_credentials, **db_credentials}
        api_server = database_settings.api_server or env_api_server
        cache_key = (
            "database",
            api_server,
            database_settings.encrypted_credentials,
            tuple(sorted(env_credentials.items())),
        )
    elif env_api_server:
        credentials = env_credentials
        api_server = env_api_server
        cache_key = ("environment", api_server, tuple(sorted(credentials.items())))
    else:
        configured_file = os.environ.get("KUBECONFIG_FILE", k3_config_path)
        if path.isfile(configured_file):
            try:
                file_stat = os.stat(configured_file)
                cache_key = ("kubeconfig", configured_file, file_stat.st_mtime_ns)
                if not force and cache_key == _configured_key:
                    return kube_core_api, kube_app_api
                config.load_kube_config(config_file=configured_file)
                kube_core_api = client.CoreV1Api()
                kube_app_api = client.AppsV1Api()
                _configured_key = cache_key
                return kube_core_api, kube_app_api
            except Exception as error:
                logger.error("Unable to load Kubernetes kubeconfig: %s", error)
        api_server = ""
        credentials = {}
        cache_key = ("unconfigured",)

    if not force and cache_key == _configured_key:
        return kube_core_api, kube_app_api

    if api_server:
        try:
            kube_core_api, kube_app_api = _client_pair(api_server, credentials)
            _configured_key = cache_key
            return kube_core_api, kube_app_api
        except Exception as error:
            logger.error("Unable to configure Kubernetes API client: %s", error)

    # Keep local development bootable without Kubernetes credentials. Requests
    # fail with a clear connection error until one of the sources is configured.
    local_config = client.Configuration()
    local_config.host = "http://127.0.0.1:9"
    client.Configuration.set_default(local_config)
    kube_core_api = client.CoreV1Api()
    kube_app_api = client.AppsV1Api()
    _configured_key = cache_key
    return kube_core_api, kube_app_api


def test_connection(api_server, credentials):
    """Verify credentials have the permissions needed by deployment sync."""
    files_before = set(_credential_files)
    try:
        core_api, apps_api = _client_pair(api_server, credentials)
        deployments = apps_api.list_deployment_for_all_namespaces(
            watch=False, _request_timeout=5
        )
        core_api.list_service_for_all_namespaces(watch=False, _request_timeout=5)
        return len(deployments.items)
    finally:
        # Test-created CA/cert/key files are no longer needed after the request.
        for file_path in set(_credential_files) - files_before:
            try:
                os.unlink(file_path)
            except OSError:
                pass
            _credential_files.remove(file_path)


configure()
