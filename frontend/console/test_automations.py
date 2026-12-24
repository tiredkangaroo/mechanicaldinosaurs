"""Tests for automations: the format, the console's actions and state, and the views."""

import json
from datetime import datetime, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from . import automation_actions, automation_schema
from .automation_schema import clean_definition, describe, upgrade_v1
from .automation_state import deployment_snapshot
from .automation_variables import TYPES, variable_schema
from .models import AuditLog, Automation, Deployment, Machine
from .ops import OperationError

ENGINE = "console.automation_views.automation_engine_url"
SECRET = "console.automation_views.automation_engine_secret"


def definition(**overrides):
    base = {
        "name": "Scale up when busy",
        "trigger": {"type": "deployment.metric", "namespace": "prod", "deployment": "web",
                    "metric": "cpu_percent_of_limit", "op": "above", "threshold": 80, "for_seconds": 180},
        "conditions": {"match": "all", "items": []},
        "actions": [{"type": "deployment.scale", "mode": "increase", "amount": 1, "max": 6}],
        "cooldown_seconds": 300,
    }
    base.update(overrides)
    return base


def stored(automation_id="a1", **overrides):
    data = clean_definition(definition(**overrides), automation_id=automation_id)
    automation_schema.split_webhook_token(data)  # only the hash is stored
    data.update({"enabled": True, "runs": []})
    return data


def stored_webhook(automation_id="a1", token="hook-token-0123456789abcdef", **overrides):
    """A stored webhook automation, and the token for its URL."""
    data = stored(automation_id, trigger={"type": "webhook"},
                  actions=[{"type": "slack", "conversation_id": "C1", "message": "x"}], **overrides)
    data["trigger"]["token_hash"] = automation_schema.webhook_token_hash(token)
    return data, token


