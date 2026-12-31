"""The new deployment form, what it reads about images, and the settings it adds."""

import hashlib
import json
import shlex
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from kubernetes import client

from . import image_inspect, k3_views
from .image_inspect import ImageUnavailable, compatibility, inspect_image, parse_reference
from .models import AuditLog, Deployment
from .ops import OperationError
from .testing import full_user

AMD_CONFIG = {
    "architecture": "amd64",
    "config": {
        "Entrypoint": ["/entry.sh"], "Cmd": ["serve", "--name", "my app"],
        "ExposedPorts": {"8080/tcp": {}, "53/udp": {}, "443": {}},
        "Healthcheck": {"Test": ["CMD-SHELL", "curl -f localhost"], "Interval": 15_000_000_000, "Retries": 5},
    },
}


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code, self.headers = status, headers or {}
        self.raw = SimpleNamespace(read=lambda size, decode_content: body[:size])

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def close(self):
        pass


class FakeRegistry:
    """Answers like a registry that wants a token, for one image."""

    def __init__(self, platforms=None, config=AMD_CONFIG):
        self.requests, self.documents = [], {}
        config_digest = self.add(config)
        manifest = {"config": {"digest": config_digest}}
        if platforms:
            digest = self.add(manifest)
            manifest = {"manifests": [
                {"digest": digest, "platform": {"os": os, "architecture": name}} for os, name in platforms
            ]}
        self.documents["latest"] = json.dumps(manifest).encode()

    def add(self, document):
        body = json.dumps(document).encode()
        digest = f"sha256:{hashlib.sha256(body).hexdigest()}"
        self.documents[digest] = body
        return digest

    def get(self, url, headers, **_):
        self.requests.append((url, headers))
        if url.startswith("https://auth.example/"):
            return FakeResponse(body=b'{"token": "t0k3n"}')
        if headers.get("Authorization") != "Bearer t0k3n":
            return FakeResponse(401, headers={"WWW-Authenticate": 'Bearer realm="https://auth.example/token",service="r"'})
        body = self.documents.get(url.rsplit("/", 1)[1])
        return FakeResponse(body=body) if body else FakeResponse(404)


def node(name, architecture, **spec):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, labels={}), spec=SimpleNamespace(**spec),
        status=SimpleNamespace(node_info=SimpleNamespace(architecture=architecture)),
    )


