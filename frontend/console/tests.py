from unittest.mock import patch
from types import SimpleNamespace
import os
import base64
import hashlib
import json
from urllib.parse import parse_qsl, urlsplit
import requests

from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from kubernetes import client

from .models import (
    APIKey,
    Automation,
    CloudflareAccountSettings,
    Deployment,
    EmailSettings,
    KubernetesClusterSettings,
    Machine,
    OAuthClient,
    OAuthToken,
)
from .deployment_sync import deployment_status, sync_deployment_records
from .deployment_sync import check_http_health, validate_health_check_url
from .credential_crypto import decrypt_credentials
from .tunnels_views import _route_origin_for_port, public_routes_for_deployment
from .deployment_observability import deployment_resource_snapshot
from .ops import OperationError
from .views import _dashboard_deployments
from . import k3


class DeploymentStatusTests(TestCase):
    def test_reports_stopping_when_replicas_are_being_removed(self):
        self.assertEqual(deployment_status(0, 0, 2), "Stopping")

    def test_reports_stopped_when_no_replicas_remain(self):
        self.assertEqual(deployment_status(0, 0, 0), "Stopped")

    def test_reports_scaling_down_when_current_replicas_exceed_target(self):
        self.assertEqual(deployment_status(2, 0, 3), "Scaling Down")

    def test_reports_scaling_down_until_excess_replicas_are_removed(self):
        self.assertEqual(deployment_status(2, 2, 3), "Scaling Down")

    def test_reports_critical_when_replicas_are_not_ready_without_scale_down(self):
        self.assertEqual(deployment_status(2, 0, 2), "Critical")

    def test_unhealthy_http_check_overrides_normal_replica_status(self):
        self.assertEqual(
            deployment_status(2, 2, 2, health_check_healthy=False),
            "Critical",
        )

    def test_unhealthy_http_check_overrides_scaling_status(self):
        self.assertEqual(
            deployment_status(3, 2, 2, health_check_healthy=False),
            "Critical",
        )

    def test_stopped_deployments_remain_stopped_when_check_fails(self):
        self.assertEqual(
            deployment_status(0, 0, 0, health_check_healthy=False),
            "Stopped",
        )

    def test_http_health_check_accepts_2xx_responses(self):
        response = SimpleNamespace(status_code=204, close=lambda: None)
        with patch("console.deployment_sync.requests.get", return_value=response) as get:
            self.assertTrue(check_http_health("https://app.example/health"))
        get.assert_called_once_with(
            "https://app.example/health",
            timeout=(1, 2),
            allow_redirects=False,
            stream=True,
        )

    def test_http_health_check_rejects_non_2xx_responses(self):
        response = SimpleNamespace(status_code=503, close=lambda: None)
        with patch("console.deployment_sync.requests.get", return_value=response):
            self.assertFalse(check_http_health("https://app.example/health"))

    def test_http_health_check_handles_request_errors_and_disabled_checks(self):
        with patch(
            "console.deployment_sync.requests.get",
            side_effect=requests.RequestException("connection failed"),
        ):
            self.assertFalse(check_http_health("https://app.example/health"))
        self.assertIsNone(check_http_health(""))

    def test_health_check_url_only_allows_http_s_and_no_credentials(self):
        self.assertEqual(
            validate_health_check_url("  https://app.example/health  "),
            "https://app.example/health",
        )
        for url in (
            "file:///etc/passwd",
            "https://user:password@app.example/health",
            "https://app.example/health#fragment",
        ):
            with self.subTest(url=url), self.assertRaises(ValidationError):
                validate_health_check_url(url)


class DeploymentHealthCheckViewTests(TestCase):
    def setUp(self):
        self.client.force_login(
            User.objects.create_user(username="health-admin", password="test-password")
        )

    def test_saves_and_clears_a_deployment_health_check(self):
        url = reverse(
            "update_deployment_health_check",
            kwargs={"namespace": "production", "deployment_name": "api"},
        )
        response = self.client.post(
            url, {"health_check_url": "https://api.example/health"}
        )
        self.assertEqual(response.status_code, 302)
        record = Deployment.objects.get(namespace="production", name="api")
        self.assertEqual(record.health_check_url, "https://api.example/health")

        response = self.client.post(url, {"health_check_url": ""})
        self.assertEqual(response.status_code, 302)
        record.refresh_from_db()
        self.assertEqual(record.health_check_url, "")

    def test_rejects_invalid_health_check_url(self):
        response = self.client.post(
            reverse(
                "update_deployment_health_check",
                kwargs={"namespace": "production", "deployment_name": "api"},
            ),
            {"health_check_url": "file:///etc/passwd"},
        )
        self.assertEqual(response.status_code, 400)

    @patch("console.views.check_http_health", return_value=False)
    @patch("console.views.k3.configure")
    @patch(
        "console.views.k3.kube_core_api.list_service_for_all_namespaces",
        return_value=SimpleNamespace(items=[]),
    )
    @patch("console.views.k3.kube_app_api.list_deployment_for_all_namespaces")
    def test_dashboard_marks_unhealthy_deployment_critical(
        self, deployments_api, services_api, configure, health_check
    ):
        Deployment.objects.create(
            name="api",
            namespace="production",
            replicas_desired=2,
            service_name=None,
            health_check_url="https://api.example/health",
        )
        deployment = SimpleNamespace(
            metadata=SimpleNamespace(
                namespace="production",
                name="api",
                creation_timestamp=None,
            ),
            spec=SimpleNamespace(
                replicas=2,
                template=SimpleNamespace(
                    metadata=SimpleNamespace(labels={"app": "api"}),
                    spec=SimpleNamespace(
                        containers=[SimpleNamespace(image="api:latest")]
                    ),
                ),
            ),
            status=SimpleNamespace(ready_replicas=2, replicas=2),
        )
        deployments_api.return_value = SimpleNamespace(items=[deployment])

        deployments, error = _dashboard_deployments()

        self.assertIsNone(error)
        self.assertEqual(deployments["production"][0]["status"], "Critical")
        health_check.assert_called_once_with("https://api.example/health")