class SchemaTests(TestCase):
    def test_cleans_a_full_definition(self):
        cleaned = clean_definition(definition(conditions={"items": [
            {"type": "compare", "variable": "deployments.prod.web.ready_replicas", "op": "less than", "value": 6},
            {"type": "time_window", "from": "09:00", "to": "18:00", "weekdays": [5, 1, 1], "timezone": "Europe/London"},
        ]}), automation_id="x")
        self.assertEqual(cleaned["version"], 2)
        self.assertEqual(cleaned["actions"][0], {
            "type": "deployment.scale", "namespace": "", "deployment": "", "mode": "increase",
            "amount": 1, "min": 1, "max": 6,
        })
        self.assertEqual(cleaned["conditions"]["items"][1]["weekdays"], [1, 5])
        self.assertEqual(cleaned["trigger"]["repeat"], False)

    def test_rejects_bad_definitions(self):
        cases = [
            ({"trigger": {"type": "nope"}}, "trigger.type"),
            ({"actions": []}, "actions must be"),
            ({"name": ""}, "name is required"),
            ({"trigger": {"type": "schedule.cron", "cron": "61 * * * *"}}, "outside"),
            ({"trigger": {"type": "schedule.cron", "cron": "* * *"}}, "5 fields"),
            ({"trigger": {"type": "schedule.interval", "every": 2}}, "at least 10"),
            ({"trigger": {"type": "deployment.metric", "metric": "bogus"}}, "trigger.metric"),
            ({"trigger": {"type": "schedule.interval", "every": 60}}, "choose a deployment"),
            ({"actions": [{"type": "deployment.scale", "deployment": "web", "min": 5, "max": 2}]}, "min must not"),
            ({"actions": [{"type": "deployment.resources", "resources": [{"resource": "cpu", "kind": "limits", "mode": "set", "value": "lots"}]}]}, "not a valid quantity"),
            ({"actions": [{"type": "deployment.set_env", "name": "1BAD"}]}, "not a valid environment"),
            ({"actions": [{"type": "email", "to": "not-an-address"}]}, "not an email"),
            ({"actions": [{"type": "webhook", "url": "ftp://x"}]}, "http"),
            ({"actions": [{"type": "wait", "seconds": 7200}]}, "at most 3600"),
            ({"actions": [{"type": "automation.toggle", "automation_id": "x", "operation": "disable"}]}, "itself"),
            ({"actions": [{"type": "automation.toggle", "automation_id": "other", "operation": "disable"}]}, "does not exist"),
            ({"conditions": {"items": [{"type": "time_window", "from": "9am", "to": "5pm"}]}}, "09:30"),
            ({"conditions": {"items": [{"type": "compare", "variable": "a b", "op": "equals", "value": 1}]}}, "variable may only"),
            ({"trigger": {"type": "schedule.cron", "cron": "0 * * * *", "timezone": "Mars/Base"}}, "unknown time zone"),
            ({"extra": 1}, "Unknown fields"),
        ]
        for overrides, message in cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises(OperationError) as caught:
                    clean_definition(definition(**overrides), automation_id="x")
                self.assertIn(message, caught.exception.message)

    def test_webhook_token_is_generated_once_and_kept(self):
        first = clean_definition(definition(trigger={"type": "webhook"}, actions=[{"type": "slack", "conversation_id": "C1", "message": "hi"}]), automation_id="x")
        token = automation_schema.split_webhook_token(first)
        self.assertGreater(len(token), 20)
        self.assertEqual(first["trigger"], {"type": "webhook", "token_hash": automation_schema.webhook_token_hash(token)})
        forged = {"type": "webhook", "token": "forged", "token_hash": automation_schema.webhook_token_hash("forged")}
        again = clean_definition(definition(trigger=forged, actions=first["actions"]), automation_id="x", existing=first)
        self.assertEqual(again["trigger"], first["trigger"])  # no new token
        fresh = clean_definition(definition(trigger=forged, actions=first["actions"]), automation_id="y")
        self.assertNotEqual(fresh["trigger"]["token"], "forged")
        self.assertNotEqual(fresh["trigger"]["token_hash"], forged["token_hash"])
        regenerated = clean_definition(definition(trigger={"type": "webhook", "regenerate_token": True}, actions=first["actions"]), automation_id="x", existing=first)
        self.assertNotEqual(regenerated["trigger"]["token_hash"], first["trigger"]["token_hash"])
        self.assertEqual(regenerated["trigger"]["token_hash"], automation_schema.webhook_token_hash(regenerated["trigger"]["token"]))
        # a plaintext token stored before tokens were hashed keeps its hash
        legacy = clean_definition(definition(trigger={"type": "webhook"}, actions=first["actions"]), automation_id="x", existing={"trigger": {"type": "webhook", "token": "old"}})
        self.assertEqual(legacy["trigger"], {"type": "webhook", "token_hash": automation_schema.webhook_token_hash("old")})

    def test_cron_aliases_and_ranges(self):
        self.assertEqual(automation_schema.validate_cron("@Daily"), "@daily")
        self.assertEqual(automation_schema.validate_cron(" 0  22 * * 1-5 "), "0 22 * * 1-5")
        self.assertEqual(automation_schema.validate_cron("*/15 0-6/2 1,15 * 0"), "*/15 0-6/2 1,15 * 0")

    def test_summaries(self):
        d = describe(stored(conditions={"match": "any", "items": [
            {"type": "compare", "variable": "event.to", "op": "equals", "value": "Critical", "not": True},
        ]}))
        self.assertEqual(d["trigger_summary"], "When prod/web: CPU use, % of limit is above 80 for 3 minutes")
        self.assertEqual(d["action_summaries"], ["Add 1 replica to the deployment that triggered it (between 1 and 6)"])
        self.assertEqual(d["conditions_summary"], "If NOT (event.to = “Critical”)")
        self.assertEqual(d["cooldown_summary"], "At most once every 5 minutes")
        status = describe(stored(trigger={"type": "deployment.status", "to": ["Critical", "Stopped"]}))
        self.assertEqual(status["trigger_summary"], "When any deployment changes status to Critical or Stopped")

    def test_upgrades_version_1(self):
        old = {
            "id": "1234567890", "enabled": True,
            "trigger": {"type": "machines info refresh"},
            "condition": {"variable": "machines_info.box.cpu_temp", "op": "greater than", "value": 80, "not": False},
            "action": {"type": "slack", "slack": {"conversation_id": "C1", "message": "hot {{ machines_info.box.cpu_temp }}"}},
            "last_triggered": "2026-01-01T00:00:00Z", "last_action_done": "0001-01-01T00:00:00Z",
            "error_logs": [{"message": "boom", "timestamp": "2026-01-01T00:00:00Z"}],
        }
        new = upgrade_v1(old)
        self.assertEqual(new["trigger"], {"type": "machine.metric", "machine": "box", "metric": "cpu_temp",
                                          "op": "above", "threshold": 80, "for_seconds": 0, "repeat": False})
        self.assertEqual(new["conditions"]["items"], [])
        self.assertEqual(new["actions"], [{"type": "slack", "conversation_id": "C1", "message": "hot {{ machines_info.box.cpu_temp }}"}])
        self.assertEqual(new["name"], "Automation 12345678")
        self.assertTrue(new["enabled"])
        self.assertEqual(new["runs"][0]["steps"][0]["message"], "boom")
        self.assertNotIn("last_run", new)
        # a condition that is not a machine threshold stays a condition on a one-minute interval
        odd = upgrade_v1({**old, "condition": {"variable": "machines_info.box.os", "op": "equals", "value": "linux"}})
        self.assertEqual(odd["trigger"], {"type": "schedule.interval", "every": 60.0})
        self.assertEqual(odd["conditions"]["items"][0]["variable"], "machines_info.box.os")
        interval = upgrade_v1({"id": "i", "trigger": {"type": "interval", "every": 30}, "action": old["action"]})
        self.assertEqual(interval["trigger"], {"type": "schedule.interval", "every": 30.0})


