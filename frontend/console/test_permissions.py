"""Who can do what, and that nobody can get more than they were given."""

import hashlib
import importlib
import re
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver, reverse

from .access import OWN_CHECKS, ROUTES
from .models import APIKey, AuditLog, Automation, Machine, OAuthClient, OAuthToken
from .permissions import (
    KEY_PERMISSIONS, PERMISSIONS, VALID_PERMISSIONS, key_permissions, permission_map, permission_summary,
    user_permissions,
)
from .test_automations import stored_webhook
from .testing import full_user, user_with
from .tests import APITestCase, _make_key

BOX = {"machine_name": "box"}


def key_named(name):
    return APIKey.objects.get(name=name)


def patterns(resolver=None):
    for pattern in (resolver or get_resolver()).url_patterns:
        if isinstance(pattern, URLResolver):
            if pattern.app_name != "admin":
                yield from patterns(pattern)
        elif isinstance(pattern, URLPattern) and pattern.name:
            yield pattern


class RouteTests(TestCase):
    def test_every_route_says_what_it_needs(self):
        missing = {
            pattern.name for pattern in patterns()
            if not hasattr(pattern.callback, "api_methods") and pattern.name not in OWN_CHECKS
        } - set(ROUTES)
        self.assertEqual(sorted(missing), [], "Add these routes to console/access.py")

    def test_routes_and_endpoints_only_name_real_permissions(self):
        needed = set()
        for rule in ROUTES.values():
            for permissions in rule.values() if isinstance(rule, dict) else [rule]:
                needed |= {permissions} if isinstance(permissions, str) else set(permissions)
        for pattern in patterns():
            for permissions, _handler in getattr(pattern.callback, "api_methods", {}).values():
                needed |= {permissions} if isinstance(permissions, str) else set(permissions)
        self.assertEqual(needed - VALID_PERMISSIONS, set())

    def test_someone_without_permissions_gets_nowhere(self):
        self.client.force_login(user_with([]))
        values = {
            "machine_name": "box", "vm_name": "vm", "namespace": "prod", "deployment_name": "web", "tunnel_id": "t",
            "service_name": "a.service", "user_id": 1, "key_id": 1, "automation_id": "a", "session_id": "s",
            "container_name": "c", "pod_name": "p", "launch_id": "l", "registry_id": 1,
        }
        checked = 0
        for pattern in patterns():
            if hasattr(pattern.callback, "api_methods") or pattern.name in OWN_CHECKS or not ROUTES[pattern.name]:
                continue
            kwargs = {name: values.get(name, "x") for name in pattern.pattern.converters}
            kwargs.update({name: values.get(name, "x") for name in re.findall(r"<(?:\w+:)?(\w+)>", str(pattern.pattern))})
            for method in ("get", "post"):
                response = getattr(self.client, method)(reverse(pattern.name, kwargs=kwargs))
                self.assertEqual(response.status_code, 403, (method, pattern.name))
                checked += 1
        self.assertGreater(checked, 100)

    def test_read_only_pages_offer_no_changes(self):
        Machine.objects.create(name="box", hostport="127.0.0.1:9", secret_key="s")
        self.client.force_login(user_with([p for p in PERMISSIONS if p.endswith(":read")]))
        for name, kwargs in (
            ("index", {}), ("machine_detail", BOX), ("tunnels", {}), ("network_log", {}),
            ("api_keys", {}), ("users", {}),
        ):
            page = self.client.get(reverse(name, kwargs=kwargs))
            self.assertEqual(page.status_code, 200, name)
            forms = set(re.findall(r'<form[^>]*action="([^"]+)"', page.content.decode()))
            self.assertLessEqual(forms, {reverse("logout")}, name)
            self.assertNotContains(page, reverse("add_machine"))

    def test_dashboard_without_permissions(self):
        self.client.force_login(user_with([]))
        page = self.client.get(reverse("index"))
        self.assertContains(page, "Nothing to show here")
        self.assertNotContains(page, reverse("console_settings"))
        self.assertEqual(self.client.get(reverse("index_data")).json(), {})

    def test_settings_shows_only_permitted_tabs(self):
        self.client.force_login(user_with(["users:read"]))
        page = self.client.get(reverse("console_settings"))
        self.assertEqual(page.context["active_tab"], "users")
        self.assertEqual([tab for tab, _label in page.context["tabs"]], ["users"])


