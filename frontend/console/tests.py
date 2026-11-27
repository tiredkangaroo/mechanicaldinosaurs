from unittest.mock import patch
from types import SimpleNamespace
import os

from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import (
    CloudflareAccountSettings,
    Deployment,
    KubernetesClusterSettings,
    Machine,
)
from .deployment_sync import sync_deployment_records
from .credential_crypto import decrypt_credentials
from . import k3


class DeleteDeploymentTests(TestCase):
    @patch("console.k3_views.k3.configure")
    @patch(
        "console.k3_views.k3.kube_core_api.list_namespaced_service",
        return_value=SimpleNamespace(items=[]),
    )
    @patch("console.k3_views.k3.kube_app_api.read_namespaced_deployment")
    @patch("console.k3_views.k3.kube_app_api.delete_namespaced_deployment")
    def test_delete_removes_deployment_record(
        self,
        delete_namespaced_deployment,
        read_namespaced_deployment,
        list_namespaced_service,
        configure,
    ):
        Deployment.objects.create(
            name="example-deployment",
            replicas_desired=1,
            service_name=None,
        )
        read_namespaced_deployment.return_value = SimpleNamespace(
            metadata=SimpleNamespace(namespace="default"),
            spec=SimpleNamespace(
                template=SimpleNamespace(metadata=SimpleNamespace(labels={}))
            ),
        )

        response = self.client.get(
            reverse(
                "delete_deployment",
                kwargs={"namespace": "default", "deployment_name": "example-deployment"},
            )
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Deployment.objects.filter(name="example-deployment").exists())
        delete_namespaced_deployment.assert_called_once_with(
            name="example-deployment", namespace="default"
        )


class DeploymentSyncTests(TestCase):
    def test_sync_discovers_services_by_selector_and_keeps_saved_replicas_when_stopped(self):
        def deployment(name, namespace, replicas, labels):
            return SimpleNamespace(
                metadata=SimpleNamespace(name=name, namespace=namespace),
                spec=SimpleNamespace(
                    replicas=replicas,
                    template=SimpleNamespace(
                        metadata=SimpleNamespace(labels=labels)
                    ),
                ),
            )

        service = SimpleNamespace(
            metadata=SimpleNamespace(name="api", namespace="production"),
            spec=SimpleNamespace(selector={"app": "api"}),
        )
        active = deployment("api", "production", 3, {"app": "api"})
        stopped = deployment("worker", "production", 0, {"app": "worker"})

        sync_deployment_records([active, stopped], [service])

        active_record = Deployment.objects.get(name="api", namespace="production")
        stopped_record = Deployment.objects.get(name="worker", namespace="production")
        self.assertEqual(active_record.service_name, "api")
        self.assertEqual(active_record.replicas_desired, 3)
        self.assertIsNone(stopped_record.service_name)
        self.assertEqual(stopped_record.replicas_desired, 1)
        self.assertEqual(str(active_record), "api in production")

        stopped_record.replicas_desired = 4
        stopped_record.save()
        sync_deployment_records(
            [deployment("worker", "production", 0, {"app": "worker"})], []
        )
        stopped_record.refresh_from_db()
        self.assertEqual(stopped_record.replicas_desired, 4)
        self.assertFalse(Deployment.objects.filter(name="api").exists())


class AsyncConsolePageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="async-console-user",
            password="test-password",
        )
        self.client.force_login(self.user)

    @patch("console.views.k3.configure")
    @patch("console.views.requests.get")
    def test_dashboard_shell_does_not_wait_for_machine_or_kubernetes_apis(
        self, machine_request, configure_kubernetes
    ):
        Machine.objects.create(
            name="slow-machine",
            hostport="slow.example.net:8000",
            secret_key="test-secret",
        )

        response = self.client.get(reverse("index"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-fragment="vms"')
        self.assertContains(response, "Loading deployments")
        machine_request.assert_not_called()
        configure_kubernetes.assert_not_called()

    @patch("console.machine_views.requests.get")
    def test_machine_detail_shell_does_not_wait_for_machine_apis(self, machine_request):
        machine = Machine.objects.create(
            name="slow-machine",
            hostport="slow.example.net:8000",
            secret_key="test-secret",
        )

        response = self.client.get(
            reverse("machine_detail", kwargs={"machine_name": machine.name})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-fragment="info"')
        self.assertContains(response, "Loading system information")
        machine_request.assert_not_called()

    @patch("console.machine_views.get_cloudflare_credentials", return_value={})
    @patch("console.machine_views.requests.get")
    def test_machine_data_endpoint_renders_machine_fragments(
        self, machine_request, cloudflare_credentials
    ):
        machine = Machine.objects.create(
            name="test-machine",
            hostport="machine.example.net:8000",
            secret_key="test-secret",
        )

        class FakeResponse:
            status_code = 200

            def __init__(self, payload=None, status_code=200):
                self.payload = payload or {}
                self.status_code = status_code

            def json(self):
                return self.payload

            def raise_for_status(self):
                return None

        def get_machine_data(url, **kwargs):
            if url.endswith("/api/info"):
                return FakeResponse({
                    "cpu": "Example CPU",
                    "cpu_num": 4,
                    "cpu_usage": 10,
                    "cpu_temp": 42,
                    "os": "Linux",
                    "uptime": 60,
                    "memory_used": 1024,
                    "memory": 2048,
                    "storage_used": 1024,
                    "storage_capacity": 2048,
                })
            return FakeResponse(status_code=503)

        machine_request.side_effect = get_machine_data
        response = self.client.get(
            reverse(
                "machine_detail_data",
                kwargs={"machine_name": machine.name},
            )
        )

        self.assertEqual(response.status_code, 200)
        fragments = response.json()
        self.assertIn("Example CPU", fragments["info"])
        self.assertIn("Virtualization is not available", fragments["vms"])
        self.assertIn("No active shell sessions", fragments["sessions"])
        self.assertIn("Cloudflare is not configured", fragments["account_tunnels"])

    @patch("console.tunnels_views.k3.configure")
    @patch("console.tunnels_views.requests.get")
    def test_network_shell_shows_skeleton_without_loading_network_data(
        self, network_request, configure_kubernetes
    ):
        response = self.client.get(reverse("tunnels"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-cache="off"')
        self.assertContains(response, "Loading network routes")
        network_request.assert_not_called()
        configure_kubernetes.assert_not_called()

    @patch("console.tunnels_views.k3.configure")
    @patch("console.tunnels_views.requests.get")
    @patch("console.tunnels_views.get_cloudflare_credentials", return_value={})
    def test_network_data_endpoint_returns_cloudflare_setup_fragment(
        self, cloudflare_credentials, network_request, configure_kubernetes
    ):
        response = self.client.get(reverse("tunnels_data"))

        self.assertEqual(response.status_code, 200)
        self.assertIn("Connect Cloudflare", response.json()["content"])
        network_request.assert_not_called()
        configure_kubernetes.assert_not_called()

    @patch("console.views.k3.configure")
    @patch(
        "console.views.k3.kube_core_api.list_service_for_all_namespaces",
        return_value=SimpleNamespace(items=[]),
    )
    @patch(
        "console.views.k3.kube_app_api.list_deployment_for_all_namespaces",
        return_value=SimpleNamespace(items=[]),
    )
    def test_overview_data_endpoint_returns_rendered_fragments(
        self, list_deployments, list_services, configure_kubernetes
    ):
        response = self.client.get(reverse("index_data"))

        self.assertEqual(response.status_code, 200)
        self.assertIn("machines", response.json())
        self.assertIn("vms", response.json())
        self.assertIn("deployments", response.json())
        self.assertContains(response, "No machines yet")
        self.assertEqual(response["Cache-Control"].split(",")[0], "max-age=0")


class KubernetesSettingsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="cluster-admin",
            password="test-password",
            is_staff=True,
        )
        self.client.force_login(self.user)

    @patch("console.kubernetes_views.k3.configure")
    def test_settings_save_encrypts_credentials_and_does_not_render_them(self, configure):
        key = Fernet.generate_key().decode("ascii")
        with patch.dict(os.environ, {"CONSOLE_CREDENTIALS_ENCRYPTION_KEY": key}):
            response = self.client.post(
                reverse("kubernetes_settings"),
                {
                    "action": "save",
                    "api_server": "https://pineapple.example.net:6443",
                    "token": "sensitive-cluster-token",
                    "ca_cert": "-----BEGIN CERTIFICATE-----\nexample",
                },
            )
            saved = KubernetesClusterSettings.objects.get(pk=1)

            self.assertEqual(response.status_code, 200)
            self.assertNotIn("sensitive-cluster-token", saved.encrypted_credentials)
            self.assertEqual(
                decrypt_credentials(saved.encrypted_credentials),
                {
                    "token": "sensitive-cluster-token",
                    "ca_cert": "-----BEGIN CERTIFICATE-----\nexample",
                },
            )
            self.assertNotContains(response, "sensitive-cluster-token")
            configure.assert_called_once_with(force=True)

    @patch("console.kubernetes_views.k3.test_connection", return_value=2)
    def test_connection_test_does_not_save_credentials(self, test_connection):
        response = self.client.post(
            reverse("kubernetes_settings"),
            {
                "action": "test",
                "api_server": "https://pineapple.example.net:6443",
                "token": "temporary-token",
            },
        )

        self.assertContains(response, "Found 2 Kubernetes deployments.")
        self.assertFalse(KubernetesClusterSettings.objects.exists())
        test_connection.assert_called_once_with(
            "https://pineapple.example.net:6443",
            {"token": "temporary-token"},
        )

    def test_bearer_token_is_sent_with_scheme_using_kubernetes_client_v36(self):
        core_api, _ = k3._client_pair(
            "https://pineapple.example.net:6443",
            {"token": "test-token"},
        )

        auth_settings = core_api.api_client.configuration.auth_settings()
        self.assertEqual(
            auth_settings["BearerToken"]["value"],
            "Bearer test-token",
        )


class CloudflareSettingsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="cloudflare-admin",
            password="test-password",
            is_staff=True,
        )
        self.client.force_login(self.user)

    def test_settings_save_encrypts_token_and_never_renders_it(self):
        key = Fernet.generate_key().decode("ascii")
        token = "sensitive-cloudflare-token"
        with patch.dict(os.environ, {"CONSOLE_CREDENTIALS_ENCRYPTION_KEY": key}):
            response = self.client.post(
                reverse("cloudflare_settings"),
                {
                    "action": "save",
                    "account_id": "abc123",
                    "api_token": token,
                },
            )
            saved = CloudflareAccountSettings.objects.get(pk=1)

            self.assertEqual(response.status_code, 200)
            self.assertNotIn(token, saved.encrypted_credentials)
            self.assertEqual(
                decrypt_credentials(saved.encrypted_credentials),
                {"api_token": token},
            )
            self.assertNotContains(response, token)

    @patch(
        "console.cloudflare_views.requests.get",
        return_value=SimpleNamespace(
            ok=True,
            json=lambda: {"success": True, "result": [{"id": "tunnel-1"}]},
        ),
    )
    def test_connection_test_does_not_save_credentials(self, get):
        response = self.client.post(
            reverse("cloudflare_settings"),
            {
                "action": "test",
                "account_id": "abc123",
                "api_token": "temporary-token",
            },
        )

        self.assertContains(response, "Found 1 tunnels.")
        self.assertFalse(CloudflareAccountSettings.objects.exists())
        get.assert_called_once()


class LinkedAPIsPageTests(TestCase):
    def test_linked_apis_page_shows_both_integrations(self):
        user = User.objects.create_user(
            username="integrations-admin",
            password="test-password",
            is_staff=True,
        )
        self.client.force_login(user)

        response = self.client.get(reverse("linked_apis"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-api-tab="kubernetes"')
        self.assertContains(response, 'data-api-tab="cloudflare"')


class DownloadISOPresetTests(TestCase):
    def setUp(self):
        self.client.force_login(
            User.objects.create_user(username="vm-user", password="test-password")
        )
        Machine.objects.create(
            name="test-machine",
            hostport="localhost:8080",
            secret_key="test-secret",
        )

    def test_download_page_renders_frontend_managed_iso_presets(self):
        response = self.client.get(
            reverse("download_iso", kwargs={"machine_name": "test-machine"})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ubuntu 24.04.3 LTS · Desktop · x86_64")
        self.assertContains(response, "Debian 13.2 · Net install · x86_64")
        self.assertContains(response, "Pop!_OS 26.04 · Generic · x86_64")
        self.assertContains(response, "Manjaro 26.1.3 · KDE minimal · x86_64")
        self.assertContains(response, "Kali Linux 2026.3 · Installer · x86_64")
        self.assertContains(response, "Fedora Workstation 45 · x86_64")
        self.assertContains(response, "Gentoo · Minimal install · x86_64")
        self.assertContains(response, "OpenBSD 8.0 · Full installer · x86_64")
        self.assertContains(response, "NetBSD 11.1 · Installer · x86_64")
        self.assertContains(response, "TurnKey PostgreSQL 19.0.5 appliance · x86_64")
        self.assertContains(response, "Rocky Linux 9.6 · Minimal · x86_64")
        self.assertContains(response, "Arch Linux · Latest · x86_64")
