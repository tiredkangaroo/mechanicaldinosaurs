import uuid
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .automation_state import network_workloads
from .models import AuditLog, Machine, NetworkLogCollector, NetworkLogEntry
from .tunnels_views import _highlight_not_found, _is_highlighted, tunnel_routes


def entry(at, **fields):
    return NetworkLogEntry.objects.create(**{
        "key": uuid.uuid4(), "machine": "box", "kind": "service", "name": "app.service", "incoming": False,
        "protocol": "tcp", "remote_host": "example.com", "remote_ip": "198.51.100.1", "port": 443, "local": False,
        "ongoing": False, "connections": 1, "bytes_sent": 10, "bytes_received": 20, "first_seen": at, "last_seen": at,
        **fields,
    })


class NetworkLogTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(username="boss", password="test-password")
        self.client.force_login(self.admin)
        self.now = timezone.now()

    def get(self, **query):
        return self.client.get(reverse("network_log_data"), query)

    def names(self, **query):
        response = self.get(**query)
        self.assertEqual(response.status_code, 200, response.content)
        return [e["host"] for e in response.json()["entries"]]

    def test_only_superusers_can_see_it(self):
        entry(self.now)
        self.client.force_login(User.objects.create_user(username="viewer", password="test-password", is_staff=True))
        for name in ("network_log", "network_log_data"):
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 403)
            self.assertNotContains(response, "example.com", status_code=403)
        self.assertNotContains(self.client.get(reverse("tunnels")), reverse("network_log"))
        self.client.logout()
        for name in ("network_log", "network_log_data"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 302)

    def test_newest_first_without_local_traffic(self):
        entry(self.now - timedelta(minutes=2), remote_host="old")
        entry(self.now, remote_host="new")
        entry(self.now - timedelta(minutes=1), remote_host="here", local=True)
        self.assertEqual(self.names(), ["new", "old"])
        self.assertEqual(self.names(local="1"), ["new", "here", "old"])

    def test_filters(self):
        entry(self.now, remote_host="a", machine="box2")
        entry(self.now - timedelta(seconds=1), remote_host="b", kind="deployment", namespace="prod", name="web")
        entry(self.now - timedelta(seconds=2), remote_host="c", kind="deployment", namespace="stage", name="web")
        entry(self.now - timedelta(seconds=3), remote_host="d", kind="", name="", detail="session-1.scope", protocol="udp")
        entry(self.now - timedelta(seconds=4), remote_host="e.example", incoming=True, port=8443, remote_ip="2001:db8::1")
        for query, expected in (
            ({"machine": "box2"}, "a"),
            ({"source": "deployment"}, "bc"),
            ({"source": "deployment/prod/web"}, "b"),
            ({"source": "service//app.service"}, "ae"),
            ({"source": "none"}, "d"),
            ({"direction": "in"}, "e"),
            ({"protocol": "udp"}, "d"),
            ({"q": "E.EXAMPLE"}, "e"),
            ({"q": "2001:db8"}, "e"),
            ({"q": "8443"}, "e"),
            ({"q": ":443", "machine": "box2"}, "a"),
            ({"q": "99999999999999999999"}, ""),
            ({"source": "deployment", "direction": "in"}, ""),
        ):
            with self.subTest(query):
                self.assertEqual("".join(name[0] for name in self.names(**query)), expected)

    def test_visitors_through_a_tunnel(self):
        entry(self.now, remote_host="", remote_ip="198.51.100.9", incoming=True, tunnel=True, public_host="app.example.com")
        entry(self.now, remote_host="", remote_ip=None, incoming=True, tunnel=True, public_host="old.example.com")
        for search, ips in (("example.com", [None, "198.51.100.9"]), ("app.ex", ["198.51.100.9"]), ("198.51", ["198.51.100.9"])):
            entries = self.get(q=search, direction="in").json()["entries"]
            self.assertEqual([e["ip"] for e in entries], ips, search)
            self.assertTrue(all(e["tunnel"] for e in entries))

    def test_invalid_filters(self):
        for query in ({"source": "x"}, {"direction": "up"}, {"before": "x"}, {"before": "2026-01-01T00:00:00,1"}):
            with self.subTest(query):
                self.assertEqual(self.get(**query).status_code, 400)

    @patch("console.network_log_views.PAGE_SIZE", 2)
    def test_pages_leave_nothing_out(self):
        for i in range(5):  # all at the same time
            entry(self.now, remote_host=str(i))
        seen, before = [], None
        for _ in range(3):
            data = self.get(**({"before": before} if before else {})).json()
            seen += [e["host"] for e in data["entries"]]
            before = data["next"]
        self.assertEqual(seen, ["4", "3", "2", "1", "0"])
        self.assertIsNone(before)

    def test_page_lists_sources_and_removed_machines(self):
        entry(self.now, machine="gone", kind="deployment", namespace="prod", name="web")
        Machine.objects.create(name="box", hostport="10.0.0.2:1", secret_key="s")
        page = self.client.get(reverse("network_log"))
        for text in ('value="gone"', 'value="box"', 'value="deployment/prod/web"', "web (prod)"):
            self.assertContains(page, text)

    def test_links(self):
        Machine.objects.create(name="box", hostport="10.0.0.2:1", secret_key="s")
        web = {"kind": "deployment", "namespace": "prod", "name": "web"}
        for fields, expected in (
            ({}, ("/machine/box/", "/machine/box/services/app.service/", "")),
            ({"incoming": True}, ("/machine/box/", "/machine/box/services/app.service/", "/tunnels/?machine=box&port=443")),
            ({"incoming": True, "machine": "gone"}, ("", "", "")),
            (web, ("/machine/box/", "/k3/deployments/prod/web/", "")),
            ({**web, "incoming": True}, ("/machine/box/", "/k3/deployments/prod/web/", "/tunnels/?highlight=web&namespace=prod")),
            ({"kind": "pod", "name": "job-1", "incoming": True}, ("/machine/box/", "", "")),
            ({"kind": "", "name": "", "incoming": True}, ("/machine/box/", "", "/tunnels/?machine=box&port=443")),
            ({"protocol": "icmp", "port": 0, "incoming": True}, ("/machine/box/", "/machine/box/services/app.service/", "")),
        ):
            with self.subTest(fields):
                NetworkLogEntry.objects.all().delete()
                entry(self.now, **fields)
                [e] = self.get().json()["entries"]
                self.assertEqual((e["machine_url"], e["source_url"], e["ingress_url"]), expected)

    def test_tabs(self):
        for name in ("tunnels", "network_log"):
            page = self.client.get(reverse(name))
            self.assertContains(page, "Network sections")
            self.assertContains(page, f'href="{reverse(name)}" aria-current="page"')

    def test_ingress_page_passes_on_what_to_highlight(self):
        page = self.client.get(reverse("tunnels"), {"machine": "box", "port": "443"})
        self.assertContains(page, "/tunnels/data/?machine=box&amp;port=443")

    def test_refreshing_does_not_fill_the_audit_log(self):
        self.client.get(reverse("network_log"))
        self.get()
        self.assertEqual(list(AuditLog.objects.values_list("action", flat=True)), ["network.log_viewed"])

    def test_notices(self):
        Machine.objects.create(name="box", hostport="10.0.0.2:1", secret_key="s")
        notices = lambda: self.get().json()["notices"]
        self.assertIn("automation engine", notices()[0])
        collector = NetworkLogCollector.objects.create(machine="box", status="recording", checked_at=self.now)
        self.assertEqual(notices(), [])
        for status, text in (("offline", "can't be reached"), ("outdated", "needs an update"), ("unsupported", "no cgroup v2")):
            collector.status, collector.error = status, "no cgroup v2"
            collector.save()
            self.assertIn(text, notices()[0])
        collector.status, collector.dropped_at = "recording", self.now
        collector.save()
        self.assertIn("missing", notices()[0])
        collector.checked_at = self.now - timedelta(minutes=5)
        collector.save()
        self.assertIn("automation engine", notices()[0])