class KeyEscalationTests(APITestCase):
    MANAGE = ["machines:read", "api_keys:create", "api_keys:read", "api_keys:update", "api_keys:delete"]

    def create(self, key, permissions, name="child"):
        return self.call("POST", reverse("api_api_keys"), key, {"name": name, "permissions": permissions})

    def patch(self, key, name, permissions):
        return self.call("PATCH", reverse("api_api_key", args=[key_named(name).pk]), key, {"permissions": permissions})

    def test_keys_can_only_pass_on_what_they_hold(self):
        root = _make_key(self.user, self.MANAGE)
        self.assertEqual(self.create(root, ["machines:update"]).status_code, 403)
        child = self.create(root, ["machines:read", "api_keys:create"])
        self.assertEqual(child.status_code, 201)
        raw = next(v for v in str(child.json()).split("'") if v.startswith("mdk_") and len(v) > 20)
        # and so on for the keys that those create
        self.assertEqual(self.create(raw, ["api_keys:delete"], "grandchild").status_code, 403)
        self.assertEqual(self.create(raw, ["machines:read"], "grandchild").status_code, 201)
        self.assertEqual(key_named("grandchild").created_by, key_named("child"))
        self.assertEqual(AuditLog.objects.filter(outcome="denied").count(), 2)

    def test_keys_cannot_raise_themselves_or_others(self):
        root = _make_key(self.user, self.MANAGE)
        APIKey.objects.update(name="root")
        self.create(root, ["machines:read"])
        for name in ("root", "child"):
            self.assertEqual(self.patch(root, name, ["machines:read", "vms:read"]).status_code, 403, name)
        self.assertEqual(self.patch(root, "child", ["api_keys:read"]).status_code, 200)

    def test_a_person_cannot_raise_a_key_above_its_parent(self):
        self.create(_make_key(self.user, self.MANAGE), ["machines:read"])
        self.client.force_login(self.user)
        url = reverse("update_api_key", args=[key_named("child").pk])
        response = self.client.post(url, {"name": "child", "permissions": ["vms:read"]})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(key_named("child").permissions, ["machines:read"])

    def test_what_a_key_loses_its_children_lose_for_good(self):
        root = _make_key(self.user, self.MANAGE)
        APIKey.objects.update(name="root")
        self.create(root, ["machines:read", "api_keys:read"])
        self.client.force_login(self.user)
        url = reverse("update_api_key", args=[key_named("root").pk])
        self.client.post(url, {"name": "root", "permissions": ["api_keys:read"]})
        self.assertEqual(key_named("child").permissions, ["api_keys:read"])
        self.client.post(url, {"name": "root", "permissions": self.MANAGE})
        self.assertEqual(key_named("child").permissions, ["api_keys:read"])

    def test_revoking_a_key_revokes_its_children(self):
        root = _make_key(self.user, self.MANAGE)
        APIKey.objects.update(name="root")
        self.create(root, ["machines:read"])
        other = _make_key(self.user, ["machines:read"])
        self.client.force_login(self.user)
        self.client.post(reverse("revoke_api_key", args=[key_named("root").pk]))
        self.assertIsNotNone(key_named("child").revoked_at)
        self.assertEqual(self.call("GET", reverse("api_machines"), root).status_code, 401)
        self.assertEqual(self.call("GET", reverse("api_machines"), other).status_code, 200)

    def test_people_cannot_grant_what_they_lack(self):
        self.client.force_login(user_with(["api_keys:create", "api_keys:read"], "limited"))
        page = self.client.get(reverse("api_keys"))
        self.assertNotContains(page, 'value="machines:read"')
        response = self.client.post(reverse("create_api_key"), {"name": "x", "permissions": ["machines:read"]})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(APIKey.objects.exists())

    def test_keys_cannot_connect_apps(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse("create_api_key"), {"name": "x", "permissions": ["apps:create"]})
        self.assertEqual(response.status_code, 403)

    def test_the_raw_key_is_never_shown_again(self):
        self.client.force_login(self.user)
        page = self.client.post(reverse("create_api_key"), {"name": "x", "permissions": ["machines:read", "api_keys:read"]})
        raw = page.context["created_key"]
        api_key = key_named("x")
        for response in (
            self.client.get(reverse("api_keys")),
            self.call("GET", reverse("api_api_keys"), raw),
            self.call("GET", reverse("api_api_key", args=[api_key.pk]), raw),
        ):
            self.assertNotContains(response, raw)
            self.assertNotContains(response, api_key.key_hash)