def fake_deployment(replicas=2, image="app:2", limits=None, requests=None, env=None, uid="uid-1"):
    container = SimpleNamespace(
        name="app", image=image, env=env or [],
        resources=SimpleNamespace(limits=limits or {}, requests=requests or {}),
    )
    return SimpleNamespace(
        metadata=SimpleNamespace(name="web", namespace="prod", uid=uid, generation=3),
        spec=SimpleNamespace(
            replicas=replicas,
            selector=SimpleNamespace(match_labels={"app": "web"}),
            template=SimpleNamespace(spec=SimpleNamespace(containers=[container])),
        ),
        status=SimpleNamespace(ready_replicas=replicas, replicas=replicas, updated_replicas=replicas,
                               available_replicas=replicas, observed_generation=3, conditions=[]),
    )


class ConsoleActionTests(TestCase):
    def run_action(self, action, event=None, dry_run=False):
        return automation_actions.run_action(
            action, {"namespace": "prod", "deployment": "web"} if event is None else event,
            automation_id="a1", automation_name="Scaler", dry_run=dry_run,
        )

    @patch("console.automation_actions.update_deployment_spec")
    @patch("console.automation_actions._read")
    def test_scale_within_bounds_and_audit(self, read, update):
        read.return_value = fake_deployment(replicas=5)
        action = {"type": "deployment.scale", "mode": "increase", "amount": 3, "min": 1, "max": 6}
        self.assertEqual(self.run_action(action, dry_run=True), "Would scale prod/web from 5 to 6 replicas")
        update.assert_not_called()
        self.assertFalse(AuditLog.objects.exists())

        self.assertEqual(self.run_action(action), "Scaled prod/web from 5 to 6 replicas")
        update.assert_called_once_with("prod", "web", {"replicas": 6})
        entry = AuditLog.objects.get()
        self.assertEqual((entry.source, entry.action, entry.target_id, entry.actor),
                         ("auto", "deployment.scaled", "prod/web", "automation: Scaler"))
        self.assertEqual(entry.metadata["automation_id"], "a1")

        read.return_value = fake_deployment(replicas=6)
        self.assertIn("already has 6 replicas", self.run_action(action))

    @patch("console.automation_actions.stop_deployment_replicas")
    @patch("console.automation_actions._read")
    def test_scaling_to_zero_stops(self, read, stop):
        read.return_value = fake_deployment(replicas=1)
        self.run_action({"type": "deployment.scale", "mode": "decrease", "amount": 1, "min": 0, "max": 5})
        stop.assert_called_once_with("prod", "web")

    @patch("console.automation_actions.update_deployment_spec")
    @patch("console.automation_actions._read")
    def test_resources_multiply_with_cap(self, read, update):
        read.return_value = fake_deployment(limits={"memory": "1Gi", "cpu": "500m"}, requests={})
        message = self.run_action({"type": "deployment.resources", "resources": [
            {"resource": "memory", "kind": "limits", "mode": "multiply", "value": "1.5", "max": "1200Mi"},
            {"resource": "cpu", "kind": "limits", "mode": "multiply", "value": "3", "max": ""},
            {"resource": "cpu", "kind": "requests", "mode": "set", "value": "250m", "max": ""},
        ]})
        update.assert_called_once_with("prod", "web", {"resources": {
            "requests": {"cpu": "250m"}, "limits": {"memory": "1200Mi", "cpu": "1500m"},
        }})
        self.assertIn("memory limit 1Gi → 1200Mi", message)
        with self.assertRaisesMessage(OperationError, "no memory request to multiply"):
            self.run_action({"type": "deployment.resources", "resources": [
                {"resource": "memory", "kind": "requests", "mode": "multiply", "value": "2"}]})
        self.assertEqual(AuditLog.objects.filter(outcome="failure").count(), 1)

    @patch("console.automation_actions.update_deployment_spec")
    @patch("console.automation_actions.k3")
    @patch("console.automation_actions._read")
    def test_rollback_to_previous_image(self, read, k3, update):
        deployment = fake_deployment(image="app:3")
        read.return_value = deployment

        def rs(revision, image, uid="uid-1"):
            return SimpleNamespace(
                metadata=SimpleNamespace(owner_references=[SimpleNamespace(uid=uid)],
                                         annotations={"deployment.kubernetes.io/revision": str(revision)}),
                spec=SimpleNamespace(template=SimpleNamespace(spec=SimpleNamespace(containers=[SimpleNamespace(image=image)]))),
            )
        k3.kube_app_api.list_namespaced_replica_set.return_value.items = [
            rs(1, "app:1"), rs(2, "app:2"), rs(3, "app:3"), rs(9, "other:9", uid="someone-else"),
        ]
        self.assertEqual(self.run_action({"type": "deployment.rollback"}), "Rolled prod/web back from app:3 to app:2")
        update.assert_called_once_with("prod", "web", {"image": "app:2"})
        k3.kube_app_api.list_namespaced_replica_set.return_value.items = [rs(3, "app:3")]
        with self.assertRaisesMessage(OperationError, "no earlier image"):
            self.run_action({"type": "deployment.rollback"})

    @patch("console.automation_actions.update_deployment_spec")
    @patch("console.automation_actions._read")
    def test_set_env_keeps_other_variables(self, read, update):
        read.return_value = fake_deployment(env=[
            SimpleNamespace(name="A", value="1", value_from=None),
            SimpleNamespace(name="SECRET", value=None, value_from=object()),
            SimpleNamespace(name="LEVEL", value="info", value_from=None),
        ])
        self.run_action({"type": "deployment.set_env", "name": "LEVEL", "value": "debug"})
        update.assert_called_once_with("prod", "web", {"env": [("A", "1"), ("LEVEL", "debug")]})

    def test_explicit_target_beats_event_and_missing_target_fails(self):
        restart = MagicMock(return_value="Restarted")
        with patch.dict(automation_actions.DEPLOYMENT_ACTIONS, {"deployment.restart": (restart, "deployment.restarted", "Restarted")}):
            self.run_action({"type": "deployment.restart", "namespace": "stage", "deployment": "api"})
        self.assertEqual(restart.call_args.args[:2], ("stage", "api"))
        with self.assertRaisesMessage(OperationError, "no deployment"):
            self.run_action({"type": "deployment.restart"}, event={})

    @patch("console.automation_actions.vm_power_action")
    def test_vm_power(self, power):
        Machine.objects.create(name="box", hostport="box:6337", secret_key="s")
        message = self.run_action({"type": "vm.power", "operation": "stop", "force": True},
                                  event={"machine": "box", "vm": "db"})
        self.assertEqual(message, "Stopped VM db on box (forced)")
        self.assertTrue(power.call_args.kwargs["force"])
        self.assertEqual(AuditLog.objects.get().action, "vm.stopped")