class DeploymentPublicRouteTests(TestCase):
    @patch("console.tunnels_views._network_data_context")
    def test_only_returns_routes_for_the_requested_deployment(self, network_context):
        network_context.return_value = {
            "cloudflare_configured": True,
            "errors": [],
            "machine_exposed_port_services": {
                "k3s": {
                    8080: {
                        "k3_namespace": "production",
                        "k3_deployment_name": "api",
                        "ingress_rule": {"hostname": "api.example.com"},
                        "ingress_type": "https",
                    },
                    9090: {
                        "k3_namespace": "production",
                        "k3_deployment_name": "worker",
                        "ingress_rule": {"hostname": "worker.example.com"},
                        "ingress_type": "https",
                    },
                }
            },
        }

        routes, status = public_routes_for_deployment(
            SimpleNamespace(GET={}), "production", "api"
        )

        self.assertEqual(status, "available")
        self.assertEqual(routes, {
            8080: [{
                "hostname": "api.example.com",
                "type": "https",
                "machine_name": "k3s",
                "path": None,
                "tunnel_id": None,
                "service_url": None,
                "service_port": 8080,
            }]
        })

    @patch("console.tunnels_views._network_data_context")
    def test_unconfigured_cloudflare_is_reported(self, network_context):
        network_context.return_value = {"cloudflare_configured": False}

        routes, status = public_routes_for_deployment(
            SimpleNamespace(GET={}), "production", "api"
        )

        self.assertEqual(routes, {})
        self.assertEqual(status, "not_configured")

    @patch("console.tunnels_views._network_data_context")
    def test_returns_every_public_route_for_the_same_port(self, network_context):
        network_context.return_value = {
            "cloudflare_configured": True,
            "errors": [],
            "machine_exposed_port_services": {
                "k3s": {
                    8080: {
                        "k3_namespace": "production",
                        "k3_deployment_name": "api",
                        "ingress_rules": [
                            {
                                "ingress_rule": {"hostname": "api.example.com"},
                                "ingress_type": "http",
                            },
                            {
                                "ingress_rule": {
                                    "hostname": "api.example.com",
                                    "path": r"^/admin(/.*)?$",
                                },
                                "ingress_type": "https",
                            },
                        ],
                    }
                }
            },
        }

        routes, status = public_routes_for_deployment(
            SimpleNamespace(GET={}), "production", "api"
        )

        self.assertEqual(status, "available")
        self.assertEqual(routes[8080], [
            {
                "hostname": "api.example.com",
                "type": "http",
                "machine_name": "k3s",
                "path": None,
                "tunnel_id": None,
                "service_url": None,
                "service_port": 8080,
            },
            {
                "hostname": "api.example.com",
                "type": "https",
                "machine_name": "k3s",
                "path": r"^/admin(/.*)?$",
                "tunnel_id": None,
                "service_url": None,
                "service_port": 8080,
            },
        ])

    def setUp(self):
        self.client.force_login(
            User.objects.create_user(username="route-admin", password="test-password")
        )
        self.machine = Machine.objects.create(
            name="k3s",
            hostport="k3s.example.net:8080",
            secret_key="machine-secret",
            cf_tunnels=[{"id": "tunnel-1", "name": "production"}],
        )
        self.url = reverse(
            "create_deployment_public_route",
            kwargs={"namespace": "production", "deployment_name": "api"},
        )

    @patch(
        "console.tunnels_views._cloudflare_tunnels_and_zones",
        return_value=(
            {},
            "https://api.cloudflare.com/client/v4",
            [{"id": "tunnel-1", "name": "production"}],
            [{"id": "zone-1", "name": "example.com"}],
        ),
    )
    @patch(
        "console.tunnels_views.get_cloudflare_credentials",
        return_value={"account_id": "account-1", "api_token": "test-token"},
    )
    def test_route_options_only_include_machine_associated_tunnels(
        self, credentials, resources
    ):
        response = self.client.get(
            reverse(
                "deployment_public_route_options",
                kwargs={"namespace": "production", "deployment_name": "api"},
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "machines": [{
                "name": "k3s",
                "tunnels": [{"id": "tunnel-1", "name": "production"}],
            }],
            "zones": [{"id": "zone-1", "name": "example.com"}],
        })

    def test_deployment_origin_uses_the_selected_supported_protocol(self):
        service = SimpleNamespace(
            metadata=SimpleNamespace(name="api-service"),
            spec=SimpleNamespace(
                cluster_ip="10.43.0.10",
                ports=[SimpleNamespace(port=8080, node_port=30080)],
            ),
        )
        with (
            patch("console.tunnels_views.k3.configure"),
            patch(
                "console.tunnels_views.k3.kube_app_api.read_namespaced_deployment",
                return_value=SimpleNamespace(),
            ),
            patch(
                "console.tunnels_views.k3.kube_core_api.list_namespaced_service",
                return_value=SimpleNamespace(items=[service]),
            ),
            patch(
                "console.tunnels_views.service_for_deployment",
                return_value="api-service",
            ),
        ):
            for protocol in ("http", "https", "tcp", "ssh", "rdp", "smb"):
                with self.subTest(protocol=protocol):
                    self.assertEqual(
                        _route_origin_for_port(
                            "production", "api", "8080", protocol
                        ),
                        f"{protocol}://10.43.0.10:8080",
                    )

    @patch(
        "console.tunnels_views._network_data_context",
        return_value={
            "machine_exposed_port_services": {
                "k3s": {
                    8080: {
                        "name": "api",
                        "k3_service_name": None,
                        "k3_namespace": None,
                        "ingress_rules": [],
                    }
                }
            }
        },
    )
    @patch(
        "console.tunnels_views._cloudflare_tunnels_and_zones",
        return_value=(
            {},
            "https://api.cloudflare.com/client/v4",
            [{"id": "tunnel-1", "name": "production"}],
            [{"id": "zone-1", "name": "example.com"}],
        ),
    )
    @patch(
        "console.tunnels_views.get_cloudflare_credentials",
        return_value={"account_id": "account-1", "api_token": "test-token"},
    )
    @patch("console.tunnels_views._cloudflare_api_request")
    def test_network_page_can_add_a_route_for_a_registered_machine_port(
        self, cloudflare_api, credentials, resources, network_context
    ):
        def api_response(method, url, headers, **kwargs):
            if method == "GET" and url.endswith("/configurations"):
                return {
                    "success": True,
                    "result": {"config": {"ingress": [{"service": "http_status:404"}]}},
                }
            if method == "GET" and url.endswith("/dns_records"):
                return {"success": True, "result": []}
            return {"success": True, "result": {}}

        cloudflare_api.side_effect = api_response
        response = self.client.post(
            reverse("create_machine_public_route"),
            {
                "machine_name": "k3s",
                "tunnel_id": "tunnel-1",
                "zone_id": "zone-1",
                "protocol": "https",
                "subdomain": "api",
                "service_port": "8080",
                "service_name": "",
                "namespace": "",
            },
        )

        self.assertEqual(response.status_code, 302)
        config_update = next(
            call for call in cloudflare_api.call_args_list
            if call.args[0] == "PUT"
        )
        self.assertEqual(
            config_update.kwargs["body"]["config"]["ingress"][0]["service"],
            "https://localhost:8080",
        )

    @patch(
        "console.tunnels_views._network_data_context",
        return_value={
            "machine_exposed_port_services": {
                "k3s": {
                    8080: {
                        "ingress_rules": [{
                            "tunnel_id": "tunnel-1",
                            "ingress_rule": {
                                "hostname": "api.example.com",
                                "service": "http://localhost:8080",
                            },
                        }],
                    }
                }
            }
        },
    )
    @patch(
        "console.tunnels_views._cloudflare_tunnels_and_zones",
        return_value=(
            {},
            "https://api.cloudflare.com/client/v4",
            [{"id": "tunnel-1", "name": "production"}],
            [{"id": "zone-1", "name": "example.com"}],
        ),
    )
    @patch(
        "console.tunnels_views.get_cloudflare_credentials",
        return_value={"account_id": "account-1", "api_token": "test-token"},
    )
    @patch("console.tunnels_views._cloudflare_api_request")
    def test_network_page_can_delete_a_public_route(
        self, cloudflare_api, credentials, resources, network_context
    ):
        def api_response(method, url, headers, **kwargs):
            if method == "GET" and url.endswith("/configurations"):
                return {
                    "success": True,
                    "result": {
                        "config": {
                            "ingress": [
                                {
                                    "hostname": "api.example.com",
                                    "service": "http://localhost:8080",
                                },
                                {"service": "http_status:404"},
                            ]
                        }
                    },
                }
            if method == "GET" and url.endswith("/dns_records"):
                return {
                    "success": True,
                    "result": [{
                        "id": "dns-1",
                        "name": "api.example.com",
                        "type": "CNAME",
                        "content": "tunnel-1.cfargotunnel.com",
                    }],
                }
            return {"success": True, "result": {}}

        cloudflare_api.side_effect = api_response
        response = self.client.post(
            reverse("delete_machine_public_route"),
            {
                "machine_name": "k3s",
                "tunnel_id": "tunnel-1",
                "hostname": "api.example.com",
                "service_url": "http://localhost:8080",
                "service_port": "8080",
                "path": "",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(any(
            call.args[0] == "DELETE"
            and call.args[1].endswith("/dns_records/dns-1")
            for call in cloudflare_api.call_args_list
        ))

    @patch(
        "console.tunnels_views._route_origin_for_port",
        return_value="http://10.43.0.10:8080",
    )
    @patch(
        "console.tunnels_views._cloudflare_tunnels_and_zones",
        return_value=(
            {"Authorization": "Bearer test-token"},
            "https://api.cloudflare.com/client/v4",
            [{"id": "tunnel-1", "name": "production"}],
            [{"id": "zone-1", "name": "example.com"}],
        ),
    )
    @patch(
        "console.tunnels_views.get_cloudflare_credentials",
        return_value={"account_id": "account-1", "api_token": "test-token"},
    )
    @patch("console.tunnels_views._cloudflare_api_request")
    def test_creates_tunnel_ingress_and_proxied_dns_record(
        self, cloudflare_api, credentials, resources, origin
    ):
        def api_response(method, url, headers, **kwargs):
            if method == "GET" and url.endswith("/configurations"):
                return {
                    "success": True,
                    "result": {
                        "config": {
                            "ingress": [{"service": "http_status:404"}]
                        }
                    },
                }
            if method == "GET" and url.endswith("/dns_records"):
                return {"success": True, "result": []}
            return {"success": True, "result": {}}

        cloudflare_api.side_effect = api_response

        response = self.client.post(
            self.url,
            {
                "machine_name": "k3s",
                "tunnel_id": "tunnel-1",
                "zone_id": "zone-1",
                "protocol": "http",
                "subdomain": "api",
                "path": "/v1",
                "service_port": "8080",
            },
        )

        self.assertEqual(response.status_code, 302)
        config_update = next(
            call for call in cloudflare_api.call_args_list
            if call.args[0] == "PUT"
        )
        ingress = config_update.kwargs["body"]["config"]["ingress"]
        self.assertEqual(ingress[0], {
            "hostname": "api.example.com",
            "service": "http://10.43.0.10:8080",
            "originRequest": {},
            "path": r"^/v1(/.*)?$",
        })
        dns_create = next(
            call for call in cloudflare_api.call_args_list
            if call.args[0] == "POST"
        )
        self.assertEqual(dns_create.kwargs["body"], {
            "type": "CNAME",
            "name": "api.example.com",
            "content": "tunnel-1.cfargotunnel.com",
            "proxied": True,
        })
        origin.assert_called_once_with("production", "api", "8080", "http")

    @patch("console.tunnels_views._cloudflare_api_request")
    @patch(
        "console.tunnels_views._cloudflare_tunnels_and_zones",
        return_value=(
            {},
            "https://api.cloudflare.com/client/v4",
            [{"id": "tunnel-1"}],
            [{"id": "zone-1", "name": "example.com"}],
        ),
    )
    @patch(
        "console.tunnels_views.get_cloudflare_credentials",
        return_value={"account_id": "account-1", "api_token": "test-token"},
    )
    def test_rejects_tunnel_not_associated_with_selected_machine(
        self, credentials, resources, cloudflare_api
    ):
        response = self.client.post(
            self.url,
            {
                "machine_name": "other-machine",
                "tunnel_id": "tunnel-1",
                "zone_id": "zone-1",
                "protocol": "http",
                "subdomain": "api",
                "service_port": "8080",
            },
        )

        self.assertEqual(response.status_code, 302)
        cloudflare_api.assert_not_called()

    @patch(
        "console.tunnels_views._deployment_service_port",
        return_value=(
            SimpleNamespace(),
            SimpleNamespace(port=8080, node_port=30080),
        ),
    )
    @patch(
        "console.tunnels_views._cloudflare_tunnels_and_zones",
        return_value=(
            {},
            "https://api.cloudflare.com/client/v4",
            [{"id": "tunnel-1", "name": "production"}],
            [{"id": "zone-1", "name": "example.com"}],
        ),
    )
    @patch(
        "console.tunnels_views.get_cloudflare_credentials",
        return_value={"account_id": "account-1", "api_token": "test-token"},
    )
    @patch("console.tunnels_views._cloudflare_api_request")
    def test_delete_removes_ingress_and_its_tunnel_dns_record(
        self, cloudflare_api, credentials, resources, deployment_port
    ):
        def api_response(method, url, headers, **kwargs):
            if method == "GET" and url.endswith("/configurations"):
                return {
                    "success": True,
                    "result": {
                        "config": {
                            "ingress": [
                                {
                                    "hostname": "api.example.com",
                                    "service": "http://10.43.0.10:8080",
                                    "originRequest": {},
                                },
                                {"service": "http_status:404"},
                            ]
                        }
                    },
                }
            if method == "GET" and url.endswith("/dns_records"):
                return {
                    "success": True,
                    "result": [{
                        "id": "dns-1",
                        "name": "api.example.com",
                        "type": "CNAME",
                        "content": "tunnel-1.cfargotunnel.com",
                    }],
                }
            return {"success": True, "result": {}}

        cloudflare_api.side_effect = api_response
        delete_url = reverse(
            "delete_deployment_public_route",
            kwargs={"namespace": "production", "deployment_name": "api"},
        )

        response = self.client.post(
            delete_url,
            {
                "machine_name": "k3s",
                "tunnel_id": "tunnel-1",
                "hostname": "api.example.com",
                "service_url": "http://10.43.0.10:8080",
                "service_port": "8080",
                "path": "",
            },
        )

        self.assertEqual(response.status_code, 302)
        config_update = next(
            call for call in cloudflare_api.call_args_list
            if call.args[0] == "PUT"
        )
        self.assertEqual(
            config_update.kwargs["body"]["config"]["ingress"],
            [{"service": "http_status:404"}],
        )
        self.assertTrue(any(
            call.args[0] == "DELETE"
            and call.args[1].endswith("/dns_records/dns-1")
            for call in cloudflare_api.call_args_list
        ))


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

        self.client.force_login(User.objects.create_user(username="deleter"))
        self.assertEqual(self.client.get(
            reverse(
                "delete_deployment",
                kwargs={"namespace": "default", "deployment_name": "example-deployment"},
            )
        ).status_code, 405)
        response = self.client.post(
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


class UpdateDeploymentTests(TestCase):
    def setUp(self):
        self.client.force_login(
            User.objects.create_user(username="deployment-editor", password="test-password")
        )
        self.url = reverse(
            "update_deployment",
            kwargs={"namespace": "default", "deployment_name": "example-deployment"},
        )

    @patch("console.k3_views.k3.configure")
    @patch("console.k3_views.k3.kube_core_api.patch_namespaced_service")
    @patch("console.k3_views.k3.kube_core_api.list_namespaced_service")
    @patch("console.k3_views.k3.kube_app_api.patch_namespaced_deployment")
    @patch("console.k3_views.k3.kube_app_api.read_namespaced_deployment")
    def test_updates_container_and_matching_service(
        self,
        read_deployment,
        patch_deployment,
        list_services,
        patch_service,
        configure,
    ):
        read_deployment.return_value = SimpleNamespace(
            metadata=SimpleNamespace(name="example-deployment", namespace="default"),
            spec=SimpleNamespace(
                replicas=2,
                selector=SimpleNamespace(match_labels={"app": "example"}),
                template=SimpleNamespace(
                    metadata=SimpleNamespace(labels={"app": "example"}),
                    spec=SimpleNamespace(
                        containers=[client.V1Container(
                            name="example-container",
                            image="example/image:latest",
                            env=[],
                        )]
                    ),
                ),
            ),
        )
        service = SimpleNamespace(
            metadata=SimpleNamespace(name="example-service", namespace="default"),
            spec=SimpleNamespace(selector={"app": "example"}),
        )
        list_services.return_value = SimpleNamespace(items=[service])

        response = self.client.post(
            self.url,
            {
                "cpuResourceRequest": "250m",
                "memoryResourceRequest": "256Mi",
                "cpuResourceLimit": "500m",
                "memoryResourceLimit": "512Mi",
                "replicas": "4",
                "strategy": "Recreate",
                "ports": "8080:80",
                "env_vars": "ENV=production\nDEBUG=false",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn("refresh=1", response["Location"])
        patch_deployment.assert_called_once()
        deployment_body = patch_deployment.call_args.kwargs["body"]
        deployment_spec_patch = deployment_body["spec"]
        self.assertEqual(deployment_spec_patch["replicas"], 4)
        self.assertEqual(deployment_spec_patch["strategy"], {
            "type": "Recreate",
            "rollingUpdate": None,
        })
        container_patch = deployment_body["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container_patch["image"], "example/image:latest")
        self.assertEqual(container_patch["resources"]["requests"]["cpu"], "250m")
        self.assertEqual(container_patch["ports"], [
            {"containerPort": 8080, "protocol": "TCP"}
        ])
        self.assertEqual(container_patch["env"], [
            {"name": "ENV", "value": "production"},
            {"name": "DEBUG", "value": "false"},
        ])
        patch_service.assert_called_once_with(
            name="example-service",
            namespace="default",
            body={
                "spec": {
                    "ports": [{
                        "name": "port-8080",
                        "port": 80,
                        "targetPort": 8080,
                        "protocol": "TCP",
                    }]
                }
            },
            _content_type="application/merge-patch+json",
        )
        record = Deployment.objects.get(name="example-deployment")
        self.assertEqual(record.replicas_desired, 4)
        self.assertEqual(record.service_name, "example-service")

    @patch("console.k3_views.k3.configure")
    @patch("console.k3_views.k3.kube_app_api.read_namespaced_deployment")
    def test_invalid_port_mapping_is_rejected(self, read_deployment, configure):
        read_deployment.return_value = SimpleNamespace(
            spec=SimpleNamespace(
                replicas=1,
                strategy=SimpleNamespace(type="RollingUpdate"),
                template=SimpleNamespace(
                    spec=SimpleNamespace(
                        containers=[client.V1Container(
                            name="example-container",
                            image="example/image:latest",
                            env=[],
                        )]
                    )
                ),
            )
        )
        response = self.client.post(self.url, {"ports": "invalid"})

        self.assertEqual(response.status_code, 400)
        # Input is validated before anything is sent to Kubernetes.
        read_deployment.assert_not_called()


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
            [deployment("worker", "production", 0, {"app": "worker"})],
            [],
            prunable_ids=[active_record.pk, stopped_record.pk],
        )
        stopped_record.refresh_from_db()
        self.assertEqual(stopped_record.replicas_desired, 4)
        self.assertFalse(Deployment.objects.filter(name="api").exists())

    @staticmethod
    def _k8s_deployment(name, namespace="production", replicas=2):
        return SimpleNamespace(
            metadata=SimpleNamespace(name=name, namespace=namespace),
            spec=SimpleNamespace(
                replicas=replicas,
                template=SimpleNamespace(
                    metadata=SimpleNamespace(labels={"app": name})
                ),
            ),
        )

    def test_unchanged_deployments_are_not_written(self):
        Deployment.objects.create(
            namespace="production", name="api", replicas_desired=2, service_name=None
        )
        Deployment.objects.create(
            namespace="production", name="worker", replicas_desired=1, service_name=None
        )
        ids = list(Deployment.objects.values_list("pk", flat=True))

        # One SELECT and nothing else: no per-row get_or_create, save or delete.
        with self.assertNumQueries(1):
            sync_deployment_records(
                [self._k8s_deployment("api", replicas=2),
                 self._k8s_deployment("worker", replicas=1)],
                [],
                prunable_ids=ids,
            )

    def test_only_changed_rows_and_fields_are_updated(self):
        api = Deployment.objects.create(
            namespace="production", name="api", replicas_desired=2,
            service_name=None, health_check_url="https://api.example/health",
        )
        Deployment.objects.create(
            namespace="production", name="worker", replicas_desired=1, service_name=None
        )

        # SELECT + one UPDATE for the single changed row.
        with self.assertNumQueries(2):
            sync_deployment_records(
                [self._k8s_deployment("api", replicas=5),
                 self._k8s_deployment("worker", replicas=1)],
                [],
            )

        api.refresh_from_db()
        self.assertEqual(api.replicas_desired, 5)
        self.assertEqual(api.health_check_url, "https://api.example/health")

    def test_record_created_after_snapshot_is_kept(self):
        old = Deployment.objects.create(
            namespace="production", name="old", replicas_desired=1, service_name=None
        )
        prunable_ids = [old.pk]
        # Created by another request after the dashboard captured its ids and
        # listed Kubernetes, so it is absent from the snapshot.
        fresh = Deployment.objects.create(
            namespace="production", name="fresh-deployment", replicas_desired=1,
            service_name=None, health_check_url="https://fresh.example/health",
        )

        sync_deployment_records([], [], prunable_ids=prunable_ids)

        self.assertFalse(Deployment.objects.filter(pk=old.pk).exists())
        fresh.refresh_from_db()
        self.assertEqual(fresh.health_check_url, "https://fresh.example/health")

    def test_new_kubernetes_deployment_does_not_clobber_concurrent_record(self):
        Deployment.objects.create(
            namespace="production", name="api", replicas_desired=3,
            service_name=None, health_check_url="https://api.example/health",
        )
        # Simulate the row appearing between this sync's read and its insert.
        with patch.object(Deployment.objects, "only", return_value=[]):
            sync_deployment_records([self._k8s_deployment("api")], [])

        record = Deployment.objects.get(namespace="production", name="api")
        self.assertEqual(record.health_check_url, "https://api.example/health")
        self.assertEqual(record.replicas_desired, 3)


@patch("console.views.check_http_health", return_value=None)
@patch("console.views.k3.configure")
class DashboardDeploymentSyncTests(TestCase):
    def setUp(self):
        self.record = Deployment.objects.create(
            namespace="production", name="api", replicas_desired=2,
            service_name=None, health_check_url="https://api.example/health",
        )

    @patch("console.views.k3.kube_core_api.list_service_for_all_namespaces")
    @patch(
        "console.views.k3.kube_app_api.list_deployment_for_all_namespaces",
        side_effect=TimeoutError("timed out"),
    )
    def test_deployment_list_error_deletes_nothing(self, deployments_api, services_api, *_):
        _, error = _dashboard_deployments()

        self.assertIsNotNone(error)
        self.assertTrue(Deployment.objects.filter(pk=self.record.pk).exists())

    @patch(
        "console.views.k3.kube_core_api.list_service_for_all_namespaces",
        side_effect=TimeoutError("timed out"),
    )
    @patch(
        "console.views.k3.kube_app_api.list_deployment_for_all_namespaces",
        return_value=SimpleNamespace(items=[]),
    )
    def test_service_list_error_deletes_nothing(self, deployments_api, services_api, *_):
        _, error = _dashboard_deployments()

        self.assertIn("not synced", error)
        self.assertTrue(Deployment.objects.filter(pk=self.record.pk).exists())

    @patch(
        "console.views.k3.kube_core_api.list_service_for_all_namespaces",
        return_value=SimpleNamespace(items=[]),
    )
    @patch(
        "console.views.k3.kube_app_api.list_deployment_for_all_namespaces",
        return_value=SimpleNamespace(
            items=[], metadata=SimpleNamespace(_continue="next-page")
        ),
    )
    def test_partial_listing_deletes_nothing(self, deployments_api, services_api, *_):
        _dashboard_deployments()

        self.assertTrue(Deployment.objects.filter(pk=self.record.pk).exists())

    @patch(
        "console.views.k3.kube_core_api.list_service_for_all_namespaces",
        return_value=SimpleNamespace(items=[]),
    )
    @patch("console.views.k3.kube_app_api.list_deployment_for_all_namespaces")
    def test_deployment_created_during_snapshot_is_kept(
        self, deployments_api, services_api, *_
    ):
        def create_during_listing(**kwargs):
            Deployment.objects.create(
                namespace="production", name="new-deployment", replicas_desired=1,
                service_name=None, health_check_url="https://new.example/health",
            )
            return SimpleNamespace(items=[])

        deployments_api.side_effect = create_during_listing

        _dashboard_deployments()

        # The pre-existing record is provably gone; the fresh one is kept.
        self.assertFalse(Deployment.objects.filter(pk=self.record.pk).exists())
        fresh = Deployment.objects.get(name="new-deployment")
        self.assertEqual(fresh.health_check_url, "https://new.example/health")


class DeploymentObservabilityTests(TestCase):
    def test_resource_snapshot_sums_usage_and_container_requests(self):
        container = SimpleNamespace(
            name="api",
            resources=SimpleNamespace(
                requests={"cpu": "250m", "memory": "128Mi"},
                limits={"cpu": "1", "memory": "512Mi"},
            ),
        )
        deployment = SimpleNamespace(
            spec=SimpleNamespace(
                selector=SimpleNamespace(match_labels={"app": "api"}),
                template=SimpleNamespace(
                    spec=SimpleNamespace(containers=[container])
                ),
            )
        )
        metrics = {
            "items": [{
                "timestamp": "2026-11-27T10:00:00Z",
                "containers": [{
                    "name": "api",
                    "usage": {"cpu": "100m", "memory": "64Mi"},
                }],
            }]
        }
        with (
            patch("console.deployment_observability.k3.configure"),
            patch(
                "console.deployment_observability.k3.kube_app_api.read_namespaced_deployment",
                return_value=deployment,
            ),
            patch(
                "console.deployment_observability.k3.kube_core_api.api_client",
                new=object(),
                create=True,
            ),
            patch(
                "console.deployment_observability.client.CustomObjectsApi"
            ) as custom_api,
        ):
            custom_api.return_value.list_namespaced_custom_object.return_value = metrics

            snapshot = deployment_resource_snapshot("production", "api")

        self.assertEqual(snapshot, {
            "available": True,
            "sampled_at": "2026-11-27T10:00:00Z",
            "pod_count": 1,
            "cpu_millicores": 100,
            "memory_bytes": 64 * 1024 * 1024,
            "cpu_request_millicores": 250,
            "memory_request_bytes": 128 * 1024 * 1024,
            "cpu_limit_millicores": 1000,
            "memory_limit_bytes": 512 * 1024 * 1024,
        })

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
        self.assertContains(response, "console v. ")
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
                    "version": "abc1234",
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
        self.assertIn("daemon v. abc1234", fragments["daemon_version"])
        self.assertIn("Virtualization is not available", fragments["vms"])
        self.assertIn("No active shell sessions", fragments["sessions"])
        self.assertIn("Cloudflare is not configured", fragments["account_tunnels"])

    DEPLOYMENT = {"namespace": "prod", "deployment_name": "web"}

    @patch("console.k3_views.deployment_details")
    @patch("console.k3_views.k3.configure")
    def test_deployment_shell_does_not_wait_for_kubernetes(self, configure_kubernetes, details):
        response = self.client.get(reverse("deployment_detail", kwargs=self.DEPLOYMENT))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-cache="off"')  # environment variables stay out of localStorage
        self.assertContains(response, 'data-endpoint="/k3/deployments/prod/web/data/"')
        self.assertContains(response, "Loading containers")
        configure_kubernetes.assert_not_called()
        details.assert_not_called()

    @patch("console.k3_views.deployment_details")
    def test_deployment_data_endpoint_renders_deployment_fragments(self, details):
        details.return_value = {
            "deployment": {
                "name": "web", "namespace": "prod", "status": "Running", "strategy": "Recreate",
                "replicas_desired": 2, "replicas_ready": 2, "replicas_running": 2, "labels": {"app": "web"},
                "health_check_url": "",
            },
            "containers": [{
                "name": "app", "image": "nginx:1", "image_pull_policy": "Always", "env": {"MODE": "<live>"},
                "env_text": "MODE=<live>", "resources": {"requests": {"cpu": "250m"}, "limits": {}},
            }],
            "service_name": "web", "service_cluster_ip": "10.43.0.9", "public_routes_status": "available",
            "service_ports": [{"port": 80, "target_port": 8080, "public_routes": []}],
            "pods": [{"name": "web-abc", "status": "Running", "restarts": 0, "ip": "10.42.0.3", "node": "n1"}],
        }
        fragments = self.client.get(reverse("deployment_detail_data", kwargs=self.DEPLOYMENT)).json()

        self.assertIn("/k3/deployments/prod/web/stop", fragments["actions"])
        self.assertIn('form="deployment-update-form"', fragments["actions"])
        self.assertIn('id="deployment-update-form"', fragments["overview"])
        self.assertIn("csrfmiddlewaretoken", fragments["overview"])
        self.assertIn('value="8080:80"', fragments["overview"])
        self.assertIn("10.43.0.9", fragments["overview"])
        self.assertIn("nginx:1", fragments["workload"])
        self.assertIn("MODE=&lt;live&gt;", fragments["workload"])
        self.assertIn("/k3/pod/prod/web-abc/logs", fragments["workload"])
        self.assertEqual(AuditLog.objects.latest("id").action, "deployment.data_loaded")

    @patch("console.k3_views.deployment_details", side_effect=OperationError("No <web> here.", status=404))
    def test_deployment_data_endpoint_shows_why_it_failed(self, details):
        fragments = self.client.get(reverse("deployment_detail_data", kwargs=self.DEPLOYMENT)).json()

        self.assertIn("No &lt;web&gt; here.", fragments["overview"])
        self.assertEqual((fragments["actions"], fragments["workload"]), ("", ""))
        self.assertEqual(AuditLog.objects.latest("id").outcome, "failure")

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


class EmailSettingsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="email-admin",
            password="test-password",
        )
        self.client.force_login(self.user)

    def test_test_recipient_is_in_a_closed_dialog_opened_by_the_button(self):
        response = self.client.get(reverse("console_settings"), {"tab": "email"})

        self.assertContains(response, '<dialog class="theme-dialog email-test-dialog"')
        self.assertContains(response, 'id="open-email-test-dialog"')
        self.assertContains(response, 'type="button" id="open-email-test-dialog"')
        self.assertContains(response, 'id="test_email" name="test_email"')

    def test_settings_save_encrypts_api_key_and_never_renders_it(self):
        key = Fernet.generate_key().decode("ascii")
        api_key = "re_sensitive-resend-key"
        with patch.dict(os.environ, {"CONSOLE_CREDENTIALS_ENCRYPTION_KEY": key}):
            response = self.client.post(
                reverse("email_settings"),
                {
                    "email_address": "automation@example.com",
                    "domain": "example.com",
                    "api_key": api_key,
                },
            )
            saved = EmailSettings.objects.get(pk=1)

            self.assertEqual(response.status_code, 200)
            self.assertEqual(saved.email_address, "automation@example.com")
            self.assertEqual(saved.domain, "example.com")
            self.assertNotIn(api_key, saved.encrypted_credentials)
            self.assertEqual(
                decrypt_credentials(saved.encrypted_credentials),
                {"api_key": api_key},
            )
            self.assertNotContains(response, api_key)
            self.assertContains(response, "Email settings saved.")

    def test_settings_reject_sender_address_outside_configured_domain(self):
        response = self.client.post(
            reverse("email_settings"),
            {
                "email_address": "automation@other.example",
                "domain": "example.com",
                "api_key": "temporary-key",
            },
        )

        self.assertContains(response, "must use the configured sending domain")
        self.assertFalse(EmailSettings.objects.exists())

    @patch(
        "console.email_views.requests.post",
        return_value=SimpleNamespace(ok=True),
    )
    def test_test_action_sends_email_without_saving_settings(self, post):
        response = self.client.post(
            reverse("email_settings"),
            {
                "action": "test",
                "email_address": "automation@example.com",
                "domain": "example.com",
                "api_key": "temporary-resend-key",
                "test_email": "recipient@example.net",
            },
        )

        self.assertContains(response, "Test email sent to recipient@example.net.")
        self.assertFalse(EmailSettings.objects.exists())
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], "https://api.resend.com/emails")
        self.assertEqual(
            post.call_args.kwargs["headers"]["Authorization"],
            "Bearer temporary-resend-key",
        )
        self.assertEqual(
            post.call_args.kwargs["json"]["to"],
            ["recipient@example.net"],
        )


class LinkedAPIsPageTests(TestCase):
    def test_settings_sidebar_renders_only_the_selected_section(self):
        user = User.objects.create_user(
            username="integrations-admin",
            password="test-password",
            is_staff=True,
        )
        self.client.force_login(user)

        for selected, visible_section, hidden_sections in (
            ("kubernetes", "kubernetes", ("cloudflare", "api-keys")),
            ("cloudflare", "cloudflare", ("kubernetes", "api-keys")),
            ("email", "email", ("kubernetes", "cloudflare", "api-keys")),
            ("api_keys", "api-keys", ("kubernetes", "cloudflare")),
        ):
            with self.subTest(selected=selected):
                response = self.client.get(
                    reverse("console_settings"),
                    {"tab": selected},
                )
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, f'id="{visible_section}"')
                for section in hidden_sections:
                    self.assertNotContains(response, f'id="{section}"')
                self.assertContains(response, 'aria-label="Settings sections"')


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


class APIKeyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="api-key-user",
            password="test-password",
        )
        self.client.force_login(self.user)

    def test_settings_page_merges_api_keys_and_is_available_to_regular_users(self):
        response = self.client.get(reverse("console_settings"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<h1>Settings</h1>", html=True)
        self.assertContains(response, 'id="kubernetes"')
        self.assertNotContains(response, 'id="cloudflare"')
        self.assertNotContains(response, 'id="api-keys"')
        self.assertContains(response, 'href="/settings/?tab=cloudflare"')
        self.assertContains(response, 'href="/settings/?tab=email"')
        self.assertContains(response, 'href="/settings/?tab=api_keys"')
        self.assertNotContains(response, "Restart a deployment</h2>")
        self.assertContains(response, 'href="/settings/"')

    def test_settings_query_selects_a_sidebar_tab(self):
        response = self.client.get(reverse("console_settings"), {"tab": "cloudflare"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["active_tab"], "cloudflare")
        self.assertContains(response, 'id="cloudflare"')
        self.assertNotContains(response, 'id="kubernetes"')

    def test_linked_api_settings_are_available_to_regular_users(self):
        for route_name in (
            "linked_apis",
            "kubernetes_settings",
            "cloudflare_settings",
            "email_settings",
        ):
            with self.subTest(route_name=route_name):
                response = self.client.get(reverse(route_name))
                self.assertEqual(response.status_code, 200)

    def test_key_creation_shows_secret_once_and_persists_only_hash(self):
        response = self.client.post(
            reverse("create_api_key"),
            {
                "name": "Image build workflow",
                "permissions": ["restart_deployment"],
            },
        )

        self.assertEqual(response.status_code, 200)
        api_key = APIKey.objects.get(user=self.user)
        self.assertContains(response, "mdk_")
        self.assertEqual(api_key.name, "Image build workflow")
        self.assertEqual(api_key.permissions, ["restart_deployment"])
        self.assertNotIn("mdk_", api_key.key_hash)
        self.assertEqual(len(api_key.key_hash), 64)

    def test_key_creation_rejects_unknown_permissions(self):
        response = self.client.post(
            reverse("create_api_key"),
            {"name": "Invalid key", "permissions": ["delete_everything"]},
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(APIKey.objects.exists())

    def test_key_can_only_be_revoked_by_its_owner(self):
        api_key = APIKey.objects.create(
            user=self.user,
            name="Workflow",
            key_prefix="mdk_testkey",
            key_hash=hashlib.sha256(b"secret").hexdigest(),
            permissions=["restart_deployment"],
        )
        other_user = User.objects.create_user(username="other-api-user")

        self.client.force_login(other_user)
        response = self.client.post(reverse("revoke_api_key", args=[api_key.id]))

        self.assertEqual(response.status_code, 404)
        api_key.refresh_from_db()
        self.assertIsNone(api_key.revoked_at)

    @patch("console.k3_views.k3.kube_app_api.patch_namespaced_deployment")
    @patch("console.k3_views.k3.configure")
    def test_restart_endpoint_requires_key_and_permission(
        self, configure, patch_deployment
    ):
        url = reverse(
            "api_restart_deployment",
            kwargs={"namespace": "production", "deployment_name": "web"},
        )
        response = self.client.post(url)
        self.assertEqual(response.status_code, 401)
        configure.assert_not_called()
        patch_deployment.assert_not_called()

        raw_key = "mdk_no_restart_permission"
        APIKey.objects.create(
            user=self.user,
            name="Read-only key",
            key_prefix=raw_key[:12],
            key_hash=hashlib.sha256(raw_key.encode()).hexdigest(),
            permissions=[],
        )
        response = self.client.post(
            url,
            HTTP_AUTHORIZATION=f"Bearer {raw_key}",
        )

        self.assertEqual(response.status_code, 403)
        configure.assert_not_called()
        patch_deployment.assert_not_called()

    @patch("console.k3_views.k3.kube_app_api.patch_namespaced_deployment")
    @patch("console.k3_views.k3.configure")
    def test_restart_endpoint_patches_restart_annotation(
        self, configure, patch_deployment
    ):
        raw_key = "mdk_restart_allowed"
        APIKey.objects.create(
            user=self.user,
            name="Image workflow",
            key_prefix=raw_key[:12],
            key_hash=hashlib.sha256(raw_key.encode()).hexdigest(),
            permissions=["restart_deployment"],
        )
        url = reverse(
            "api_restart_deployment",
            kwargs={"namespace": "production", "deployment_name": "web"},
        )

        response = self.client.post(url, HTTP_AUTHORIZATION=f"Bearer {raw_key}")

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "restarting")
        patch_deployment.assert_called_once()
        kwargs = patch_deployment.call_args.kwargs
        self.assertEqual(kwargs["name"], "web")
        self.assertEqual(kwargs["namespace"], "production")
        self.assertIn(
            "kubectl.kubernetes.io/restartedAt",
            kwargs["body"]["spec"]["template"]["metadata"]["annotations"],
        )
        api_key = APIKey.objects.get(name="Image workflow")
        self.assertIsNotNone(api_key.last_used_at)


# --- API and audit log ---------------------------------------------------------

from django.http import HttpResponse  # noqa: E402
from django.urls import get_resolver, URLPattern, URLResolver  # noqa: E402

from .api_key_permissions import VALID_PERMISSIONS  # noqa: E402
from .audit_events import EVENTS  # noqa: E402
from .models import AuditLog  # noqa: E402


def _make_key(user, permissions, raw_key=None):
    raw_key = raw_key or f"mdk_test_{user.username}_{len(permissions)}_{APIKey.objects.count()}"
    APIKey.objects.create(
        user=user,
        name=f"key for {user.username}",
        key_prefix=raw_key[:12],
        key_hash=hashlib.sha256(raw_key.encode()).hexdigest(),
        permissions=list(permissions),
    )
    return raw_key


class APITestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="api-user", password="pw")
        self.admin = User.objects.create_superuser(username="api-admin", password="pw")

    def call(self, method, url, key=None, data=None, **extra):
        if key:
            extra["HTTP_AUTHORIZATION"] = f"Bearer {key}"
        handler = getattr(self.client, method.lower())
        if data is not None:
            return handler(url, data=data, content_type="application/json", **extra)
        return handler(url, **extra)

    def last_event(self):
        return AuditLog.objects.order_by("-id").first()


class AuditEventRegistryTests(TestCase):
    def test_every_route_has_an_audit_event(self):
        def names(patterns):
            for pattern in patterns:
                if isinstance(pattern, URLResolver):
                    if pattern.app_name == "admin":
                        continue
                    yield from names(pattern.url_patterns)
                elif isinstance(pattern, URLPattern) and pattern.name:
                    yield pattern.name

        from .audit import SKIPPED_URL_NAMES
        missing = sorted(set(names(get_resolver().url_patterns)) - set(EVENTS) - SKIPPED_URL_NAMES)
        self.assertEqual(missing, [], "Add these routes to console/audit_events.py")


class UIAuditLogTests(APITestCase):
    def test_viewing_a_deployment_is_a_semantic_event(self):
        self.client.force_login(self.user)
        self.client.get(reverse("deployment_detail", kwargs={"namespace": "prod", "deployment_name": "web"}))

        entry = self.last_event()
        self.assertEqual(entry.action, "deployment.viewed")
        self.assertEqual(entry.description, "Viewed deployment web in prod")
        self.assertEqual(entry.target_type, "deployment")
        self.assertEqual(entry.target_id, "prod/web")
        self.assertEqual(entry.source, AuditLog.SOURCE_UI)
        self.assertEqual(entry.user, self.user)
        self.assertEqual(entry.outcome, "success")

    def test_secrets_are_never_logged(self):
        self.client.force_login(self.user)
        self.client.post(reverse("add_machine"), {
            "name": "box", "hostport": "10.0.0.2:8000", "secret_key": "super-secret-value",
        })
        entry = self.last_event()
        self.assertEqual(entry.action, "machine.created")
        self.assertEqual(entry.description, "Added machine box")
        self.assertEqual(entry.metadata, {"name": "box", "hostport": "10.0.0.2:8000", "method": "POST"})
        self.assertNotIn("super-secret-value", str(AuditLog.objects.values_list()))

    def test_failed_and_successful_sign_ins_are_recorded(self):
        self.client.post(reverse("login"), {"username": "api-user", "password": "wrong"})
        failed = self.last_event()
        self.assertEqual(failed.action, "auth.login_failed")
        self.assertEqual(failed.outcome, "failure")
        self.assertEqual(failed.actor, "api-user")
        self.assertIsNone(failed.user)
        self.assertNotIn("wrong", str(failed.metadata))

        self.client.post(reverse("login"), {"username": "api-user", "password": "pw"})
        ok = self.last_event()
        self.assertEqual((ok.action, ok.outcome, ok.user), ("auth.login", "success", self.user))

        self.client.get(reverse("logout"))
        self.assertEqual((self.last_event().action, self.last_event().user), ("auth.logout", self.user))

    def test_sign_in_rejects_offsite_next_url(self):
        response = self.client.post(
            reverse("login"),
            {"username": "api-user", "password": "pw", "next": "https://evil.example/"},
        )
        self.assertEqual(response["Location"], reverse("index"))

    def test_operation_errors_are_recorded_as_failures(self):
        self.client.force_login(self.user)
        self.client.post(reverse("add_machine"), {"name": "add", "hostport": "x:1", "secret_key": "s"})
        entry = self.last_event()
        self.assertEqual(entry.outcome, "failure")
        self.assertIn("can't be 'add'", entry.metadata["error"])

    def test_previously_unauthenticated_pages_now_require_sign_in(self):
        for name, kwargs in (
            ("deploy", {}),
            ("tunnels", {}),
            ("create_automation", {}),
            ("pod_logs", {"namespace": "default", "pod_name": "p"}),
            ("download_iso", {"machine_name": "m"}),
        ):
            with self.subTest(name=name):
                response = self.client.get(reverse(name, kwargs=kwargs))
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response["Location"].startswith("/login/"))

    def test_audit_log_is_read_only_in_django_admin(self):
        self.client.force_login(self.admin)
        entry = AuditLog.objects.create(action="x", description="x", ipaddr="1.1.1.1")
        change_url = reverse("admin:console_auditlog_change", args=[entry.id])
        self.assertEqual(self.client.get(reverse("admin:console_auditlog_add")).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:console_auditlog_delete", args=[entry.id])).status_code, 403)
        self.client.post(change_url, {"action": "edited", "description": "edited", "ipaddr": "2.2.2.2"})
        entry.refresh_from_db()
        self.assertEqual(entry.action, "x")


class APIAuthTests(APITestCase):
    def test_requests_without_a_valid_key_are_rejected_and_audited(self):
        response = self.call("GET", reverse("api_machines"))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["WWW-Authenticate"], "Bearer")
        entry = self.last_event()
        self.assertEqual((entry.source, entry.outcome, entry.action), ("api", "denied", "machine.list_viewed"))

        response = self.call("GET", reverse("api_machines"), key="mdk_not_a_real_key")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.last_event().metadata["presented_key_prefix"], "mdk_not_a_re")

    def test_session_cookies_do_not_authenticate_the_api(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.call("GET", reverse("api_machines")).status_code, 401)

    def test_revoked_keys_and_inactive_users_are_rejected(self):
        key = _make_key(self.user, ["machines:read"])
        self.assertEqual(self.call("GET", reverse("api_machines"), key).status_code, 200)
        self.user.is_active = False
        self.user.save()
        self.assertEqual(self.call("GET", reverse("api_machines"), key).status_code, 401)

    def test_permissions_are_enforced_per_method(self):
        key = _make_key(self.user, ["machines:read"])
        response = self.call("POST", reverse("api_machines"), key, {"name": "a", "hostport": "h:1", "secret_key": "s"})
        self.assertEqual(response.status_code, 403)
        self.assertIn("machines:write", response.json()["error"])
        self.assertFalse(Machine.objects.exists())
        self.assertEqual(self.last_event().outcome, "denied")

    def test_unsupported_methods_and_bad_json(self):
        key = _make_key(self.user, ["machines:write", "machines:read"])
        response = self.call("PUT", reverse("api_machines"), key, {})
        self.assertEqual(response.status_code, 405)
        self.assertIn("POST", response["Allow"])
        response = self.client.post(
            reverse("api_machines"), data="not json", content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )
        self.assertEqual(response.status_code, 400)

    def test_unknown_body_fields_are_rejected(self):
        key = _make_key(self.user, ["machines:write"])
        response = self.call("POST", reverse("api_machines"), key, {"name": "a", "hostport": "h:1", "secret_key": "s", "typo": 1})
        self.assertEqual(response.status_code, 400)
        self.assertIn("typo", response.json()["error"])

    def test_me_works_with_any_permission(self):
        key = _make_key(self.user, ["vms:read"])
        response = self.call("GET", reverse("api_me"), key)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user"]["username"], "api-user")
        self.assertEqual(response.json()["api_key"]["permissions"], ["vms:read"])


