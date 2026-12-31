import hashlib
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import APIKey, AuditLog, DeploymentNetworkUsage, DeploymentUsage, Machine, MachineUsage
from .testing import full_user

DEPLOYMENT = {"namespace": "prod", "deployment_name": "web"}


def deployment_row(at, cpu=100.0, resolution=60, samples=3, **extra):
    return DeploymentUsage.objects.create(**{
        "namespace": "prod", "deployment": "web", "resolution": resolution, "sampled_at": at,
        "samples": samples, "pod_count": 1, "cpu_millicores": cpu, "cpu_millicores_max": cpu * 2,
        "memory_bytes": 1000, "memory_bytes_max": 2000, "cpu_request_millicores": 250,
        "cpu_limit_millicores": 0, "memory_request_bytes": 0, "memory_limit_bytes": 4000, **extra,
    })


def network_row(at, received=6000, sent=60, resolution=60, samples=1, **extra):
    return DeploymentNetworkUsage.objects.create(**{
        "namespace": "prod", "deployment": "web", "resolution": resolution, "sampled_at": at, "samples": samples,
        "bytes_received": received, "bytes_received_max": received, "bytes_sent": sent, "bytes_sent_max": sent, **extra,
    })


def machine_row(at, resolution=60, temp=None, samples=2):
    return MachineUsage.objects.create(
        machine="box", resolution=resolution, sampled_at=at, samples=samples, cpu_percent=10, cpu_percent_max=30,
        cpu_temp=temp, cpu_temp_max=temp, memory_used_bytes=5, memory_used_bytes_max=6,
        memory_capacity_bytes=10, storage_used_bytes=7, storage_capacity_bytes=20,
    )