class StateTests(TestCase):
    def test_snapshot(self):
        deployment = fake_deployment(replicas=2, limits={"cpu": "500m", "memory": "256Mi"}, requests={"cpu": "250m"})
        deployment.status.ready_replicas = deployment.status.available_replicas = 1
        finished = datetime(2026, 12, 1, tzinfo=dt_timezone.utc)
        pod = SimpleNamespace(status=SimpleNamespace(container_statuses=[SimpleNamespace(
            restart_count=4,
            state=SimpleNamespace(waiting=SimpleNamespace(reason="CrashLoopBackOff")),
            last_state=SimpleNamespace(terminated=SimpleNamespace(finished_at=finished, reason="OOMKilled")),
        )]))
        metric = {"containers": [{"name": "app", "usage": {"cpu": "400m", "memory": "128Mi"}}]}
        snap = deployment_snapshot(deployment, [pod], [metric, metric], health_check_healthy=False)
        self.assertEqual(snap["status"], "Critical")
        self.assertEqual(snap["health_check"], "failing")
        self.assertEqual((snap["restarts"], snap["last_termination_reason"], snap["crash_looping"]), (4, "OOMKilled", True))
        self.assertEqual(snap["metrics"]["cpu_percent_of_limit"], 80.0)
        self.assertEqual(snap["metrics"]["cpu_percent_of_request"], 160.0)
        self.assertEqual(snap["metrics"]["memory_percent_of_limit"], 50.0)
        self.assertIsNone(snap["metrics"]["memory_percent_of_request"])
        self.assertEqual(snap["metrics"]["unavailable_replicas"], 1.0)
        self.assertEqual(snap["rollout"], "progressing")
        self.assertEqual(snap["usage"], {
            "pod_count": 2, "cpu_millicores": 800.0, "memory_bytes": 256.0 * 1024 * 1024,
            "cpu_request_millicores": 500.0, "memory_request_bytes": 0.0,
            "cpu_limit_millicores": 1000.0, "memory_limit_bytes": 512.0 * 1024 * 1024,
        })
        unknown = deployment_snapshot(deployment, [], None, None)
        self.assertIsNone(unknown["metrics"]["cpu_millicores"])
        self.assertIsNone(unknown["health_check"])
        self.assertIsNone(unknown["usage"])