class UserTests(APITestCase):
    def setUp(self):
        super().setUp()
        self.manager = user_with(
            ["machines:read", "users:create", "users:read", "users:update", "users:delete", "users:deactivate"],
            "manager",
        )
        self.client.force_login(self.manager)

    def post(self, name, user=None, **data):
        return self.client.post(reverse(name, args=[user.pk] if user else []), data)

    def test_creating(self):
        new = {"username": "newcomer", "password": "a-long-test-pass-9"}
        self.assertEqual(self.post("create_user", **new, permissions=["vms:read"]).status_code, 403)
        self.assertFalse(User.objects.filter(username="newcomer").exists())
        self.assertRedirects(self.post("create_user", **new, permissions=["machines:read"]), "/settings/users/?notice=created")
        user = User.objects.get(username="newcomer")
        self.assertEqual(user_permissions(user), {"machines:read"})
        self.assertFalse(user.is_superuser or user.is_staff)
        self.assertNotIn(new["password"], str(list(AuditLog.objects.values())))

    def test_changing_permissions(self):
        user = user_with([], "worker")
        response = self.post("update_user", user, username="worker", has_permissions=1, permissions=["vms:read"])
        self.assertEqual(response.status_code, 403)
        self.post("update_user", user, username="worker", has_permissions=1, permissions=["machines:read"])
        self.assertEqual(user_permissions(user), {"machines:read"})

    def test_accounts_with_more_permissions_are_out_of_reach(self):
        # setting their password would be a way to become them
        for user in (self.user, self.admin):
            before = User.objects.get(pk=user.pk).password
            for name in ("update_user", "deactivate_user", "delete_user"):
                response = self.post(name, user, username=user.username, password="another-test-pass-9")
                self.assertEqual(response.status_code, 403, (name, user))
            user.refresh_from_db()
            self.assertEqual((user.password, user.is_active), (before, True))

    def test_nobody_changes_their_own_permissions_or_removes_themselves(self):
        response = self.post("update_user", self.manager, username="manager", has_permissions=1, permissions=["machines:read"])
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.post("deactivate_user", self.manager).status_code, 403)
        self.assertEqual(self.post("delete_user", self.manager).status_code, 403)

    def test_losing_a_permission_takes_it_from_the_keys(self):
        user = user_with(["machines:read", "users:read"], "worker")
        raw = _make_key(user, ["machines:read", "users:read"], "mdk_worker")
        self.post("update_user", user, username="worker", has_permissions=1, permissions=["users:read"])
        api_key = APIKey.objects.get(user=user)
        self.assertEqual(api_key.permissions, ["users:read"])
        self.assertEqual(self.call("GET", reverse("api_machines"), raw).status_code, 403)
        # giving it back to the person doesn't give it back to the key
        self.post("update_user", user, username="worker", has_permissions=1, permissions=["machines:read", "users:read"])
        api_key.refresh_from_db()
        self.assertEqual(api_key.permissions, ["users:read"])

    def test_deactivating_deletes_keys_and_keeps_the_audit_log(self):
        user = user_with(["machines:read"], "worker")
        raw = _make_key(user, ["machines:read"], "mdk_worker")
        client = OAuthClient.objects.create(client_id="c", name="App", redirect_uris=[])
        connection = APIKey.objects.create(
            user=user, name="App", key_prefix="oauth", key_hash="h", permissions=["machines:read"], oauth_client=client)
        self.call("GET", reverse("api_machines"), raw)

        self.post("deactivate_user", user)
        self.assertFalse(APIKey.objects.filter(user=user).exists())
        self.assertFalse(OAuthToken.objects.filter(api_key_id=connection.pk).exists())
        self.assertEqual(self.call("GET", reverse("api_machines"), raw).status_code, 401)
        entry = AuditLog.objects.get(action="machine.list_viewed", outcome="success")
        self.assertEqual((entry.actor, entry.api_key), ("worker", None))
        self.assertIn("key for worker", entry.api_key_name)
        self.assertIn("API key key for worker", str(entry))

        self.post("activate_user", user)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertEqual(user_permissions(user), {"machines:read"})

    def test_deactivated_people_are_signed_out(self):
        user = user_with(["machines:read"], "worker")
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse("api_keys")).status_code, 403)
        User.objects.filter(pk=user.pk).update(is_active=False)
        self.assertEqual(self.client.get(reverse("index")).status_code, 302)

    def test_deleting_keeps_the_audit_log(self):
        user = user_with(["machines:read"], "worker")
        self.call("GET", reverse("api_machines"), _make_key(user, ["machines:read"], "mdk_worker"))
        self.post("delete_user", user)
        self.assertFalse(User.objects.filter(username="worker").exists())
        entry = AuditLog.objects.get(action="machine.list_viewed", outcome="success")
        self.assertEqual((entry.actor, entry.user, entry.api_key), ("worker", None, None))
        self.assertIn("key for worker", entry.api_key_name)

    def test_changes_in_the_django_admin_reach_the_keys_too(self):
        _make_key(self.admin, ["machines:read"])
        self.admin.is_superuser = False
        self.admin.save()
        self.assertEqual(APIKey.objects.get(user=self.admin).permissions, [])
        _make_key(self.user, ["machines:read"])
        self.user.is_active = False
        self.user.save()
        self.assertFalse(APIKey.objects.filter(user=self.user).exists())

    def test_the_api(self):
        self.client.logout()
        key = _make_key(self.manager, ["machines:read", "users:create", "users:update", "users:deactivate"], "mdk_manager")
        new = {"username": "newcomer", "password": "a-long-test-pass-9"}
        # the key's owner could grant this, but the key can't
        self.assertEqual(self.call("POST", reverse("api_users"), key, {**new, "permissions": ["users:read"]}).status_code, 403)
        response = self.call("POST", reverse("api_users"), key, {**new, "permissions": ["machines:read"]})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertNotIn("password", str(response.json()))
        user = User.objects.get(username="newcomer")
        self.assertEqual(self.call("GET", reverse("api_users"), key).status_code, 403)
        # not its owner either, whose password would give it everything they have
        url = reverse("api_user", args=[self.manager.pk])
        self.assertEqual(self.call("PATCH", url, key, {"password": "another-test-pass-9"}).status_code, 403)
        self.assertEqual(self.call("POST", reverse("api_user_deactivate", args=[user.pk]), key).status_code, 200)
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    def test_a_superusers_key_cannot_touch_superusers(self):
        key = _make_key(self.admin, sorted(KEY_PERMISSIONS), "mdk_admin")
        other = User.objects.create_superuser("other-admin", password="pw")
        response = self.call("DELETE", reverse("api_user", args=[other.pk]), key)
        self.assertEqual(response.status_code, 403)