class HighlightTests(TestCase):
    def test_what_links_highlight(self):
        nginx = {"name": "nginx", "k3_deployment_name": None, "k3_namespace": None, "k3_service_name": None}
        web = {"name": "web-svc", "k3_deployment_name": "web", "k3_namespace": "prod", "k3_service_name": "web-svc"}
        other = {**web, "k3_deployment_name": None}
        for params, details, expected in (
            ({}, nginx, False),
            ({"highlight": ""}, other, False),
            ({"highlight": "nginx"}, nginx, True),
            ({"highlight": "web"}, web, True),
            ({"highlight": "web-svc"}, web, False),
            ({"highlight": "web", "namespace": "prod"}, web, True),
            ({"highlight": "web", "namespace": "stage"}, web, False),
            ({"machine": "box", "port": "80"}, nginx, True),
            ({"machine": "box", "port": "81"}, nginx, False),
            ({"machine": "box2", "port": "80"}, nginx, False),
        ):
            with self.subTest(params=params, name=details["name"]):
                self.assertEqual(_is_highlighted(params, "box", 80, details), expected)

    def test_says_if_it_is_not_there(self):
        context = {"machine_exposed_port_services": {"box": {80: {"highlight": False}}}}
        self.assertEqual(_highlight_not_found({}, context), "")
        self.assertIn("web", _highlight_not_found({"highlight": "web"}, context))
        self.assertIn("81", _highlight_not_found({"machine": "box", "port": "81"}, context))
        context["machine_exposed_port_services"]["box"][80]["highlight"] = True
        self.assertEqual(_highlight_not_found({"highlight": "web"}, context), "")