@patch(SECRET, "engine-secret")
class EngineEndpointTests(TestCase):
    def test_requires_the_engine_secret(self):
        for headers in ({}, {"HTTP_AUTHORIZATION": "Bearer wrong"}):
            response = self.client.get(reverse("automation_engine_state"), **headers)
            self.assertEqual(response.status_code, 401)
        self.assertEqual(AuditLog.objects.filter(outcome="denied").count(), 2)

    @patch("console.automation_views.deployments_state", return_value=[{"namespace": "prod", "deployment": "web"}])
    def test_state_is_not_audited_per_request(self, state):
        response = self.client.get(reverse("automation_engine_state"), HTTP_AUTHORIZATION="Bearer engine-secret")
        self.assertEqual(response.json(), {"deployments": [{"namespace": "prod", "deployment": "web"}]})
        self.assertFalse(AuditLog.objects.exists())

    @patch("console.automation_views.run_action", side_effect=OperationError("Deployment not found.", status=404))
    def test_action_errors_are_json(self, run):
        response = self.client.post(
            reverse("automation_engine_action"), data=json.dumps({"action": {"type": "deployment.restart"}, "dry_run": True}),
            content_type="application/json", HTTP_AUTHORIZATION="Bearer engine-secret",
        )
        self.assertEqual((response.status_code, response.json()), (404, {"error": "Deployment not found."}))
        self.assertTrue(run.call_args.kwargs["dry_run"])

    def post_action(self, **body):
        return self.client.post(
            reverse("automation_engine_action"), data=json.dumps({"action": {"type": "deployment.restart"}, **body}),
            content_type="application/json", HTTP_AUTHORIZATION="Bearer engine-secret",
        )

    @patch("console.automation_views.run_action", return_value="Restarted prod/web")
    def test_actions_run_for_enabled_automations(self, run):
        Automation.objects.create(automation_id="a1", json_data={"id": "a1", "enabled": True})
        response = self.post_action(automation_id="a1")
        self.assertEqual((response.status_code, response.json()), (200, {"message": "Restarted prod/web"}))
        self.assertEqual(run.call_args.kwargs["automation_id"], "a1")

    @patch("console.automation_views.run_action", return_value="ok")
    def test_actions_refused_for_deleted_automations(self, run):
        for body in ({"automation_id": "gone"}, {"automation_id": "gone", "manual": True}, {}):
            response = self.post_action(**body)
            self.assertEqual((response.status_code, response.json()), (409, {"error": "the automation was deleted"}))
        run.assert_not_called()

    @patch("console.automation_views.run_action", return_value="ok")
    def test_triggered_actions_refused_for_disabled_automations(self, run):
        Automation.objects.create(automation_id="a1", json_data={"id": "a1", "enabled": False})
        response = self.post_action(automation_id="a1")
        self.assertEqual((response.status_code, response.json()), (409, {"error": "the automation is disabled"}))
        run.assert_not_called()
        # Run now still works for a disabled automation, and dry runs are always allowed
        self.assertEqual(self.post_action(automation_id="a1", manual=True).status_code, 200)
        self.assertEqual(self.post_action(automation_id="gone", dry_run=True).status_code, 200)
        self.assertEqual(run.call_count, 2)