class APIEndpointTests(APITestCase):
    def test_machine_lifecycle_is_audited_and_never_returns_secrets(self):
        key = _make_key(self.user, ["machines:read", "machines:write"])
        response = self.call("POST", reverse("api_machines"), key, {
            "name": "box", "hostport": "10.0.0.2:8000", "secret_key": "daemon-secret",
        })
        self.assertEqual(response.status_code, 201)
        self.assertNotIn("daemon-secret", response.content.decode())
        created = self.last_event()
        self.assertEqual(
            (created.action, created.source, created.user, created.target_id),
            ("machine.created", "api", self.user, "box"),
        )
        self.assertEqual(created.api_key.permissions, ["machines:read", "machines:write"])
        self.assertNotIn("daemon-secret", str(created.metadata))

        response = self.call("POST", reverse("api_machines"), key, {
            "name": "box", "hostport": "10.0.0.3:8000", "secret_key": "x",
        })
        self.assertEqual(response.status_code, 409)

        listing = self.call("GET", reverse("api_machines"), key).json()
        self.assertEqual(listing, {"machines": [{"name": "box", "hostport": "10.0.0.2:8000", "tunnels": []}]})

        response = self.call("POST", reverse("api_machine_tunnels", kwargs={"machine_name": "box"}), key, {"tunnel_id": "t1", "name": "main"})
        self.assertEqual(response.json()["tunnels"], [{"id": "t1", "name": "main"}])
        response = self.call("DELETE", reverse("api_machine_tunnel", kwargs={"machine_name": "box", "tunnel_id": "t1"}), key)
        self.assertEqual(response.status_code, 204)

        response = self.call("DELETE", reverse("api_machine", kwargs={"machine_name": "box"}), key)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.last_event().description, "Deleted machine box")
        self.assertEqual(self.call("DELETE", reverse("api_machine", kwargs={"machine_name": "box"}), key).status_code, 404)

    @patch("console.k3_views.k3.configure")
    @patch("console.k3_views.k3.kube_core_api.create_namespaced_service")
    @patch("console.k3_views.k3.kube_app_api.create_namespaced_deployment")
    def test_create_deployment(self, create_deployment, create_service, configure):
        key = _make_key(self.user, ["deployments:write"])
        response = self.call("POST", reverse("api_deployments"), key, {
            "name": "web",
            "image": "nginx:1.27",
            "namespace": "prod",
            "replicas": 2,
            "env": {"MODE": "production", "API_TOKEN": "hunter2"},
            "ports": [{"container_port": 80, "service_port": 8080}],
            "resources": {"requests": {"cpu": "100m"}},
        })
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json(), {"namespace": "prod", "name": "web-deployment"})

        body = create_deployment.call_args.kwargs["body"]
        container = body.spec.template.spec.containers[0]
        self.assertEqual([(e.name, e.value) for e in container.env], [("MODE", "production"), ("API_TOKEN", "hunter2")])
        self.assertEqual(container.resources.requests, {"cpu": "100m"})
        self.assertEqual(body.spec.replicas, 2)
        create_service.assert_called_once()
        self.assertEqual(Deployment.objects.get(name="web-deployment").service_name, "web-service")

        entry = self.last_event()
        self.assertEqual(entry.action, "deployment.created")
        self.assertEqual(entry.target_id, "prod/web-deployment")
        self.assertNotIn("hunter2", str(entry.metadata))

    def test_create_deployment_validates_input(self):
        key = _make_key(self.user, ["deployments:write"])
        for payload in (
            {"name": "Bad Name", "image": "nginx"},
            {"name": "web", "image": "nginx", "replicas": 0},
            {"name": "web", "image": "nginx", "ports": [{"container_port": 99999, "service_port": 1}]},
            {"name": "web", "image": "nginx", "health_check_url": "file:///etc/passwd"},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.call("POST", reverse("api_deployments"), key, payload).status_code, 400)

    @patch("console.k3_views.k3.configure")
    @patch("console.k3_views.k3.kube_core_api.list_namespaced_service", return_value=SimpleNamespace(items=[]))
    @patch("console.k3_views.k3.kube_app_api.patch_namespaced_deployment")
    @patch("console.k3_views.k3.kube_app_api.read_namespaced_deployment")
    def test_patch_deployment_only_changes_given_fields(self, read_deployment, patch_deployment, list_services, configure):
        read_deployment.return_value = SimpleNamespace(
            metadata=SimpleNamespace(name="web-deployment", namespace="prod"),
            spec=SimpleNamespace(
                replicas=2,
                selector=SimpleNamespace(match_labels={"app": "web"}),
                template=SimpleNamespace(
                    metadata=SimpleNamespace(labels={"app": "web"}),
                    spec=SimpleNamespace(containers=[client.V1Container(
                        name="web-container", image="nginx:1.26",
                        env=[client.V1EnvVar(name="KEEP", value="me")],
                        ports=[client.V1ContainerPort(container_port=80)],
                    )]),
                ),
            ),
        )
        key = _make_key(self.user, ["deployments:write"])
        url = reverse("api_deployment", kwargs={"namespace": "prod", "deployment_name": "web-deployment"})
        response = self.call("PATCH", url, key, {"image": "nginx:1.27", "health_check_url": "https://web.example/health"})
        self.assertEqual(response.status_code, 200, response.content)
        container = patch_deployment.call_args.kwargs["body"]["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["image"], "nginx:1.27")
        self.assertEqual(container["env"], [{"name": "KEEP", "value": "me"}])
        self.assertEqual(container["ports"], [{"containerPort": 80}])
        self.assertEqual(patch_deployment.call_args.kwargs["body"]["spec"]["replicas"], 2)
        self.assertEqual(response.json()["health_check_url"], "https://web.example/health")
        self.assertEqual(self.last_event().action, "deployment.updated")

    @patch("console.k3_views.k3.configure")
    @patch("console.k3_views.k3.kube_app_api.patch_namespaced_deployment_scale")
    def test_start_and_stop_deployment(self, scale, configure):
        Deployment.objects.create(namespace="prod", name="web", replicas_desired=3)
        key = _make_key(self.user, ["deployments:write"])
        kwargs = {"namespace": "prod", "deployment_name": "web"}
        self.assertEqual(self.call("POST", reverse("api_deployment_stop", kwargs=kwargs), key).status_code, 202)
        self.assertEqual(scale.call_args.kwargs["body"].spec.replicas, 0)
        response = self.call("POST", reverse("api_deployment_start", kwargs=kwargs), key)
        self.assertEqual(response.json()["replicas"], 3)
        self.assertEqual(self.last_event().description, "Started deployment web in prod")

    def test_restart_only_key_cannot_do_anything_else(self):
        key = _make_key(self.user, ["restart_deployment"])
        kwargs = {"namespace": "prod", "deployment_name": "web"}
        self.assertEqual(self.call("POST", reverse("api_deployment_stop", kwargs=kwargs), key).status_code, 403)
        self.assertEqual(self.call("GET", reverse("api_deployments"), key).status_code, 403)

    @patch("console.automation_views.automation_engine_url", "http://engine")
    @patch("console.automation_views.requests.request")
    def test_create_automation_sends_engine_format(self, request):
        request.return_value = SimpleNamespace(status_code=201, text="", json=lambda: {})
        key = _make_key(self.user, ["automations:write"])
        # the version 1 body is still accepted, and converted
        response = self.call("POST", reverse("api_automations"), key, {
            "trigger": {"type": "time", "time": "2027-01-01T00:00:00+00:00"},
            "condition": {"variable": "machines_info.box.cpu_temp", "op": "greater than", "value": 80},
            "action": {"type": "email", "email": {"to": "ops@example.com", "subject": "Hot", "body": "CPU hot"}},
        })
        self.assertEqual(response.status_code, 201, response.content)
        sent = request.call_args.kwargs["json"]
        self.assertEqual(sent["version"], 2)
        self.assertEqual(sent["trigger"], {"type": "schedule.once", "at": 1798761600})
        self.assertFalse(sent["enabled"])
        self.assertEqual(sent["conditions"]["items"][0]["not"], False)
        self.assertEqual(sent["actions"], [{"type": "email", "to": "ops@example.com", "subject": "Hot", "body": "CPU hot"}])
        entry = self.last_event()
        self.assertEqual(entry.description, f"Created automation {sent['id']}")

        bad = self.call("POST", reverse("api_automations"), key, {"trigger": {"type": "never"}, "action": {"type": "email"}})
        self.assertEqual(bad.status_code, 400)

    def test_settings_never_return_secrets(self):
        key = Fernet.generate_key().decode("ascii")
        api_key = _make_key(self.user, ["settings:read", "settings:write"])
        with patch.dict(os.environ, {"CONSOLE_CREDENTIALS_ENCRYPTION_KEY": key}):
            response = self.call("PUT", reverse("api_settings_cloudflare"), api_key, {
                "account_id": "acct", "api_token": "cf-secret-token",
            })
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["credentials_configured"], True)
            everything = self.call("GET", reverse("api_settings"), api_key)
        self.assertNotIn("cf-secret-token", response.content.decode() + everything.content.decode())
        self.assertNotIn("cf-secret-token", str(AuditLog.objects.values_list()))
        self.assertEqual(self.last_event().action, "settings.viewed")

    def test_api_keys_cannot_escalate(self):
        key = _make_key(self.user, ["api_keys:write", "machines:read"])
        url = reverse("api_api_keys")
        response = self.call("POST", url, key, {"name": "ci", "permissions": ["machines:write"]})
        self.assertEqual(response.status_code, 403)
        response = self.call("POST", url, key, {"name": "ci", "permissions": ["machines:read"]})
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json()["key"].startswith("mdk_"))
        self.assertNotIn(response.json()["key"], str(AuditLog.objects.values_list()))

        new_id = response.json()["id"]
        self.assertEqual(self.call("DELETE", reverse("api_api_key", kwargs={"key_id": new_id}), key).status_code, 204)
        self.assertIsNotNone(APIKey.objects.get(id=new_id).revoked_at)

    def test_users_cannot_see_or_revoke_other_users_keys(self):
        other = User.objects.create_user(username="other")
        _make_key(other, ["machines:read"])
        other_id = APIKey.objects.get(user=other).id
        key = _make_key(self.user, ["api_keys:read", "api_keys:write"])
        self.assertEqual(len(self.call("GET", reverse("api_api_keys"), key).json()["api_keys"]), 1)
        self.assertEqual(self.call("DELETE", reverse("api_api_key", kwargs={"key_id": other_id}), key).status_code, 404)

    def test_non_superusers_cannot_grant_audit_log_access(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse("create_api_key"), {"name": "x", "permissions": ["audit_log:read"]})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(APIKey.objects.exists())
        self.assertNotContains(self.client.get(reverse("api_keys")), 'value="audit_log:read"', status_code=200)