class ImageInspectTests(TestCase):  # saved logins are looked up
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def use(self, registry):
        patcher = patch("console.image_inspect.requests.Session", return_value=registry)
        patcher.start()
        self.addCleanup(patcher.stop)
        return registry

    def test_references(self):
        digest = "sha256:" + "a" * 64
        for image, expected in {
            "nginx": ("registry-1.docker.io", "library/nginx", "latest"),
            "me/app:1.0": ("registry-1.docker.io", "me/app", "1.0"),
            "ghcr.io/me/app:1.0": ("ghcr.io", "me/app", "1.0"),
            "localhost:5000/app": ("localhost:5000", "app", "latest"),
            f"ghcr.io/me/app:1@{digest}": ("ghcr.io", "me/app", digest),
        }.items():
            with self.subTest(image):
                self.assertEqual(parse_reference(image), expected)
        for image in ("", "two words", "nginx:", "../../etc", "a.b/x?y=1", "nginx@sha256:12", "UPPER/case"):
            with self.subTest(image), self.assertRaises(ImageUnavailable):
                parse_reference(image)

    def test_reads_defaults_and_caches_them(self):
        registry = self.use(FakeRegistry([("linux", "amd64"), ("linux", "arm64"), ("unknown", "unknown"), ("windows", "arm")]))
        with patch("console.image_inspect.node_architectures", return_value={"arm64": ["pi"]}):
            answer = inspect_image("me/app")
            count = len(registry.requests)
            inspect_image("me/app")
        self.assertEqual(len(registry.requests), count)
        self.assertTrue(answer["found"])
        self.assertEqual(answer["architectures"], ["amd64", "arm64"])
        self.assertEqual(answer["ports"], [443, 8080])
        self.assertEqual(answer["args_text"], "serve --name 'my app'")
        self.assertEqual(answer["compatibility"]["status"], "compatible")
        check = answer["health_check"]
        self.assertEqual(check["command"], ["/bin/sh", "-c", "curl -f localhost"])
        self.assertEqual(shlex.split(check["command_text"]), check["command"])
        self.assertEqual((check["interval_seconds"], check["retries"], check["restart"]), (15, 5, False))
        # what is suggested has to be accepted
        self.assertTrue(k3_views.parse_health_check({k: v for k, v in check.items() if k != "command_text"}))

    def test_image_for_one_architecture(self):
        self.use(FakeRegistry())
        with patch("console.image_inspect.node_architectures", return_value={"arm64": ["pi"]}):
            answer = inspect_image("me/app")["compatibility"]
        self.assertEqual(answer["status"], "incompatible")
        self.assertIn("arm64 (pi)", answer["message"])

    def test_answers_that_cannot_be_trusted(self):
        registry = self.use(FakeRegistry())
        for digest in [key for key in registry.documents if key.startswith("sha256:")]:
            registry.documents[digest] = b'{"architecture": "arm64"}'
        with patch("console.image_inspect.node_architectures", return_value={}):
            answer = inspect_image("me/app")
        self.assertFalse(answer["found"])
        self.assertIn("digest", answer["error"])

    def test_only_https_is_followed_and_the_token_stays_with_the_registry(self):
        registry = image_inspect._Registry("r.example", "app")
        registry.token = "secret"
        sent = []

        def get(url, headers, **_):
            sent.append((url, headers))
            if len(sent) == 1:
                return FakeResponse(307, headers={"Location": "https://cdn.example/blob"})
            return FakeResponse(307, headers={"Location": "http://169.254.169.254/"})

        with patch.object(registry.session, "get", side_effect=get), self.assertRaises(ImageUnavailable):
            registry.fetch("blobs/x")
        self.assertEqual([url for url, _ in sent], ["https://r.example/v2/app/blobs/x", "https://cdn.example/blob"])
        self.assertIn("Authorization", sent[0][1])
        self.assertNotIn("Authorization", sent[1][1])

    def test_compatibility(self):
        both = {"amd64": ["nuc"], "arm64": ["pi", "pi2"]}
        for built, nodes, status in (
            (["amd64", "arm64"], both, "compatible"), (["amd64"], both, "partial"),
            (["amd64"], {"arm64": ["pi"]}, "incompatible"), (["arm"], {"arm64": ["pi"]}, "compatible"),
            ([], both, "unknown"), (["amd64"], {}, "unknown"),
        ):
            with self.subTest(built=built, nodes=nodes):
                answer = compatibility("app", built, nodes)
                self.assertEqual(answer["status"], status)
                self.assertEqual(bool(answer["message"]), status in ("partial", "incompatible"))

    def test_nodes_that_take_no_pods_do_not_count(self):
        taint = SimpleNamespace(effect="NoSchedule")
        nodes = [node("pi", "arm64"), node("nuc", "amd64", taints=[taint]), node("old", "386", unschedulable=True)]
        self.assertEqual(image_inspect.architectures_of(nodes), {"arm64": ["pi"]})
        self.assertEqual(image_inspect.architectures_of(nodes[1:2]), {"amd64": ["nuc"]})


class ContainerSettingTests(SimpleTestCase):
    def test_commands(self):
        for value, expected in (
            ("", None), ([], None), (None, None), ("run 'a b' c", ["run", "a b", "c"]), (["x y"], ["x y"]),
        ):
            with self.subTest(value=value):
                self.assertEqual(k3_views.parse_command(value), expected)
        for value in ("it's", [1], {"a": 1}):
            with self.subTest(value=value), self.assertRaises(OperationError):
                k3_views.parse_command(value)

    def test_health_checks_survive_a_round_trip(self):
        for value in (
            {"type": "http", "path": "/up", "port": 8080, "restart": True, "start_period_seconds": 30},
            {"type": "http", "port": "80"}, {"type": "tcp", "port": 5432, "retries": "7"},
            {"type": "command", "command": "pg_isready -U 'a b'"},
        ):
            with self.subTest(value=value):
                check = k3_views.parse_health_check(value)
                readiness, liveness = k3_views.health_check_probes(check)
                self.assertEqual(bool(liveness), check["restart"])
                container = client.V1Container(name="c", readiness_probe=readiness, liveness_probe=liveness)
                self.assertEqual(k3_views.describe_health_check(container), check)

    def test_bad_health_checks(self):
        for value in (
            {"type": "grpc"}, {"type": "tcp"}, {"type": "tcp", "port": 70000}, {"type": "http", "port": 80, "path": "up"},
            {"type": "command"}, {"type": "tcp", "port": 1, "path": "/"}, {"type": "tcp", "port": 1, "retries": 0},
            {"type": "tcp", "port": 1, "restart": "yes"}, "http",
        ):
            with self.subTest(value=value), self.assertRaises(OperationError):
                k3_views.parse_health_check(value)

    def test_probes_that_do_not_fit(self):
        probe = client.V1Probe(http_get=client.V1HTTPGetAction(port="web"))
        self.assertEqual(k3_views.describe_health_check(client.V1Container(name="c", liveness_probe=probe)), {"type": "custom"})