@patch(ENGINE, "http://engine")
@patch(SECRET, "engine-secret")
class AutomationViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("ops", password="pw")
        self.client.force_login(self.user)

    def engine(self, request, status=200, body=None):
        request.return_value = SimpleNamespace(status_code=status, text=json.dumps(body or {}), json=lambda: body or {})

    @patch("console.automation_views.requests.request")
    def test_create_from_form(self, request):
        self.engine(request, 201)
        response = self.client.post(reverse("create_automation"), {"definition": json.dumps(definition()), "enable": "on"})
        self.assertEqual(response.status_code, 302)
        method, url = request.call_args.args
        sent = request.call_args.kwargs["json"]
        self.assertEqual((method, url), ("POST", "http://engine/api/automations"))
        self.assertTrue(sent["enabled"])
        self.assertEqual(response["Location"], reverse("automation_detail", args=[sent["id"]]))
        self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer engine-secret")

    @patch("console.automation_views.requests.request")
    def test_form_shows_validation_errors_and_keeps_input(self, request):
        response = self.client.post(reverse("create_automation"), {"definition": json.dumps(definition(name=""))})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "name is required", status_code=400)
        self.assertContains(response, "cpu_percent_of_limit", status_code=400)
        request.assert_not_called()

    def test_form_renders(self):
        Deployment.objects.create(namespace="prod", name="web", replicas_desired=2)
        response = self.client.get(reverse("create_automation"))
        self.assertContains(response, "automation-form.js")
        options = json.loads(response.content.decode().split('id="automation-options">')[1].split("</script>")[0])
        self.assertEqual(options["deployments"], [{"namespace": "prod", "name": "web"}])

    @patch("console.automation_views.requests.request")
    def test_edit_keeps_webhook_token(self, request):
        data, token = stored_webhook()
        Automation.objects.create(automation_id="a1", json_data=data)
        self.engine(request, 200, data)
        edited = definition(trigger={"type": "webhook"}, actions=data["actions"], name="Renamed")
        response = self.client.post(reverse("edit_automation", args=["a1"]), {"definition": json.dumps(edited)})
        self.assertEqual(response.status_code, 302)
        method, url = request.call_args.args
        self.assertEqual((method, url), ("PUT", "http://engine/api/automations/a1"))
        self.assertEqual(request.call_args.kwargs["json"]["trigger"], {"type": "webhook", "token_hash": data["trigger"]["token_hash"]})
        self.assertEqual(request.call_args.kwargs["json"]["name"], "Renamed")
        # the URL was made before, so it is not shown again
        detail = self.client.get(response["Location"])
        self.assertNotContains(detail, token)
        self.assertContains(detail, "Regenerate URL")

    def test_detail_and_overview(self):
        data = stored()
        data["runs"] = [{
            "id": "r1", "started_at": "2026-12-16T10:00:00.123456789Z", "cause": "prod/web cpu was 91",
            "outcome": "failed", "steps": [{"type": "deployment.scale", "outcome": "failed", "message": "boom"}],
        }]
        data["last_skip"] = "skipped, conditions not met"
        Automation.objects.create(automation_id="a1", json_data=data)
        response = self.client.get(reverse("automation_detail", args=["a1"]))
        self.assertContains(response, "Scale up when busy")
        self.assertContains(response, "When prod/web: CPU use, % of limit is above 80 for 3 minutes")
        self.assertContains(response, "prod/web cpu was 91")
        self.assertContains(response, "boom")
        self.assertContains(response, "skipped, conditions not met")
        overview = self.client.get(reverse("index"))
        self.assertContains(overview, "Scale up when busy")

    def test_overview_shows_unmigrated_automations(self):
        Automation.objects.create(automation_id="old", json_data={
            "id": "old", "enabled": False, "trigger": {"type": "interval", "every": 60},
            "action": {"type": "email", "email": {"to": "a@b.co"}},
        })
        self.assertContains(self.client.get(reverse("index")), "Email a@b.co")

    @patch("console.automation_views.requests.request")
    def test_run_and_dry_run(self, request):
        Automation.objects.create(automation_id="a1", json_data=stored())
        self.engine(request, 202)
        response = self.client.post(reverse("run_automation", args=["a1"]))
        self.assertEqual(response["Location"], reverse("automation_detail", args=["a1"]) + "?notice=started")
        self.assertEqual(request.call_args.kwargs["json"], {"dry_run": False})
        self.engine(request, 200, {"outcome": "succeeded"})
        self.client.post(reverse("dry_run_automation", args=["a1"]))
        self.assertEqual(request.call_args.kwargs["json"], {"dry_run": True})
        self.assertEqual(AuditLog.objects.filter(action="automation.dry_run").count(), 1)

    @patch("console.automation_views.requests.request")
    def test_engine_errors_are_shown(self, request):
        Automation.objects.create(automation_id="a1", json_data=stored())
        self.engine(request, 400, {"error": "could not enable automation: the scheduled time has passed"})
        response = self.client.post(reverse("enable_automation", args=["a1"]))
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"the scheduled time has passed", response.content)

    @patch("console.automation_views.requests.request")
    def test_webhook(self, request):
        data, token = stored_webhook()
        Automation.objects.create(automation_id="a1", json_data=data)
        self.client.logout()
        self.engine(request, 202)
        url = reverse("automation_webhook", args=[token])
        response = self.client.post(url, data='{"ref": "main"}', content_type="application/json")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(request.call_args.kwargs["json"], {"payload": {"ref": "main"}})
        self.assertEqual(request.call_args.args[1], "http://engine/api/automations/a1/webhook")
        self.assertEqual(self.client.post(reverse("automation_webhook", args=["wrong"])).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 405)
        entry = AuditLog.objects.filter(action="automation.webhook_called").order_by("id").first()
        self.assertEqual(entry.target_id, "a1")
        self.assertNotIn(token, json.dumps(entry.metadata) + entry.description)

    @patch("console.automation_views.requests.request")
    def test_webhook_url_is_shown_once_and_can_be_regenerated(self, request):
        self.engine(request, 201)
        created = definition(trigger={"type": "webhook"}, actions=[{"type": "slack", "conversation_id": "C1", "message": "x"}])
        response = self.client.post(reverse("create_automation"), {"definition": json.dumps(created)})
        sent = request.call_args.kwargs["json"]
        self.assertNotIn("token", sent["trigger"])
        Automation.objects.create(automation_id=sent["id"], json_data={**sent, "runs": []})
        first = self.client.get(response["Location"])
        url = first.context["webhook_url"]
        self.assertIn("/hooks/automations/", url)
        token = url.rstrip("/").rsplit("/", 1)[1]
        self.assertEqual(sent["trigger"]["token_hash"], automation_schema.webhook_token_hash(token))
        self.assertContains(first, "shown only this once")
        second = self.client.get(response["Location"])
        self.assertIsNone(second.context["webhook_url"])
        self.assertNotContains(second, token)
        # regenerate: a new hash goes to the engine and the new URL is shown once
        self.engine(request, 200)
        regen = self.client.post(reverse("regenerate_automation_webhook", args=[sent["id"]]))
        self.assertEqual(regen.status_code, 302)
        new_hash = request.call_args.kwargs["json"]["trigger"]["token_hash"]
        self.assertNotEqual(new_hash, sent["trigger"]["token_hash"])
        Automation.objects.filter(automation_id=sent["id"]).update(json_data={**sent, "trigger": {"type": "webhook", "token_hash": new_hash}})
        new_url = self.client.get(regen["Location"]).context["webhook_url"]
        self.assertEqual(automation_schema.webhook_token_hash(new_url.rstrip("/").rsplit("/", 1)[1]), new_hash)
        self.assertEqual(AuditLog.objects.filter(action="automation.webhook_regenerated").count(), 1)