class PermissionTests(TestCase):
    def test_a_key_never_exceeds_its_owner(self):
        user = user_with(["machines:read"])
        raw = _make_key(user, ["machines:read", "vms:read"])
        api_key = APIKey.objects.get(key_hash=hashlib.sha256(raw.encode()).hexdigest())
        self.assertEqual(key_permissions(api_key), {"machines:read"})

    def test_summary(self):
        self.assertEqual(
            [tuple(row) for row in permission_summary(["machines:read", "vms:create", "vms:read", "vms:update", "vms:delete"])],
            [("Machines", "read"), ("Virtual machines", "full access")],
        )


class MigrationTests(TestCase):
    def setUp(self):
        self.migration = importlib.import_module("console.migrations.0032_simple_permissions")

    def run_it(self):
        self.migration.forwards(apps, SimpleNamespace())

    def test_accounts_go_and_the_audit_log_stays(self):
        admin = User.objects.create_superuser("boss")
        worker = full_user("worker")
        _make_key(worker, ["machines:read"])
        _make_key(admin, ["restart_deployment", "machines:write", "settings:read"])
        entry = AuditLog.objects.create(action="x", user=worker, actor="", api_key=APIKey.objects.get(user=worker))
        self.run_it()
        self.assertEqual(list(User.objects.all()), [admin])
        entry.refresh_from_db()
        self.assertEqual((entry.user, entry.api_key, entry.actor), (None, None, "worker"))
        self.assertIn("key for worker", entry.api_key_name)
        self.assertEqual(
            APIKey.objects.get().permissions,
            ["machines:create", "machines:delete", "deployments:update", "networks:update"],
        )

    def test_without_a_superuser_nobody_is_deleted(self):
        full_user("worker")
        self.run_it()
        self.assertTrue(User.objects.filter(username="worker").exists())

    def test_only_real_permissions_come_out(self):
        self.assertLessEqual(set(self.migration.convert(self.migration.CONVERTED)), VALID_PERMISSIONS)