class UsageHistoryTests(TestCase):
    def setUp(self):
        self.user = full_user(username="viewer", password="test-password")
        self.client.force_login(self.user)
        self.now = timezone.now()
        self.minute = self.now.replace(second=0, microsecond=0)

    def get(self, name="deployment_metrics_history", kwargs=DEPLOYMENT, **query):
        return self.client.get(reverse(name, kwargs=kwargs), query)

    def test_hour_has_every_recorded_minute_and_leaves_gaps_out(self):
        deployment_row(self.minute - timedelta(minutes=10), cpu=10)
        deployment_row(self.minute - timedelta(minutes=2), cpu=20)
        deployment_row(self.minute - timedelta(hours=2), cpu=99)
        deployment_row(self.minute - timedelta(minutes=5), cpu=99, namespace="stage")
        deployment_row(self.minute.replace(minute=0), cpu=99, resolution=3600)
        data = self.get(range="1h").json()
        self.assertEqual(data["resolution_seconds"], 60)
        self.assertEqual([p["cpu_millicores"] for p in data["points"]], [10, 20])
        self.assertEqual(data["points"][1]["cpu_millicores_max"], 40)
        self.assertEqual(data["latest"], data["points"][1])

    def test_day_combines_five_minutes_weighted_by_readings(self):
        start = self.minute - timedelta(hours=1)
        start -= timedelta(minutes=start.minute % 5)
        deployment_row(start, cpu=10, samples=1)
        deployment_row(start + timedelta(minutes=4), cpu=50, samples=3)
        deployment_row(start + timedelta(minutes=5), cpu=7)
        data = self.get().json()
        self.assertEqual((data["range"], data["resolution_seconds"]), ("24h", 300))
        self.assertEqual([p["cpu_millicores"] for p in data["points"]], [40, 7])
        self.assertEqual(data["points"][0]["cpu_millicores_max"], 100)

    def test_longer_ranges_read_the_hourly_rows(self):
        hour = self.minute.replace(minute=0)
        deployment_row(hour - timedelta(days=3), cpu=1, resolution=3600)
        deployment_row(hour - timedelta(days=20), cpu=2, resolution=3600)
        deployment_row(hour - timedelta(days=200), cpu=3, resolution=3600)
        deployment_row(self.minute - timedelta(minutes=5), cpu=99)
        expected = {"7d": [1], "30d": [2, 1]}
        for name, cpu in expected.items():
            data = self.get(range=name).json()
            self.assertEqual([p["cpu_millicores"] for p in data["points"]], cpu, name)
            self.assertEqual(data["latest"]["cpu_millicores"], 99)

    def test_nothing_recorded_and_bad_range(self):
        data = self.get().json()
        self.assertEqual((data["points"], data["latest"]), ([], None))
        self.assertEqual(self.get(range="1y").status_code, 400)
        response = self.get(range="2h")
        self.assertEqual(response.status_code, 400)
        self.assertIn("1h, 24h", response.json()["error"])

    def test_network_traffic_is_a_rate_next_to_the_usage(self):
        received = "network_received_bytes_per_second"
        both = self.minute - timedelta(minutes=10)
        deployment_row(both, cpu=10)
        network_row(both)
        network_row(both + timedelta(minutes=1), received=0, sent=0)
        network_row(both, received=99, deployment="other")
        deployment_row(self.minute - timedelta(minutes=1), cpu=20)
        network_row(self.minute, received=1)  # still being collected
        data = self.get(range="1h").json()
        self.assertEqual([p[received] for p in data["points"]], [100, 0, None])
        self.assertEqual([p["cpu_millicores"] for p in data["points"]], [10, None, 20])
        self.assertEqual(data["points"][0]["network_sent_bytes_per_second_max"], 1)
        # the traffic is from too long ago to be shown as the current one
        self.assertEqual((data["latest"]["cpu_millicores"], data["latest"][received]), (20, None))
        network_row(self.minute - timedelta(minutes=4), received=600)
        self.assertEqual(self.get(range="1h").json()["latest"][received], 10)

    def test_network_traffic_over_longer_ranges(self):
        start = self.minute - timedelta(hours=1)
        start -= timedelta(minutes=start.minute % 5)
        network_row(start, received=6000)
        network_row(start + timedelta(minutes=1), received=0)
        point = self.get(range="24h").json()["points"][0]
        self.assertEqual(point["network_received_bytes_per_second"], 50)
        self.assertEqual(point["network_received_bytes_per_second_max"], 100)
        network_row(self.minute.replace(minute=0) - timedelta(days=2), resolution=3600, samples=60)
        self.assertEqual(self.get(range="7d").json()["points"][0]["network_received_bytes_per_second"], 100)

    def test_machine_history(self):
        url = {"name": "machine_metrics_history", "kwargs": {"machine_name": "box"}}
        self.assertEqual(self.get(**url).status_code, 404)
        Machine.objects.create(name="box", hostport="box:6337", secret_key="s")
        machine_row(self.minute - timedelta(minutes=20))
        machine_row(self.minute - timedelta(minutes=2), temp=40)
        points = self.get(**url, range="1h").json()["points"]
        self.assertEqual([p["cpu_temp"] for p in points], [None, 40])
        self.assertEqual(points[0]["storage_capacity_bytes"], 20)
        self.assertEqual(
            AuditLog.objects.latest("id").description, "Viewed recorded resource usage for machine box")

    def test_requires_sign_in(self):
        self.client.logout()
        self.assertEqual(self.get().status_code, 401)

    def test_api_permissions(self):
        def call(permission, name, kwargs):
            token = f"mdk_{permission}_{name}"
            APIKey.objects.create(
                user=self.user, name="k", key_prefix=token[:12], permissions=[permission],
                key_hash=hashlib.sha256(token.encode()).hexdigest())
            return self.client.get(
                reverse(name, kwargs=kwargs), {"range": "1h"}, headers={"Authorization": f"Bearer {token}"})

        Machine.objects.create(name="box", hostport="box:6337", secret_key="s")
        machine = ("api_machine_metrics_history", {"machine_name": "box"})
        deployment = ("api_deployment_metrics_history", DEPLOYMENT)
        self.assertEqual(call("machines:read", *machine).status_code, 200)
        self.assertEqual(call("deployments:read", *deployment).status_code, 200)
        self.assertEqual(call("deployments:read", *machine).status_code, 403)
        self.assertEqual(call("machines:read", *deployment).status_code, 403)

    def test_machine_page_has_the_charts(self):
        Machine.objects.create(name="box", hostport="box:6337", secret_key="s")
        response = self.client.get(reverse("machine_detail", kwargs={"machine_name": "box"}))
        self.assertContains(response, 'data-history-url="/machine/box/metrics/history/"')
        self.assertContains(response, 'data-usage-range="7d"')