@patch("console.k3_views.k3.configure")
@patch("console.k3_views.k3.kube_core_api.create_namespaced_service")
@patch("console.k3_views.k3.kube_app_api.create_namespaced_deployment")
class DeployFormTests(TestCase):
    ROUTE = {"machine_name": "pi", "tunnel_id": "t1", "zone_id": "z1", "subdomain": "web", "protocol": "http", "path": ""}

    def setUp(self):
        self.client.force_login(full_user(username="aj", password="test-password"))

    def deploy(self, accept="application/json", **fields):
        return self.client.post(
            reverse("deploy"), {"name": "web", "image": "nginx", "replicas": "1", **fields}, headers={"Accept": accept})

    def container(self, create_deployment):
        return create_deployment.call_args.kwargs["body"].spec.template.spec.containers[0]

    def test_everything_optional_can_be_left_out(self, create_deployment, create_service, configure):
        response = self.deploy(namespace="kube-system")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json(), {"url": "/k3/deployments/default/web-deployment/"})
        self.assertEqual(create_deployment.call_args.kwargs["namespace"], "default")
        container = self.container(create_deployment)
        self.assertEqual(
            (container.command, container.args, container.readiness_probe, container.liveness_probe), (None,) * 4)
        create_service.assert_not_called()

    def test_command_ports_and_health_check(self, create_deployment, create_service, configure):
        response = self.deploy(
            command="/bin/sh -c", args="'sleep 1 && run'", ports="8080:8080,9090:90", health_check_type="http",
            health_check_path="/up", health_check_port="8080", health_check_restart="true",
            health_check_start_period_seconds="20", env_vars="API_TOKEN=hunter2",
        )
        self.assertEqual(response.status_code, 201, response.content)
        container = self.container(create_deployment)
        self.assertEqual((container.command, container.args), (["/bin/sh", "-c"], ["sleep 1 && run"]))
        self.assertEqual(container.readiness_probe.http_get.path, "/up")
        self.assertEqual(container.liveness_probe.initial_delay_seconds, 20)
        ports = create_service.call_args.kwargs["body"].spec.ports
        self.assertEqual([(p.target_port, p.port) for p in ports], [(8080, 8080), (9090, 90)])
        entry = AuditLog.objects.latest("id")
        self.assertEqual(entry.action, "deployment.created")
        self.assertNotIn("hunter2", str(entry.metadata))
        self.assertNotIn("sleep", str(entry.metadata))

    @patch("console.k3_views.add_deployment_public_route", side_effect=lambda ns, name, route: route["subdomain"] + ".example.com")
    @patch("console.k3_views.check_public_routes")
    def test_public_addresses_expose_their_ports(self, check, add, create_deployment, create_service, configure):
        routes = [
            {**self.ROUTE, "path": "/api", "port": 9000}, {**self.ROUTE, "port": "8080"},
            {**self.ROUTE, "subdomain": "db", "protocol": "tcp", "port": 5432},
        ]
        response = self.deploy(ports="8080:80", public_routes=json.dumps(routes))
        self.assertEqual(response.status_code, 201, response.content)
        ports = create_service.call_args.kwargs["body"].spec.ports
        self.assertEqual([(p.target_port, p.port) for p in ports], [(8080, 80), (9000, 9000), (5432, 5432)])
        self.assertEqual(create_service.call_args.kwargs["body"].spec.type, "ClusterIP")
        # the one without a path goes first, and to the port the Service has it on
        self.assertEqual(
            [(call.args[2]["path"], call.args[2]["service_port"]) for call in add.call_args_list],
            [("", 80), ("", 5432), ("/api", 9000)])
        self.assertEqual(
            AuditLog.objects.latest("id").metadata["public_hostnames"],
            ["web.example.com", "db.example.com", "web.example.com"])

    @patch("console.k3_views.add_deployment_public_route")
    @patch("console.k3_views.check_public_routes", side_effect=OperationError("web.example.com: taken", status=400))
    def test_nothing_is_created_if_an_address_is_taken(self, check, add, create_deployment, create_service, configure):
        response = self.deploy(public_routes=json.dumps([{**self.ROUTE, "port": 80}]))
        self.assertEqual((response.status_code, response.json()), (400, {"error": "web.example.com: taken"}))
        create_deployment.assert_not_called()
        self.assertFalse(Deployment.objects.exists())

    @patch("console.k3_views.add_deployment_public_route", side_effect=OperationError("Cloudflare is down", status=502))
    @patch("console.k3_views.check_public_routes")
    def test_an_address_that_fails_afterwards_is_reported_on_the_page(self, check, add, create_deployment, create_service, configure):
        response = self.deploy(public_routes=json.dumps([{**self.ROUTE, "port": 80}]))
        self.assertEqual(response.status_code, 201)
        page = self.client.get(response.json()["url"])
        self.assertContains(page, "Could not create the public address web: Cloudflare is down")

    def test_errors(self, create_deployment, create_service, configure):
        for fields in (
            {"name": "Not Valid"}, {"replicas": "0"}, {"ports": "80:80,81:80"}, {"public_routes": "{"},
            {"public_routes": '["x"]'}, {"public_routes": '[{"port": ""}]'}, {"args": "it's"}, {"health_check_type": "tcp"},
        ):
            with self.subTest(fields):
                response = self.deploy(**fields)
                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.json()["error"])
        create_deployment.assert_not_called()

    def test_without_javascript(self, create_deployment, create_service, configure):
        self.assertRedirects(
            self.deploy(accept="text/html"), "/k3/deployments/default/web-deployment/", fetch_redirect_response=False)

    def test_page(self, *_):
        page = self.client.get(reverse("deploy"))
        for section in ("Networking", "Scaling &amp; replicas", "Variables", "Start command", "Health check", "Storage"):
            self.assertContains(page, f"<summary><span>{section}</span>")
        self.assertNotContains(page, 'name="namespace"')


