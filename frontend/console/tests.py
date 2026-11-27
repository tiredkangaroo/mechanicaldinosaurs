from unittest.mock import patch
from types import SimpleNamespace
import os
import hashlib
import requests

from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from kubernetes import client

from .models import (
    APIKey,
    CloudflareAccountSettings,
    Deployment,
    EmailSettings,
    KubernetesClusterSettings,
    Machine,
)
from .deployment_sync import deployment_status, sync_deployment_records
from .deployment_sync import check_http_health, validate_health_check_url
from .credential_crypto import decrypt_credentials
from .tunnels_views import _route_origin_for_port, public_routes_for_deployment
from .deployment_observability import deployment_resource_snapshot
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
        read_deployment.assert_called_once()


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

    @patch("console.api_views.k3.kube_app_api.patch_namespaced_deployment")
    @patch("console.api_views.k3.configure")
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

    @patch("console.api_views.k3.kube_app_api.patch_namespaced_deployment")
    @patch("console.api_views.k3.configure")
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