@patch(ENGINE, "http://engine")
class MigrationTests(TestCase):
    def test_data_migration_upgrades_rows(self):
        from importlib import import_module
        from django.apps import apps
        migration = import_module("console.migrations.0025_automations_v2")
        Automation.objects.create(automation_id="old", json_data={
            "id": "old", "enabled": True, "trigger": {"type": "time", "time": 1798761600},
            "action": {"type": "slack", "slack": {"conversation_id": "C", "message": "m"}},
        })
        Automation.objects.create(automation_id="new", json_data=stored("new"))
        migration.upgrade_automations(apps, None)
        self.assertEqual(Automation.objects.get(automation_id="old").json_data["trigger"], {"type": "schedule.once", "at": 1798761600})
        self.assertEqual(Automation.objects.get(automation_id="new").json_data, stored("new") | {"trigger": Automation.objects.get(automation_id="new").json_data["trigger"]})


class RelatedAutomationsTests(TestCase):
    def test_finds_automations_for_a_deployment_or_machine(self):
        from .automation_views import automations_for
        Automation.objects.create(automation_id="a1", json_data=stored("a1"))  # prod/web metric trigger
        Automation.objects.create(automation_id="a2", json_data=stored(
            "a2", name="Any critical", trigger={"type": "deployment.status", "to": ["Critical"]}))
        Automation.objects.create(automation_id="a3", json_data=stored(
            "a3", name="Nightly stop", trigger={"type": "schedule.cron", "cron": "0 22 * * *"},
            actions=[{"type": "deployment.stop", "namespace": "prod", "deployment": "api"}]))
        Automation.objects.create(automation_id="a4", json_data=stored(
            "a4", name="Box offline", trigger={"type": "machine.connectivity", "machine": "box", "event": "offline"},
            actions=[{"type": "slack", "conversation_id": "C", "message": "m"}]))
        names = lambda items: sorted(a["name"] for a in items)  # noqa: E731
        self.assertEqual(names(automations_for(namespace="prod", deployment="web")), ["Any critical", "Scale up when busy"])
        self.assertEqual(names(automations_for(namespace="prod", deployment="api")), ["Any critical", "Nightly stop"])
        self.assertEqual(names(automations_for(machine="box")), ["Box offline"])
        self.assertEqual(names(automations_for(machine="other")), [])