class DeployLookupTests(TestCase):
    ADDRESS = {"machine_name": "pi", "tunnel_id": "t1", "zone_id": "z1", "subdomain": "web", "protocol": "http"}

    def setUp(self):
        self.client.force_login(full_user(username="aj", password="test-password"))

    @patch("console.tunnels_views._machine_with_tunnel")
    @patch("console.tunnels_views._cloudflare_tunnels_and_zones", return_value=(
        {}, "https://cf.example", [{"id": "t1"}], [{"id": "z1", "name": "example.com"}]))
    @patch("console.tunnels_views.get_cloudflare_credentials", return_value={"account_id": "a", "api_token": "t"})
    def test_address(self, *_):
        ingress = [{"hostname": "used.example.com", "service": "http://x"}, {"service": "http_status:404"}]
        records = {"elsewhere.example.com": {"type": "A", "content": "192.0.2.1"},
                   "ours.example.com": {"type": "CNAME", "content": "t1.cfargotunnel.com"}}

        def cloudflare(method, url, headers, params=None, **_):
            self.assertEqual(method, "GET")
            if url.endswith("/configurations"):
                return {"result": {"config": {"ingress": ingress}}}
            record = records.get(params["name"])
            return {"result": [{"name": params["name"], **record}] if record else []}

        def check(**changes):
            return self.client.get(reverse("deploy_address"), {**self.ADDRESS, **changes}).json()

        with patch("console.tunnels_views._cloudflare_api_request", side_effect=cloudflare):
            self.assertEqual(check(), {"available": True, "hostname": "web.example.com"})
            self.assertTrue(check(subdomain="ours")["available"])
            for changes, reason in (
                ({"subdomain": "used"}, "already exists on this tunnel"), ({"subdomain": "elsewhere"}, "points somewhere else"),
                ({"zone_id": "z2"}, "domain"), ({"tunnel_id": "t2"}, "tunnel"), ({"subdomain": "a.b"}, ""),
            ):
                with self.subTest(changes):
                    answer = check(**changes)
                    self.assertFalse(answer["available"])
                    self.assertIn(reason, answer["error"])
            self.assertTrue(check(subdomain="used", path="/api")["available"])

    @patch("console.tunnels_views.get_cloudflare_credentials", return_value={"account_id": "", "api_token": ""})
    def test_routes_without_cloudflare(self, _):
        self.assertEqual(self.client.get(reverse("deploy_routes")).json(), {"configured": False, "tunnels": [], "zones": []})

    @patch("console.k3_views.inspect_image", return_value={"found": False})
    def test_lookups_need_a_sign_in(self, _):
        names = ("deploy_image", "deploy_routes", "deploy_address")
        self.assertEqual(self.client.get(reverse("deploy_image"), {"image": "x"}).json(), {"found": False})
        self.client.logout()
        for name in names:
            self.assertNotEqual(self.client.get(reverse(name)).status_code, 200)