class ReadOnlyPartsTests(TestCase):
    """What is drawn with data from a daemon, the cluster or the automation engine."""

    CHANGES = {
        "partials/deployment_actions.html": (
            {"deployment": {"namespace": "prod", "name": "web", "status": "Running"}, "containers": [{}]},
            "<button", "deployments",
        ),
        "partials/automations_panel.html": ({"automation_target_query": ""}, "Create automation", "automations"),
    }

    def render(self, template, context, held):
        return render_to_string(template, {**context, "can": permission_map(held), "csrf_token": "x"})

    def test_buttons_need_their_permission(self):
        for template, (context, button, sector) in self.CHANGES.items():
            self.assertNotIn(button, self.render(template, context, {f"{sector}:read"}), template)
            self.assertIn(button, self.render(template, context, PERMISSIONS), template)

    @patch("console.vm_views.vm_sessions", return_value=[])
    @patch("console.vm_views.get_vm")
    def test_virtual_machine_page(self, get_vm, _sessions):
        Machine.objects.create(name="box", hostport="127.0.0.1:9", secret_key="s")
        url = reverse("vm_detail", args=["box", "vm1"])
        for status, change in (("running", "vm_stop"), ("stopped", "vm_edit")):
            get_vm.return_value = {"status": status, "config": {"name": "vm1", "vcpus": 1, "memory": 1}}
            for held, shown in ((["vms:read"], False), (["vms:read", "vms:update"], True)):
                self.client.force_login(user_with(held, f"{status}-{shown}"))
                page = self.client.get(url)
                self.assertEqual(reverse(change, args=["box", "vm1"]) in page.content.decode(), shown, (status, held))
                self.assertNotContains(page, reverse("vm_delete", args=["box", "vm1"]))
                self.assertNotContains(page, f'href="{reverse("machine_detail", args=["box"])}"')

    def test_automation_page(self):
        data, _token = stored_webhook()
        Automation.objects.create(automation_id="a1", json_data=data)
        url = reverse("automation_detail", args=["a1"])
        self.client.force_login(user_with(["automations:read"]))
        page = self.client.get(url).content.decode()
        self.assertEqual(re.findall(r'<form[^>]*action="([^"]+)"', page), [])
        self.assertNotIn(reverse("edit_automation", args=["a1"]), page)
        self.assertRegex(page, r'id="toggle"[^>]* disabled')