class AuditLogAPITests(APITestCase):
    def test_only_superusers_can_read_the_audit_log(self):
        user_key = _make_key(self.user, ["audit_log:read"])  # e.g. granted before a demotion
        response = self.call("GET", reverse("api_audit_log"), user_key)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.last_event().outcome, "denied")

        admin_without_scope = _make_key(self.admin, ["machines:read"])
        self.assertEqual(self.call("GET", reverse("api_audit_log"), admin_without_scope).status_code, 403)

    def test_superusers_can_read_and_filter_the_audit_log(self):
        admin_key = _make_key(self.admin, ["audit_log:read", "machines:read"])
        self.call("GET", reverse("api_machines"), admin_key)
        self.client.force_login(self.user)
        self.client.get(reverse("index"))

        response = self.call("GET", reverse("api_audit_log"), admin_key)
        self.assertEqual(response.status_code, 200)
        actions = [e["action"] for e in response.json()["entries"]]
        self.assertEqual(actions[:2], ["dashboard.viewed", "machine.list_viewed"])

        response = self.call("GET", reverse("api_audit_log") + "?source=api&action_prefix=machine.", admin_key)
        entries = response.json()["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["actor"], "api-admin")
        self.assertIsNotNone(entries[0]["api_key_id"])

        # Reading the audit log is itself audited.
        self.assertEqual(self.last_event().action, "audit_log.viewed")

        response = self.call("GET", reverse("api_audit_log_entry", kwargs={"entry_id": entries[0]["id"]}), admin_key)
        self.assertEqual(response.json()["description"], "Listed machines")

    def test_pagination(self):
        for i in range(5):
            AuditLog.objects.create(action="test.event", description=str(i), ipaddr="1.1.1.1")
        admin_key = _make_key(self.admin, ["audit_log:read"])
        page = self.call("GET", reverse("api_audit_log") + "?action=test.event&limit=2", admin_key).json()
        self.assertEqual([e["description"] for e in page["entries"]], ["4", "3"])
        page = self.call("GET", reverse("api_audit_log") + f"?action=test.event&limit=2&before={page['next_before']}", admin_key).json()
        self.assertEqual([e["description"] for e in page["entries"]], ["2", "1"])

    def test_the_audit_log_cannot_be_changed_through_the_api(self):
        entry = AuditLog.objects.create(action="test.event", description="original", ipaddr="1.1.1.1")
        admin_key = _make_key(self.admin, sorted(VALID_PERMISSIONS))
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            for url in (reverse("api_audit_log"), reverse("api_audit_log_entry", kwargs={"entry_id": entry.id})):
                with self.subTest(method=method, url=url):
                    response = self.call(method, url, admin_key, {"description": "tampered"})
                    self.assertEqual(response.status_code, 405)
        attempt = self.last_event()
        self.assertEqual(attempt.action, "request.method_not_allowed")
        self.assertIn("DELETE request to /api/v1/audit-log/", attempt.description)
        entry.refresh_from_db()
        self.assertEqual(entry.description, "original")
        self.assertTrue(AuditLog.objects.filter(id=entry.id).exists())


class MCPTestCase(APITestCase):
    DEPLOYMENT = {
        "deployment": {"name": "web-deployment"}, "containers": [], "service_ports": [], "pods": [],
        "service_name": None, "service_cluster_ip": None, "public_routes_status": "available",
    }

    def rpc(self, method, params=None, key=None, message_id=1, **extra):
        message = {"jsonrpc": "2.0", "method": method}
        if message_id is not None:
            message["id"] = message_id
        if params is not None:
            message["params"] = params
        if key:
            extra["HTTP_AUTHORIZATION"] = f"Bearer {key}"
        return self.client.post("/mcp", data=message, content_type="application/json", **extra)

    def tool_names(self, key):
        return {tool["name"] for tool in self.rpc("tools/list", key=key).json()["result"]["tools"]}


class MCPServerTests(MCPTestCase):

    def test_requires_an_api_key(self):
        response = self.rpc("tools/list")
        self.assertEqual(response.status_code, 401)
        self.assertTrue(response["WWW-Authenticate"].startswith("Bearer resource_metadata="))
        entry = self.last_event()
        self.assertEqual((entry.source, entry.outcome), ("mcp", "denied"))

    def test_initialize_negotiates_and_is_audited(self):
        key = _make_key(self.user, ["deployments:read"])
        result = self.rpc("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "claude-code", "version": "2.0"},
        }, key=key).json()["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertIn("tools", result["capabilities"])
        entry = self.last_event()
        self.assertEqual((entry.action, entry.source, entry.user), ("mcp.connected", "mcp", self.user))
        self.assertEqual(entry.description, "Connected MCP client claude-code")

        unknown = self.rpc("initialize", {"protocolVersion": "1999-01-01"}, key=key).json()["result"]
        self.assertEqual(unknown["protocolVersion"], "2025-11-25")

    def test_notifications_are_accepted_without_a_log_entry(self):
        key = _make_key(self.user, ["deployments:read"])
        before = AuditLog.objects.count()
        response = self.rpc("notifications/initialized", key=key, message_id=None)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(AuditLog.objects.count(), before)

    def test_tools_are_filtered_by_permission(self):
        read_only = self.tool_names(_make_key(self.user, ["deployments:read"]))
        self.assertIn("get_deployment", read_only)
        self.assertNotIn("delete_deployment", read_only)
        self.assertNotIn("list_machines", read_only)
        self.assertIn("whoami", read_only)

        self.assertEqual(
            self.tool_names(_make_key(self.user, ["restart_deployment"])),
            {"whoami", "restart_deployment"},
        )
        self.assertNotIn("list_audit_log", self.tool_names(_make_key(self.user, ["audit_log:read"])))
        self.assertIn("list_audit_log", self.tool_names(_make_key(self.admin, ["audit_log:read"])))

    def test_tool_definitions_are_valid(self):
        tools = self.rpc("tools/list", key=_make_key(self.admin, sorted(VALID_PERMISSIONS))).json()["result"]["tools"]
        self.assertGreater(len(tools), 50)
        for tool in tools:
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertTrue(set(schema["required"]) <= set(schema["properties"]), tool["name"])
        by_name = {tool["name"]: tool for tool in tools}
        self.assertTrue(by_name["get_deployment"]["annotations"]["readOnlyHint"])
        self.assertTrue(by_name["delete_deployment"]["annotations"]["destructiveHint"])

    @patch("console.api.views.deployment_details")
    def test_tool_call_runs_the_api_and_logs_its_event(self, details):
        details.return_value = self.DEPLOYMENT
        key = _make_key(self.user, ["deployments:read"])
        before = AuditLog.objects.count()
        result = self.rpc("tools/call", {
            "name": "get_deployment", "arguments": {"namespace": "prod", "deployment": "web-deployment"},
        }, key=key).json()["result"]

        self.assertFalse(result.get("isError"))
        self.assertEqual(result["structuredContent"]["deployment"]["name"], "web-deployment")
        details.assert_called_once_with("prod", "web-deployment")
        self.assertEqual(AuditLog.objects.count(), before + 1)  # one event per call, not two
        entry = self.last_event()
        self.assertEqual(
            (entry.action, entry.description, entry.source, entry.user, entry.target_id),
            ("deployment.viewed", "Viewed deployment web-deployment in prod", "mcp", self.user, "prod/web-deployment"),
        )
        self.assertEqual(entry.metadata["mcp_tool"], "get_deployment")
        self.assertEqual(entry.api_key.permissions, ["deployments:read"])

    def test_tool_call_without_permission_is_denied(self):
        key = _make_key(self.user, ["deployments:read"])
        result = self.rpc("tools/call", {
            "name": "delete_deployment", "arguments": {"namespace": "prod", "deployment": "web-deployment"},
        }, key=key).json()["result"]
        self.assertTrue(result["isError"])
        self.assertIn("403", result["content"][0]["text"])
        entry = self.last_event()
        self.assertEqual((entry.action, entry.outcome, entry.source), ("deployment.deleted", "denied", "mcp"))

    def test_audit_log_tool_needs_a_superuser(self):
        result = self.rpc("tools/call", {"name": "list_audit_log", "arguments": {}},
                          key=_make_key(self.user, ["audit_log:read"])).json()["result"]
        self.assertTrue(result["isError"])

        result = self.rpc("tools/call", {"name": "list_audit_log", "arguments": {"limit": 5, "source": "mcp"}},
                          key=_make_key(self.admin, ["audit_log:read"])).json()["result"]
        self.assertFalse(result.get("isError"))
        self.assertTrue(all(e["source"] == "mcp" for e in result["structuredContent"]["entries"]))
        self.assertEqual(self.last_event().action, "audit_log.viewed")

    def test_body_arguments_and_text_results(self):
        key = _make_key(self.user, ["machines:read", "machines:write", "deployments:read"])
        result = self.rpc("tools/call", {"name": "add_machine", "arguments": {
            "name": "box", "hostport": "10.0.0.2:8000", "secret_key": "daemon-secret",
        }}, key=key).json()["result"]
        self.assertEqual(result["structuredContent"]["name"], "box")
        self.assertEqual(self.last_event().action, "machine.created")
        self.assertNotIn("daemon-secret", str(self.last_event().metadata))

        result = self.rpc("tools/call", {"name": "remove_machine", "arguments": {"machine": "box"}}, key=key).json()["result"]
        self.assertEqual(result["structuredContent"], {"ok": True})

        with patch("console.api.views.stream_pod_logs", return_value=iter([b"line 1\n", b"line 2\n"])) as logs:
            result = self.rpc("tools/call", {"name": "get_pod_logs", "arguments": {
                "namespace": "prod", "pod": "web-1", "tail_lines": 5,
            }}, key=key).json()["result"]
        self.assertEqual(result["content"][0]["text"], "line 1\nline 2\n")
        logs.assert_called_once_with("prod", "web-1", tail_lines=5, follow=False)

    def test_bad_calls(self):
        key = _make_key(self.user, ["deployments:read"])
        response = self.rpc("tools/call", {"name": "nope", "arguments": {}}, key=key).json()
        self.assertEqual(response["error"]["code"], -32602)

        result = self.rpc("tools/call", {"name": "get_deployment", "arguments": {"namespace": "prod"}}, key=key).json()["result"]
        self.assertTrue(result["isError"])
        self.assertIn("deployment", result["content"][0]["text"])
        self.assertEqual(self.last_event().action, "mcp.tool_call_rejected")

        result = self.rpc("tools/call", {"name": "get_deployment", "arguments": {
            "namespace": "prod", "deployment": "../../machines",
        }}, key=key).json()["result"]
        self.assertTrue(result["isError"])

        self.assertEqual(self.rpc("resources/list", key=key).json()["error"]["code"], -32601)
        self.assertEqual(self.client.get("/mcp/", HTTP_AUTHORIZATION=f"Bearer {key}").status_code, 405)
        # Any site may call it (CORS); a credential is still required.
        cross_site = self.rpc("ping", key=key, HTTP_ORIGIN="https://claude.ai")
        self.assertEqual((cross_site.status_code, cross_site["Access-Control-Allow-Origin"]), (200, "*"))
        self.assertEqual(self.rpc("ping", HTTP_ORIGIN="https://claude.ai").status_code, 401)
        preflight = self.client.options("/mcp", HTTP_ORIGIN="https://claude.ai")
        self.assertEqual(preflight.status_code, 204)
        self.assertIn("Authorization", preflight["Access-Control-Allow-Headers"])
        self.assertEqual(self.rpc("ping", key=key, HTTP_MCP_PROTOCOL_VERSION="2000-01-01").status_code, 400)
        self.assertEqual(self.rpc("ping", key=key).json()["result"], {})


class OAuthTestCase(MCPTestCase):
    REDIRECT = "https://app.example/callback"

    def setUp(self):
        super().setUp()
        self.verifier = "v" * 64
        digest = hashlib.sha256(self.verifier.encode()).digest()
        self.challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    def register(self, **overrides):
        body = {"client_name": "Test App", "redirect_uris": [self.REDIRECT], "token_endpoint_auth_method": "none"}
        body.update(overrides)
        return self.client.post("/oauth/register", data=body, content_type="application/json")

    def authorize_params(self, client_id, **overrides):
        params = {
            "response_type": "code", "client_id": client_id, "redirect_uri": self.REDIRECT,
            "state": "xyz", "code_challenge": self.challenge, "code_challenge_method": "S256",
            "resource": "http://testserver/mcp", "scope": "deployments:read machines:read",
        }
        params.update(overrides)
        return params

    def approve(self, client_id, permissions=("deployments:read",), **overrides):
        self.client.force_login(self.user)
        data = {**self.authorize_params(client_id, **overrides), "decision": "approve",
                "permissions": list(permissions)}
        response = self.client.post("/oauth/authorize", data=data)
        self.assertEqual(response.status_code, 302, getattr(response, "content", b"")[:300])
        query = dict(parse_qsl(urlsplit(response["Location"]).query))
        return query

    def exchange(self, client_id, code, **overrides):
        data = {"grant_type": "authorization_code", "code": code, "client_id": client_id,
                "redirect_uri": self.REDIRECT, "code_verifier": self.verifier}
        data.update(overrides)
        return self.client.post("/oauth/token", data=data)

    def connect(self, permissions=("deployments:read",)):
        client_id = self.register().json()["client_id"]
        code = self.approve(client_id, permissions)["code"]
        self.client.logout()
        tokens = self.exchange(client_id, code).json()
        return client_id, tokens

class OAuthTests(OAuthTestCase):
    def test_discovery(self):
        response = self.rpc("tools/list")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response["WWW-Authenticate"],
            'Bearer resource_metadata="http://testserver/.well-known/oauth-protected-resource/mcp"',
        )
        resource = self.client.get("/.well-known/oauth-protected-resource/mcp").json()
        self.assertEqual(resource["resource"], "http://testserver/mcp")
        self.assertEqual(resource["authorization_servers"], ["http://testserver"])
        server = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual(server["issuer"], "http://testserver")
        self.assertEqual(server["token_endpoint"], "http://testserver/oauth/token")
        self.assertEqual(server["code_challenge_methods_supported"], ["S256"])
        self.assertIn("deployments:read", server["scopes_supported"])

    def test_registration(self):
        response = self.register()
        self.assertEqual(response.status_code, 201)
        self.assertNotIn("client_secret", response.json())
        self.assertEqual(self.last_event().action, "oauth.client_registered")

        confidential = self.register(token_endpoint_auth_method="client_secret_basic").json()
        self.assertTrue(confidential["client_secret"])
        self.assertTrue(self.register(redirect_uris=["http://localhost:4567/cb"]).status_code == 201)
        for bad in (["http://evil.example/cb"], ["https://a.example/cb#frag"], [], "nope", ["javascript:alert(1)"]):
            self.assertEqual(self.register(redirect_uris=bad).status_code, 400, bad)

    def test_full_flow(self):
        client_id = self.register().json()["client_id"]

        response = self.client.get("/oauth/authorize", self.authorize_params(client_id))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/login/?next="))

        self.client.force_login(self.user)
        page = self.client.get("/oauth/authorize", self.authorize_params(client_id))
        self.assertContains(page, "Connect Test App?")
        self.assertContains(page, "app.example")
        self.assertNotContains(page, 'value="audit_log:read"')  # not a superuser
        self.assertEqual(self.last_event().action, "oauth.consent_viewed")

        query = self.approve(client_id, ["deployments:read", "audit_log:read"])
        self.assertEqual((query["state"], query["iss"]), ("xyz", "http://testserver"))
        self.client.logout()

        response = self.exchange(client_id, query["code"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        tokens = response.json()
        self.assertEqual(tokens["scope"], "deployments:read")  # audit_log:read was dropped
        connection = APIKey.objects.get(oauth_client__client_id=client_id)
        self.assertEqual((connection.user, connection.permissions), (self.user, ["deployments:read"]))
        entry = self.last_event()
        self.assertEqual((entry.action, entry.user, entry.api_key), ("oauth.connected", self.user, connection))

        # The code works once; replaying it revokes the tokens it bought.
        self.assertEqual(self.exchange(client_id, query["code"]).json()["error"], "invalid_grant")
        self.assertEqual(self.rpc("tools/list", key=tokens["access_token"]).status_code, 401)

    @patch("console.api.views.deployment_details")
    def test_access_token_works_on_mcp_only(self, details):
        details.return_value = self.DEPLOYMENT
        _client_id, tokens = self.connect()
        access = tokens["access_token"]

        self.assertIn("get_deployment", self.tool_names(access))
        self.assertNotIn("delete_deployment", self.tool_names(access))
        result = self.rpc("tools/call", {
            "name": "get_deployment", "arguments": {"namespace": "prod", "deployment": "web-deployment"},
        }, key=access).json()["result"]
        self.assertFalse(result.get("isError"))
        entry = self.last_event()
        self.assertEqual((entry.action, entry.source, entry.user), ("deployment.viewed", "mcp", self.user))
        self.assertTrue(entry.api_key.is_oauth_connection)

        self.assertEqual(self.call("GET", reverse("api_me"), access).status_code, 401)

    def test_refresh_rotates_and_detects_reuse(self):
        client_id, tokens = self.connect()
        refresh = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": tokens["refresh_token"]}
        new = self.client.post("/oauth/token", data=refresh).json()
        self.assertNotEqual(new["access_token"], tokens["access_token"])
        self.assertEqual(self.rpc("ping", key=tokens["access_token"]).status_code, 401)
        self.assertEqual(self.rpc("ping", key=new["access_token"]).status_code, 200)

        reused = self.client.post("/oauth/token", data=refresh)
        self.assertEqual(reused.json()["error"], "invalid_grant")
        self.assertEqual(self.rpc("ping", key=new["access_token"]).status_code, 401)

    def test_rejected_authorization_requests(self):
        client_id = self.register().json()["client_id"]
        self.client.force_login(self.user)

        page = self.client.get("/oauth/authorize", self.authorize_params(client_id, redirect_uri="https://evil.example/cb"))
        self.assertEqual(page.status_code, 400)  # shown, never redirected
        page = self.client.get("/oauth/authorize", self.authorize_params("unknown"))
        self.assertEqual(page.status_code, 400)

        for overrides, error in (
            ({"code_challenge_method": "plain"}, "invalid_request"),
            ({"code_challenge": ""}, "invalid_request"),
            ({"response_type": "token"}, "unsupported_response_type"),
            ({"resource": "https://other.example/mcp"}, "invalid_target"),
        ):
            response = self.client.get("/oauth/authorize", self.authorize_params(client_id, **overrides))
            self.assertEqual(response.status_code, 302, overrides)
            self.assertEqual(dict(parse_qsl(urlsplit(response["Location"]).query))["error"], error)

        response = self.client.post("/oauth/authorize", {**self.authorize_params(client_id), "decision": "deny"})
        self.assertEqual(dict(parse_qsl(urlsplit(response["Location"]).query))["error"], "access_denied")
        self.assertEqual(self.last_event().action, "oauth.denied")

        code = self.approve(client_id)["code"]
        response = self.exchange(client_id, code, code_verifier="w" * 64)
        self.assertEqual(response.json()["error"], "invalid_grant")
        # A failed exchange burns the code.
        self.assertEqual(self.exchange(client_id, code).json()["error"], "invalid_grant")

    def test_confidential_client_must_authenticate(self):
        registered = self.register(token_endpoint_auth_method="client_secret_basic").json()
        client_id, secret = registered["client_id"], registered["client_secret"]
        code = self.approve(client_id)["code"]
        self.client.logout()
        self.assertEqual(self.exchange(client_id, code).status_code, 401)

        code = self.approve(client_id)["code"]
        basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
        response = self.client.post("/oauth/token", data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.REDIRECT,
            "code_verifier": self.verifier,
        }, HTTP_AUTHORIZATION=f"Basic {basic}")
        self.assertEqual(response.status_code, 200)

    def test_disconnect_and_revoke(self):
        client_id, tokens = self.connect()
        connection = APIKey.objects.get(oauth_client__client_id=client_id)

        self.client.force_login(self.user)
        page = self.client.get(reverse("console_settings") + "?tab=connected_apps")
        self.assertContains(page, "Test App")
        api_keys_page = self.client.get(reverse("console_settings") + "?tab=api_keys")
        self.assertNotContains(api_keys_page, "Test App")

        response = self.client.post(reverse("disconnect_app", kwargs={"key_id": connection.id}))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.last_event().description, "Disconnected Test App")
        self.assertEqual(self.rpc("ping", key=tokens["access_token"]).status_code, 401)
        refresh = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": tokens["refresh_token"]}
        self.assertEqual(self.client.post("/oauth/token", data=refresh).status_code, 400)

        _client_id, tokens = self.connect()
        response = self.client.post("/oauth/revoke", data={"client_id": _client_id, "token": tokens["access_token"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.rpc("ping", key=tokens["access_token"]).status_code, 401)

    def test_secrets_never_reach_the_audit_log(self):
        client_id, tokens = self.connect()
        refresh = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": tokens["refresh_token"]}
        self.client.post("/oauth/token", data=refresh)
        dump = json.dumps([
            [e.description, e.metadata, e.target_id] for e in AuditLog.objects.all()
        ])
        for secret in (tokens["access_token"], tokens["refresh_token"], self.verifier, "mdc_"):
            self.assertNotIn(secret, dump)


class OAuthLimitAndAdminTests(OAuthTestCase):
    def test_registration_stops_at_the_limit(self):
        with self.settings(OAUTH_MAX_REGISTERED_APPS=2):
            self.assertEqual(self.register().status_code, 201)
            self.assertEqual(self.register().status_code, 201)
            blocked = self.register()
            self.assertEqual(blocked.status_code, 403)
            self.assertEqual(blocked.json()["error"], "registration_limit_reached")
            entry = self.last_event()
            self.assertEqual((entry.action, entry.outcome), ("oauth.client_registered", "denied"))
            self.assertEqual(OAuthClient.objects.count(), 2)

            OAuthClient.objects.first().delete()
            self.assertEqual(self.register().status_code, 201)

    def test_admin_can_delete_apps_and_connections(self):
        client_id, tokens = self.connect()
        app = OAuthClient.objects.get(client_id=client_id)
        connection = APIKey.objects.get(oauth_client=app)
        self.client.force_login(self.admin)

        self.assertContains(self.client.get(reverse("admin:console_oauthclient_changelist")), "Test App")
        self.assertContains(self.client.get(reverse("admin:console_oauthconnection_changelist")), "Test App")
        self.assertEqual(self.client.get(reverse("admin:console_oauthclient_add")).status_code, 403)
        page = self.client.get(reverse("admin:console_oauthclient_change", args=[app.pk]))
        self.assertNotContains(page, app.client_secret_hash or "never-present")

        # Disconnect keeps the record; delete removes it and its tokens.
        self.client.post(reverse("admin:console_oauthconnection_changelist"), {
            "action": "disconnect", "_selected_action": [connection.pk],
        })
        connection.refresh_from_db()
        self.assertIsNotNone(connection.revoked_at)
        self.assertEqual(self.last_event().action, "oauth.disconnected")

        response = self.client.post(
            reverse("admin:console_oauthconnection_delete", args=[connection.pk]), {"post": "yes"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(APIKey.objects.filter(pk=connection.pk).exists())
        self.assertFalse(OAuthToken.objects.filter(api_key_id=connection.pk).exists())
        entry = self.last_event()
        self.assertEqual(entry.action, "oauth.connection_deleted")
        self.assertIn("Test App for api-user", entry.description)

        # Deleting an app removes everyone's connections to it.
        _client_id, tokens = self.connect()
        app = OAuthClient.objects.get(client_id=_client_id)
        self.client.force_login(self.admin)
        response = self.client.post(reverse("admin:console_oauthclient_changelist"), {
            "action": "delete_selected", "_selected_action": [app.pk], "post": "yes",
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(OAuthClient.objects.filter(pk=app.pk).exists())
        self.assertFalse(APIKey.objects.filter(oauth_client_id=app.pk).exists())
        entry = self.last_event()
        self.assertEqual(entry.action, "oauth.app_deleted")
        self.assertEqual(entry.description, "Deleted 1 OAuth app (Test App) and 1 connection")
        self.assertEqual(self.rpc("ping", key=tokens["access_token"]).status_code, 401)


class OAuthConsentCSRFTests(OAuthTestCase):
    def test_consent_form_passes_csrf_like_a_browser(self):
        """Browsers send "Origin: null" on a form POST from a no-referrer page,
        which fails Django's CSRF check; the consent page must not use it."""
        from django.test import Client
        client_id = self.register().json()["client_id"]
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.user)
        page = browser.get("/oauth/authorize", self.authorize_params(client_id))
        self.assertNotContains(page, "no-referrer")
        token = page.context["csrf_token"]

        data = {**self.authorize_params(client_id), "decision": "approve",
                "permissions": ["deployments:read"], "csrfmiddlewaretoken": str(token)}
        response = browser.post("/oauth/authorize", data, HTTP_ORIGIN="http://testserver")
        self.assertEqual(response.status_code, 302)
        self.assertIn("code=", response["Location"])

        refused = browser.post("/oauth/authorize", data, HTTP_ORIGIN="null")
        self.assertEqual(refused.status_code, 403)  # what the old page triggered


class AdminTimezoneTests(TestCase):
    def setUp(self):
        from datetime import datetime, timezone as dt_timezone
        from .models import AuditLog

        self.admin = User.objects.create_superuser(username="tz-admin", password="pw")
        self.client.force_login(self.admin)
        entry = AuditLog.objects.create(actor="someone", description="Did a thing")
        AuditLog.objects.filter(pk=entry.pk).update(
            timestamp=datetime(2026, 1, 15, 12, 0, tzinfo=dt_timezone.utc),
        )
        self.entry = entry

    def test_audit_log_uses_the_browser_time_zone(self):
        self.client.cookies["admin_tz"] = "America/New_York"
        page = self.client.get(reverse("admin:console_auditlog_changelist"))
        self.assertContains(page, "Jan. 15, 2026, 7 a.m. EST")
        detail = self.client.get(reverse("admin:console_auditlog_change", args=[self.entry.pk]))
        self.assertContains(detail, "Jan. 15, 2026, 7 a.m. EST")
        self.assertContains(detail, "[2026-01-15 07:00:00 EST] someone")

    def test_without_the_cookie_times_are_utc_and_labelled(self):
        page = self.client.get(reverse("admin:console_auditlog_changelist"))
        self.assertContains(page, "Jan. 15, 2026, noon UTC")

    def test_an_unknown_zone_falls_back_to_utc(self):
        self.client.cookies["admin_tz"] = "Not/AZone"
        page = self.client.get(reverse("admin:console_auditlog_changelist"))
        self.assertContains(page, "Jan. 15, 2026, noon UTC")

    def test_editable_date_and_time_fields_name_the_zone(self):
        from django.contrib.sessions.models import Session
        from django.utils import timezone as dj_timezone
        from datetime import timedelta

        session = Session.objects.create(
            session_key="k" * 32, session_data="", expire_date=dj_timezone.now() + timedelta(days=1),
        )
        self.client.cookies["admin_tz"] = "Asia/Tokyo"
        page = self.client.get(reverse("admin:sessions_session_change", args=[session.pk]))
        self.assertContains(page, '<span class="timezonewarning">JST</span>', html=True)

    def test_the_rest_of_the_console_stays_in_utc(self):
        from django.http import HttpResponse
        from django.test import RequestFactory
        from django.utils import timezone as dj_timezone
        from .admin_timezone import AdminTimezoneMiddleware

        seen = []
        middleware = AdminTimezoneMiddleware(
            lambda request: seen.append(dj_timezone.get_current_timezone_name()) or HttpResponse()
        )
        factory = RequestFactory()
        factory.cookies["admin_tz"] = "Asia/Tokyo"
        middleware(factory.get("/"))
        middleware(factory.get(reverse("admin:index")))
        self.assertEqual(seen, ["UTC", "Asia/Tokyo"])
        self.assertEqual(dj_timezone.get_current_timezone_name(), "UTC")


from datetime import timedelta as _timedelta  # noqa: E402

from django.test import override_settings  # noqa: E402
from django.utils import timezone as _tz  # noqa: E402

from .models import ProxySession  # noqa: E402


@override_settings(PROXY_HOSTPORT="proxy.example:7000", PROXY_SESSION_CLAIM_SECONDS=60)
class ProxySessionClaimTokenTests(APITestCase):
    """Shell sessions can only be claimed through the proxy with their one-time token."""

    def setUp(self):
        super().setUp()
        self.machine = Machine.objects.create(name="box", hostport="10.0.0.2:8000", secret_key="daemon-secret")

    def test_shell_page_holds_a_token_whose_hash_is_stored(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("shell", kwargs={"machine_name": "box"}))
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        session = ProxySession.objects.get()
        url = response.context["websocket_url"]
        self.assertTrue(url.startswith("ws://proxy.example:7000/?token="))
        token = url.split("token=", 1)[1]
        self.assertGreaterEqual(len(token), 40)
        self.assertEqual(session.claim_token_hash, hashlib.sha256(token.encode()).hexdigest())
        self.assertNotIn(token, str(session.__dict__))

    def test_each_shell_session_gets_its_own_token(self):
        first = ProxySession.new_claim_token()
        second = ProxySession.new_claim_token()
        self.assertNotEqual(first, second)

    def test_api_returns_the_token_once_and_never_lists_it(self):
        key = _make_key(self.user, ["shell"])
        url = reverse("api_machine_shell_sessions", kwargs={"machine_name": "box"})
        created = self.call("POST", url, key, {}).json()
        token = created["claim_token"]
        self.assertEqual(created["websocket_url"], f"ws://proxy.example:7000/?token={token}")
        self.assertEqual(created["claim_within_seconds"], 60)
        self.assertEqual(
            ProxySession.objects.get(session_id=created["session_id"]).claim_token_hash,
            hashlib.sha256(token.encode()).hexdigest(),
        )
        listing = self.call("GET", url, key)
        self.assertNotIn(token, listing.content.decode())
        self.assertNotIn(token, str(self.last_event().metadata))
        self.assertNotIn(token, str(AuditLog.objects.filter(action__contains="shell").values()))

    def test_expired_unclaimed_sessions_are_cleaned_up_but_claimed_ones_stay(self):
        old = _tz.now() - _timedelta(seconds=61)
        stale = ProxySession.objects.create(session_id="stale", machine=self.machine, proxy_url="x", initial_req_is_http=True)
        live = ProxySession.objects.create(session_id="live", machine=self.machine, proxy_url="x", initial_req_is_http=True, claimed=True)
        ProxySession.objects.filter(pk__in=[stale.pk, live.pk]).update(created_at=old)
        self.client.force_login(self.user)
        self.client.get(reverse("shell", kwargs={"machine_name": "box"}))
        remaining = set(ProxySession.objects.values_list("session_id", flat=True))
        self.assertNotIn("stale", remaining)
        self.assertIn("live", remaining)

    def test_pending_shell_does_not_block_vm_sessions_but_a_live_vm_session_does(self):
        from .ops import OperationError
        from .shell_views import create_shell_session
        from .vm_views import create_vm_session

        create_shell_session(self.machine)
        vm = create_vm_session(self.machine, "vm1")
        self.assertEqual(vm.claim_token_hash, "")
        with self.assertRaises(OperationError):
            create_vm_session(self.machine, "vm2")
        ProxySession.objects.filter(pk=vm.pk).update(created_at=_tz.now() - _timedelta(seconds=61))
        create_vm_session(self.machine, "vm2")  # the expired one no longer blocks


ENGINE_URL = "console.automation_views.automation_engine_url"
ENGINE_REQUEST = "console.automation_views.requests.request"
SLACK = {"type": "slack", "conversation_id": "C1", "message": "hi"}


def _engine_reply(request, status):
    request.return_value = SimpleNamespace(status_code=status, text="{}", json=lambda: {})


def _stored_automation(automation_id, actions, trigger=None, **extra):
    from .automation_schema import clean_definition, split_webhook_token
    data = clean_definition(
        {"name": automation_id, "trigger": trigger or {"type": "manual"}, "actions": actions},
        automation_id=automation_id,
    )
    token = split_webhook_token(data)
    Automation.objects.create(automation_id=automation_id, json_data={**data, "enabled": False, "runs": [], **extra})
    return token


@patch(ENGINE_URL, "http://engine")
@patch(ENGINE_REQUEST)
class AutomationActionPermissionTests(MCPTestCase):
    """automations:write alone must not let a key make the engine change deployments or VMs."""

    SET_ENV = {"type": "deployment.set_env", "namespace": "prod", "deployment": "web", "name": "X", "value": "1"}
    VM_POWER = {"type": "vm.power", "machine": "box", "vm": "vm1", "operation": "stop"}
    RESTART = {"type": "deployment.restart", "namespace": "prod", "deployment": "web"}

    def body(self, *actions):
        return {"name": "a", "trigger": {"type": "manual"}, "actions": list(actions)}

    def test_create_needs_the_action_permissions(self, request):
        _engine_reply(request, 201)
        url = reverse("api_automations")
        write_only = _make_key(self.user, ["automations:write"])
        for action, needed in ((self.SET_ENV, "deployments:write"), (self.VM_POWER, "vms:write"),
                               (self.RESTART, "deployments:write or restart_deployment")):
            response = self.call("POST", url, write_only, self.body(SLACK, action))
            self.assertEqual(response.status_code, 403, response.content)
            self.assertIn(f"{needed} (for {action['type']})", response.json()["error"])
            self.assertEqual(self.last_event().outcome, "denied")
        request.assert_not_called()
        # version 1 bodies are checked too (they only offer notifications)
        self.assertEqual(self.call("POST", url, write_only, self.body(SLACK)).status_code, 201)

        both = self.call("POST", url, write_only, self.body(self.SET_ENV, self.VM_POWER))
        self.assertIn("deployments:write (for deployment.set_env); vms:write (for vm.power)", both.json()["error"])

        allowed = _make_key(self.user, ["automations:write", "deployments:write", "vms:write"])
        self.assertEqual(self.call("POST", url, allowed, self.body(self.SET_ENV, self.VM_POWER)).status_code, 201)
        restart_only = _make_key(self.user, ["automations:write", "restart_deployment"])
        self.assertEqual(self.call("POST", url, restart_only, self.body(self.RESTART)).status_code, 201)
        self.assertEqual(self.call("POST", url, restart_only, self.body(self.SET_ENV)).status_code, 403)

    def test_update_needs_the_action_permissions(self, request):
        _engine_reply(request, 200)
        _stored_automation("a1", [SLACK])
        url = reverse("api_automation", kwargs={"automation_id": "a1"})
        response = self.call("PUT", url, _make_key(self.user, ["automations:write"]), self.body(self.SET_ENV))
        self.assertEqual(response.status_code, 403)
        request.assert_not_called()
        allowed = _make_key(self.user, ["automations:write", "deployments:write"])
        self.assertEqual(self.call("PUT", url, allowed, self.body(self.SET_ENV)).status_code, 200)

    def test_run_and_enable_need_the_action_permissions(self, request):
        _engine_reply(request, 202)
        _stored_automation("a1", [self.VM_POWER])
        write_only = _make_key(self.user, ["automations:write"])
        run = reverse("api_automation_run", kwargs={"automation_id": "a1"})
        self.assertEqual(self.call("POST", run, write_only, {}).status_code, 403)
        self.assertEqual(self.call("POST", run, write_only, {"dry_run": True}).status_code, 403)
        enable = reverse("api_automation_enable", kwargs={"automation_id": "a1"})
        self.assertEqual(self.call("POST", enable, write_only).status_code, 403)
        request.assert_not_called()
        # disabling only takes power away
        _engine_reply(request, 200)
        disable = reverse("api_automation_disable", kwargs={"automation_id": "a1"})
        self.assertEqual(self.call("POST", disable, write_only).status_code, 200)
        allowed = _make_key(self.user, ["automations:write", "vms:write"])
        _engine_reply(request, 202)
        self.assertEqual(self.call("POST", run, allowed, {}).status_code, 202)
        _engine_reply(request, 200)
        self.assertEqual(self.call("POST", enable, allowed).status_code, 200)

    def test_enabling_another_automation_needs_its_permissions(self, request):
        _engine_reply(request, 201)
        _stored_automation("stopper", [{"type": "deployment.stop", "namespace": "prod", "deployment": "web"}])
        toggle = {"type": "automation.toggle", "automation_id": "stopper", "operation": "enable"}
        write_only = _make_key(self.user, ["automations:write"])
        response = self.call("POST", reverse("api_automations"), write_only, self.body(toggle))
        self.assertEqual(response.status_code, 403)
        self.assertIn("deployment.stop in automation stopper", response.json()["error"])
        disable = {**toggle, "operation": "disable"}
        self.assertEqual(self.call("POST", reverse("api_automations"), write_only, self.body(disable)).status_code, 201)

    def test_mcp_tools_are_checked_too(self, request):
        _engine_reply(request, 201)
        _stored_automation("a1", [self.SET_ENV])
        key = _make_key(self.user, ["automations:write"])
        for name, arguments in (
            ("create_automation", self.body(self.SET_ENV)),
            ("update_automation", {"automation_id": "a1", **self.body(self.SET_ENV)}),
            ("run_automation", {"automation_id": "a1"}),
            ("enable_automation", {"automation_id": "a1"}),
        ):
            result = self.rpc("tools/call", {"name": name, "arguments": arguments}, key=key).json()["result"]
            self.assertTrue(result["isError"], name)
            self.assertIn("deployments:write", result["content"][0]["text"])
        request.assert_not_called()

    def test_signed_in_people_are_not_limited_by_key_permissions(self, request):
        _engine_reply(request, 201)
        self.client.force_login(self.user)
        response = self.client.post(reverse("create_automation"), {"definition": json.dumps(self.body(self.SET_ENV))})
        self.assertEqual(response.status_code, 302)


@patch(ENGINE_URL, "http://engine")
@patch(ENGINE_REQUEST)
class AutomationWebhookTokenTests(MCPTestCase):

    def test_token_is_returned_once_and_never_read_back(self, request):
        _engine_reply(request, 201)
        key = _make_key(self.user, ["automations:read", "automations:write"])
        created = self.call("POST", reverse("api_automations"), key, {
            "name": "hook", "trigger": {"type": "webhook"}, "actions": [SLACK],
        })
        self.assertEqual(created.status_code, 201, created.content)
        token = created.json()["trigger"]["token"]
        sent = request.call_args.kwargs["json"]
        self.assertEqual(sent["trigger"], {"type": "webhook", "token_hash": hashlib.sha256(token.encode()).hexdigest()})
        Automation.objects.create(automation_id=sent["id"], json_data={**sent, "runs": []})

        token_hash = sent["trigger"]["token_hash"]
        reads = [
            self.call("GET", reverse("api_automations"), key).content.decode(),
            self.call("GET", reverse("api_automation", kwargs={"automation_id": sent["id"]}), key).content.decode(),
            json.dumps(self.rpc("tools/call", {"name": "list_automations", "arguments": {}}, key=key).json()),
            json.dumps(self.rpc("tools/call", {"name": "get_automation", "arguments": {"automation_id": sent["id"]}}, key=key).json()),
        ]
        for body in reads:
            self.assertIn(sent["id"], body)
            self.assertNotIn(token, body)
            self.assertNotIn(token_hash, body)
        everything = str(list(AuditLog.objects.values()))
        self.assertNotIn(token, everything)
        self.assertNotIn(token_hash, everything)

        # an update keeps the URL and does not show it again; regenerate_token makes a new one
        _engine_reply(request, 200)
        url = reverse("api_automation", kwargs={"automation_id": sent["id"]})
        same = self.call("PUT", url, key, {"name": "hook", "trigger": {"type": "webhook"}, "actions": [SLACK]})
        self.assertNotIn("token", same.json()["trigger"])
        self.assertEqual(request.call_args.kwargs["json"]["trigger"]["token_hash"], token_hash)
        new = self.call("PUT", url, key, {"name": "hook", "trigger": {"type": "webhook", "regenerate_token": True}, "actions": [SLACK]})
        new_token = new.json()["trigger"]["token"]
        self.assertNotEqual(new_token, token)
        self.assertEqual(request.call_args.kwargs["json"]["trigger"]["token_hash"], hashlib.sha256(new_token.encode()).hexdigest())

    def test_migrated_plaintext_tokens_keep_working(self, request):
        from importlib import import_module
        from django.apps import apps
        _engine_reply(request, 202)
        _stored_automation("hook", [SLACK], trigger={"type": "webhook"})
        legacy = Automation.objects.get(automation_id="hook")
        legacy.json_data = {**legacy.json_data, "trigger": {"type": "webhook", "token": "old-plaintext-token"}}
        legacy.save()
        # even before migrating, reads never show the token
        key = _make_key(self.user, ["automations:read"])
        self.assertNotIn("old-plaintext-token", self.call("GET", reverse("api_automations"), key).content.decode())

        import_module("console.migrations.0027_hash_automation_webhook_tokens").hash_webhook_tokens(apps, None)
        trigger = Automation.objects.get(automation_id="hook").json_data["trigger"]
        self.assertEqual(trigger, {"type": "webhook", "token_hash": hashlib.sha256(b"old-plaintext-token").hexdigest()})

        fired = self.client.post(reverse("automation_webhook", args=["old-plaintext-token"]), data="{}", content_type="application/json")
        self.assertEqual(fired.status_code, 202)
        self.assertEqual(request.call_args.args[1], "http://engine/api/automations/hook/webhook")
        request.reset_mock()
        wrong = self.client.post(reverse("automation_webhook", args=["old-plaintext-tokeN"]))
        self.assertEqual(wrong.status_code, 404)
        # the hash itself is not a valid token either
        self.assertEqual(self.client.post(reverse("automation_webhook", args=[trigger["token_hash"]])).status_code, 404)
        request.assert_not_called()


class CreateVMNameValidationTests(TestCase):
    def _create(self, name):
        from .vm_views import create_vm_on_machine

        with patch("console.vm_views._daemon_json") as daemon:
            result = create_vm_on_machine(
                SimpleNamespace(name="box"), name=name, vcpus=1, memory_mb=1024,
                boot_file="ubuntu.iso", disk_gb=10, graphics_type="spice",
            )
        return result, daemon

    def test_rejects_names_the_daemon_would_reject(self):
        from .ops import OperationError

        for name in ["", ".", "..", "-vm", ".vm", "a/b", "../x", "a b", "a_b", "x'y", "x<y>", "a" * 33]:
            with self.subTest(name=name), self.assertRaises(OperationError):
                self._create(name)

    def test_accepts_valid_names(self):
        for name in ["vm1", "my-vm", "ubuntu.24", "a" * 32, "  padded  "]:
            with self.subTest(name=name):
                result, daemon = self._create(name)
                self.assertEqual(result, name.strip())
                daemon.assert_called_once()