class VariableSchemaTests(TestCase):
    """The types the builder shows must be those of the data the engine gets."""

    def test_every_trigger_has_typed_event_fields(self):
        schema = variable_schema()
        self.assertEqual(set(schema["events"]), set(automation_schema.TRIGGERS))
        for trigger, fields in schema["events"].items():
            for name, field in fields.items():
                self.assertIn(field["type"], ("text", "number", "boolean", "any"), f"{trigger} {name}")
                self.assertTrue(set(field.get("events", [])) <= set(automation_schema.TRIGGER_EVENTS.get(trigger, [])))

    def test_deployment_type_matches_the_snapshot(self):
        snap = deployment_snapshot(fake_deployment(), [], None, None)
        metrics = snap.pop("metrics")
        snap.pop("usage")
        data = {**snap, **metrics}
        fields = TYPES["Deployment"]
        self.assertEqual(set(fields), set(data))
        python_types = {"text": str, "number": (int, float), "boolean": bool}
        for name, value in data.items():
            if value is None:
                self.assertTrue(fields[name].get("nullable"), name)
            else:
                self.assertIsInstance(value, python_types[fields[name]["type"]], name)

    def test_metrics_a_trigger_can_watch_are_numbers(self):
        for kind, metrics in (("Deployment", automation_schema.DEPLOYMENT_METRICS), ("Machine", automation_schema.MACHINE_METRICS)):
            for metric in metrics:
                self.assertEqual(TYPES[kind][metric]["type"], "number")

    def test_form_gets_the_types(self):
        self.client.force_login(User.objects.create_user("ops3", password="pw"))
        page = self.client.get(reverse("create_automation")).content.decode()
        options = json.loads(page.split('id="automation-options">')[1].split("</script>")[0])
        self.assertEqual(options["variables"]["events"]["deployment.status"]["deployment"]["type"], "text")


@patch(ENGINE, "http://engine")
class PrefillTests(TestCase):
    def test_create_form_prefills_the_target(self):
        self.client.force_login(User.objects.create_user("ops2", password="pw"))
        response = self.client.get(reverse("create_automation") + "?deployment=prod/web")
        definition_json = response.content.decode().split('id="automation-definition">')[1].split("</script>")[0]
        self.assertEqual(json.loads(definition_json)["trigger"]["deployment"], "web")