def pod(name, labels, uid, ip="10.42.0.5", host_network=None):
    return NS(metadata=NS(namespace="prod", name=name, labels=labels, uid=uid),
              spec=NS(host_network=host_network), status=NS(pod_ip=ip))


class NetworkWorkloadsTests(TestCase):
    def test_pods_belong_to_their_deployment(self):
        deployment = NS(metadata=NS(namespace="prod", name="web"), spec=NS(
            selector=NS(match_labels={"app": "web"}), template=NS(metadata=NS(labels={"app": "web"})),
        ))
        pods = [pod("web-1", {"app": "web"}, "u1"), pod("job-1", None, "u2"), pod("host-1", {}, "u3", "192.0.2.1", True)]
        services = [
            NS(metadata=NS(namespace="prod", name="web-svc"), spec=NS(
                cluster_ip="10.43.0.1", type="LoadBalancer", selector={"app": "web"}, ports=[NS(port=3432, node_port=30080)],
            )),
            NS(metadata=NS(namespace="prod", name="external"), spec=NS(
                cluster_ip="10.43.0.2", type="ClusterIP", selector=None, ports=[NS(port=22, node_port=None)],
            )),
            NS(metadata=NS(namespace="prod", name="headless"), spec=NS(cluster_ip="None")),
        ]
        with patch("console.automation_state.k3") as k3:
            k3.kube_app_api.list_deployment_for_all_namespaces.return_value.items = [deployment]
            k3.kube_core_api.list_pod_for_all_namespaces.return_value.items = pods
            k3.kube_core_api.list_service_for_all_namespaces.return_value.items = services
            data = network_workloads()
        self.assertEqual([(p["uid"], p["kind"], p["name"], p["ip"]) for p in data["pods"]], [
            ("u1", "deployment", "web", "10.42.0.5"), ("u2", "pod", "job-1", "10.42.0.5"), ("u3", "pod", "host-1", ""),
        ])
        self.assertEqual(data["services"], [
            {"ip": "10.43.0.1", "namespace": "prod", "name": "web-svc", "host_ports": [3432, 30080], "deployment": "web"},
            {"ip": "10.43.0.2", "namespace": "prod", "name": "external", "host_ports": [], "deployment": ""},
        ])

    def test_tunnel_routes(self):
        Machine.objects.create(name="box", hostport="10.0.0.2:1", secret_key="s", cf_tunnels=[{"id": "t1", "name": "main"}])
        rules = {
            "t1": [{"hostname": "app.example.com", "service": "http://10.43.0.1:80", "path": "^/x"}, {"service": "http_status:404"}],
            "t2": None,
        }
        with patch("console.tunnels_views.get_cloudflare_credentials", return_value={"account_id": "a", "api_token": "t"}), \
                patch("console.tunnels_views._fetch_tunnel_ingress_rules", return_value=rules):
            self.assertEqual(tunnel_routes(), [
                {"machines": ["box"], "hostname": "app.example.com", "service": "http://10.43.0.1:80"},
                {"machines": ["box"], "hostname": "", "service": "http_status:404"},
            ])
        with patch("console.tunnels_views.get_cloudflare_credentials", return_value={}):
            self.assertEqual(tunnel_routes(), [])

    def test_only_the_engine_can_read_them(self):
        for name in ("network_engine_workloads", "network_engine_routes"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 401)