class DeploymentPageTests(TestCase):
    KWARGS = {"namespace": "default", "deployment_name": "web"}

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client.force_login(full_user(username="aj", password="test-password"))

    @patch("console.k3_views.deployment_details")
    def test_shows_the_warning_command_and_health_check(self, details):
        details.return_value = {
            "deployment": {"name": "web", "namespace": "default", "status": "Critical", "labels": {}, "replicas_desired": 1},
            "containers": [{
                "name": "app", "image": "app", "env": {}, "resources": {"requests": {}, "limits": {}},
                "command": ["run"], "command_text": "run", "args": ["a b"], "args_text": "'a b'",
                "health_check": {"type": "command", "command": ["check", "x y"], "interval_seconds": 9, "restart": True},
            }],
            "service_ports": [], "pods": [], "image_problems": [compatibility("app", ["amd64"], {"arm64": ["pi"]})],
        }
        fragments = self.client.get(reverse("deployment_detail_data", kwargs=self.KWARGS)).json()
        self.assertIn("This image can&#x27;t run on your cluster".replace("&#x27;", "'"), fragments["overview"])
        self.assertIn("app is only built for amd64", fragments["overview"])
        self.assertIn('name="args" value="&#x27;a b&#x27;"', fragments["workload"])
        self.assertIn("check &#x27;x y&#x27;</code> · every 9s · restarts when it fails", fragments["workload"])
        self.assertIn('<option value="command" selected>', fragments["workload"])
        # every field belongs to the form that Save sends
        self.assertEqual(fragments["workload"].count('name="health_check_'), 9)
        self.assertEqual(fragments["workload"].count('form="deployment-update-form" type="number"'), 5)

    @patch("console.k3_views.k3.configure")
    @patch("console.k3_views.k3.kube_core_api.list_namespaced_service", return_value=SimpleNamespace(items=[]))
    @patch("console.k3_views.k3.kube_app_api.patch_namespaced_deployment")
    @patch("console.k3_views.k3.kube_app_api.read_namespaced_deployment")
    def test_editing_the_command_and_health_check(self, read, patch_deployment, *_):
        probe, _ = k3_views.health_check_probes(k3_views.parse_health_check({"type": "tcp", "port": 80}))
        read.return_value = client.V1Deployment(
            metadata=client.V1ObjectMeta(name="web", namespace="default"),
            spec=client.V1DeploymentSpec(
                replicas=1, selector=client.V1LabelSelector(match_labels={"app": "web"}),
                template=client.V1PodTemplateSpec(spec=client.V1PodSpec(containers=[
                    client.V1Container(name="web", image="app", command=["old"], args=["x"], readiness_probe=probe),
                ])),
            ),
        )

        def container(**changes):
            k3_views.update_deployment_spec("default", "web", changes)
            body = patch_deployment.call_args.kwargs.get("body") or patch_deployment.call_args.args[2]
            if isinstance(body, list):
                body = next(item["value"] for item in body if "containers" in str(item))
            return json.loads(json.dumps(body, default=str))

        changed = str(container(command="new --flag", args="", health_check=None))
        self.assertIn("'command': ['new', '--flag']", changed)
        self.assertNotIn("'args': ['x']", changed)
        self.assertNotIn("'port': 80", changed)
        changed = str(container(health_check={"type": "http", "port": 8080, "restart": True}))
        self.assertIn("livenessProbe", changed)
        self.assertIn("'command': ['old']", changed)
