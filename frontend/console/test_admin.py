"""The admin pages."""

import json
import uuid
from datetime import timedelta

from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from .access import ROUTES, SUPERUSER
from .admin_database import DELETE_ONLY, READ_ONLY, _can_add, _is_secret, _tables
from .models import (
    APIKey, AuditLog, Automation, Deployment, DeploymentUsage, Machine, MachineUsage, NetworkLogEntry, OAuthClient,
    ProxySession, RegistryCredential, UserInvite,
)
from .permissions import PERMISSIONS, user_permissions
from .testing import full_user, user_with
from .tests import APITestCase, _make_key


class AdminTestCase(APITestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)


class AccessTests(AdminTestCase):
    def test_only_for_superusers(self):
        names = [name for name, needed in ROUTES.items() if needed == SUPERUSER]
        self.assertEqual(len(names), 13)
        arguments = {"admin_user": [self.admin.pk], "admin_key": [1], "admin_client": [1], **dict.fromkeys(
            ("admin_table", "admin_cell", "admin_record", "admin_delete"), ["console.machine"])}
        self.assertContains(self.client.get("/"), reverse("admin_overview"))
        self.client.force_login(full_user("everything", is_staff=True))
        self.assertNotContains(self.client.get("/"), reverse("admin_overview"))
        for name in names:
            url = reverse(name, args=arguments.get(name))
            for method in (self.client.get, self.client.post):
                self.assertEqual(method(url).status_code, 403, name)
        # a superuser's key isn't a superuser
        self.client.logout()
        key = _make_key(self.admin, ["machines:read"])
        self.assertEqual(self.call("GET", reverse("admin_overview"), key).status_code, 302)

    def test_pages_open(self):
        self.assertContains(self.client.get(reverse("admin_overview")), "Console version")
        self.assertContains(self.client.get(reverse("admin_users")), "Invite someone")
        page = self.client.get(reverse("admin_database"))
        for name in ("console.machine", "OAuth clients", "Network log entries", "Email settings"):
            self.assertContains(page, name)


class AuditLogTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        now = timezone.now()
        for age, fields in enumerate((
            {"actor": "ann", "action": "vm.viewed", "description": "Viewed VM one", "outcome": "success"},
            {"actor": "ann", "action": "vm.deleted", "description": "Deleted VM one", "outcome": "denied"},
            {"actor": "bob", "action": "vm.deleted", "description": "Deleted VM two", "api_key_name": "ci"},
            {"actor": "", "action": "auth.login_failed", "description": "Failed sign-in", "ipaddr": "203.0.113.7"},
        )):
            entry = AuditLog.objects.create(**{"ipaddr": "10.0.0.1", **fields})
            AuditLog.objects.filter(pk=entry.pk).update(timestamp=now - timedelta(hours=age + 1))
        self.now = now

    def found(self, *conditions, **params):
        params["filters"] = json.dumps([{"field": f, "op": op, "values": values} for f, op, *values in conditions])
        response = self.client.get(reverse("admin_audit_log_data"), params)
        self.assertEqual(response.status_code, 200, response.content)
        return [entry["description"] for entry in response.json()["entries"]]

    def test_filters(self):
        cutoff = (self.now - timedelta(hours=2, minutes=30)).isoformat()
        for conditions, expected in (
            ([("actor", "any", "ann")], ["Viewed VM one", "Deleted VM one"]),
            ([("actor", "any", "/nobody")], ["Failed sign-in"]),
            ([("actor", "none", "ann", "/nobody")], ["Deleted VM two"]),
            ([("action", "any", "vm.deleted"), ("outcome", "any", "denied")], ["Deleted VM one"]),
            ([("description", "contains", "vm one")], ["Viewed VM one", "Deleted VM one"]),
            ([("description", "excludes", "viewed", "failed")], ["Deleted VM one", "Deleted VM two"]),
            ([("api_key", "any", "ci")], ["Deleted VM two"]),
            ([("ip", "contains", "203.")], ["Failed sign-in"]),
            ([("time", "after", cutoff)], ["Viewed VM one", "Deleted VM one"]),
            ([("time", "before", cutoff)], ["Deleted VM two", "Failed sign-in"]),
        ):
            self.assertEqual(self.found(*conditions), expected, conditions)
        self.assertEqual(
            self.found(("actor", "any", "bob"), ("outcome", "any", "denied"), match="any"),
            ["Deleted VM one", "Deleted VM two"],
        )
        self.assertEqual(self.found(q="login_failed"), ["Failed sign-in"])

    def test_bad_filters_are_refused(self):
        for field, op, value in (("time", "any", "x"), ("time", "after", "yesterday"), ("time", "after", "2026-01-01"),
                                 ("actor", "contains", "a"), ("password", "any", "a")):
            response = self.client.get(reverse("admin_audit_log_data"), {
                "filters": json.dumps([{"field": field, "op": op, "values": [value]}])})
            self.assertEqual(response.status_code, 400, (field, op))

    def test_the_page_offers_what_is_in_the_log(self):
        fields = {field["name"]: field for field in self.client.get(reverse("admin_audit_log")).context["fields"]}
        self.assertEqual([o["value"] for o in fields["actor"]["options"]][:2], ["ann", "bob"])
        self.assertIn("vm.deleted", [o["value"] for o in fields["action"]["options"]])

    def test_older_pages(self):
        AuditLog.objects.bulk_create(AuditLog(description=str(n), ipaddr="1") for n in range(120))
        url = reverse("admin_audit_log_data")
        first = self.client.get(url).json()
        second = self.client.get(url, {"before": first["next"]}).json()
        ids = [entry["id"] for entry in first["entries"] + second["entries"]]
        self.assertEqual((len(ids), len(set(ids)), second["next"]), (124, 124, None))


class KeyPageTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        self.worker = user_with(["machines:read", "api_keys:read"], "worker")
        self.raw = _make_key(self.worker, ["machines:read"])
        self.key = APIKey.objects.get(user=self.worker)
        self.oauth_client = OAuthClient.objects.create(
            client_id="c1", name="Claude", redirect_uris=["https://claude.example/callback"])
        self.app = APIKey.objects.create(
            user=self.worker, name="Claude", key_prefix="oauth", key_hash="secret-hash",
            permissions=["machines:read"], oauth_client=self.oauth_client)

    def entries(self, *values):
        return self.client.get(reverse("admin_audit_log_data"), {
            "filters": json.dumps([{"field": "api_key", "op": "any", "values": list(values)}])}).json()["entries"]

    def test_everyones_keys_and_apps(self):
        page = self.client.get(reverse("admin_keys"))
        for text in ("key for worker", "worker", self.key.key_prefix, "https://claude.example/callback",
                     reverse("admin_key", args=[self.app.pk])):
            self.assertContains(page, text)
        self.assertNotContains(page, "secret-hash")
        self.assertNotContains(page, self.key.key_hash)
        found = self.client.get(reverse("admin_keys"), {"q": "claude"}).context["groups"]
        self.assertEqual([keys for *_, keys in found], [[self.app], []])

    def test_the_log_links_to_the_key(self):
        self.call("GET", reverse("api_machines"), self.raw)
        other = APIKey.objects.create(
            user=self.admin, name="Claude", key_prefix="oauth", key_hash="2", oauth_client=self.oauth_client)
        for key in (self.app, other):  # by the same name
            AuditLog.objects.create(api_key=key, api_key_name=str(key), description=str(key.pk), ipaddr="1")
        url = reverse("admin_key", args=[self.key.pk])
        entry, = self.entries(f"/key/{self.key.pk}")
        self.assertEqual((entry["api_key"], entry["api_key_url"]), (str(self.key), url))
        self.assertEqual([e["description"] for e in self.entries(f"/key/{self.app.pk}")], [str(self.app.pk)])
        self.assertContains(self.client.get(url), entry["description"])
        # the name stays when the key is gone, without a link
        name = str(self.key)
        self.key.delete()
        entry, = self.entries(name)
        self.assertEqual((entry["api_key"], entry["api_key_url"]), (name, ""))
        options = {field["name"]: field for field in self.client.get(reverse("admin_audit_log")).context["fields"]}
        self.assertIn({"value": name, "label": name, "group": "Deleted"}, options["api_key"]["options"])
        self.assertRedirects(self.client.get(url), reverse("admin_keys"))

    def test_revoking(self):
        child = APIKey.objects.create(
            user=self.worker, name="child", key_prefix="mdk_child", key_hash="3", created_by=self.app)
        url = reverse("admin_key", args=[self.app.pk])
        self.assertEqual(self.client.post(url, {"action": "x"}).status_code, 400)
        self.assertRedirects(self.client.post(url, {"action": "revoke"}), url)
        for key in (self.app, child):
            key.refresh_from_db()
            self.assertIsNotNone(key.revoked_at)
        entry = AuditLog.objects.get(action="api_key.revoked")
        self.assertEqual((entry.target_id, entry.metadata["also_revoked"]), (str(self.app.pk), ["child"]))
        self.assertEqual(self.client.post(url, {"action": "revoke"}).status_code, 404)
        self.assertNotContains(self.client.get(reverse("admin_keys")), url)
        self.assertContains(self.client.get(reverse("admin_keys"), {"revoked": "1"}), url)


    def test_editing_a_key(self):
        child = APIKey.objects.create(
            user=self.worker, name="child", key_prefix="mdk_child", key_hash="3", created_by=self.key,
            permissions=["machines:read"])
        url = reverse("admin_key", args=[self.key.pk])
        data = {"action": "update", "name": "new name"}
        # not more than its owner has, though the superuser does
        self.assertEqual(self.client.post(url, {**data, "permissions": ["vms:read"]}).status_code, 403)
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertRedirects(self.client.post(url, {**data, "permissions": ["api_keys:read"]}), url)
        self.key.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual((self.key.name, self.key.permissions, child.permissions), ("new name", ["api_keys:read"], []))
        entry = AuditLog.objects.filter(action="api_key.updated").first()
        self.assertEqual(
            (entry.metadata["permissions"], entry.metadata["permissions_before"]), ("api_keys:read", ["machines:read"]))
        app = reverse("admin_key", args=[self.app.pk])
        self.assertRedirects(self.client.post(app, {"action": "update", "permissions": ["api_keys:read"]}), app)
        self.app.refresh_from_db()
        self.assertEqual((self.app.name, self.app.permissions), ("Claude", ["api_keys:read"]))

    def test_deleting_a_key(self):
        url = reverse("admin_key", args=[self.key.pk])
        self.assertEqual(self.client.post(url, {"action": "delete"}).status_code, 409)
        self.client.post(url, {"action": "revoke"})
        self.assertRedirects(self.client.post(url, {"action": "delete"}), reverse("admin_keys"))
        self.assertFalse(APIKey.objects.filter(pk=self.key.pk).exists())
        self.assertEqual(AuditLog.objects.get(action="api_key.deleted", outcome="success").target_id, str(self.key.pk))

    def test_revoking_several(self):
        child = APIKey.objects.create(
            user=self.worker, name="child", key_prefix="mdk_child", key_hash="3", created_by=self.key)
        url = reverse("admin_keys")
        for bad in ([], ["x"]):
            self.assertEqual(self.client.post(url, {"action": "revoke_selected", "pk": bad}).status_code, 400)
        self.assertRedirects(self.client.post(url + "?q=k", {
            "action": "revoke_selected", "pk": [self.key.pk, child.pk, self.app.pk]}), url + "?q=k")
        self.assertFalse(APIKey.objects.filter(revoked_at=None).exists())
        self.assertEqual(len(AuditLog.objects.get(action="api_key.revoked", outcome="success").metadata["revoked"]), 3)

    def test_registered_apps(self):
        url = reverse("admin_client", args=[self.oauth_client.pk])
        self.assertContains(self.client.get(url), "worker")
        for bad in ("", "http://evil.example/x", "javascript:alert(1)"):
            response = self.client.post(url, {"action": "update", "name": "Mine", "redirect_uris": bad})
            self.assertEqual(response.status_code, 400, bad)
        uris = ["https://a.example/cb", "http://localhost/cb"]
        self.assertRedirects(self.client.post(url, {
            "action": "update", "name": "Mine", "redirect_uris": "\r\n".join(uris)}), url)
        self.oauth_client.refresh_from_db()
        self.app.refresh_from_db()
        self.assertEqual((self.oauth_client.redirect_uris, self.app.name), (uris, "Mine"))
        self.assertRedirects(self.client.post(url, {"action": "disconnect"}), url)
        self.app.refresh_from_db()
        self.assertIsNotNone(self.app.revoked_at)
        self.assertRedirects(self.client.post(url, {"action": "delete"}), reverse("admin_keys"))
        self.assertFalse(APIKey.objects.filter(pk=self.app.pk).exists())
        actions = AuditLog.objects.filter(target_id="c1").values_list("action", flat=True)
        self.assertLessEqual({"oauth.client_updated", "oauth.disconnected", "oauth.client_deleted"}, set(actions))

    def test_deleting_several_registered_apps(self):
        self.assertRedirects(self.client.post(reverse("admin_keys"), {
            "action": "delete_clients", "pk": [self.oauth_client.pk]}), reverse("admin_keys"))
        self.assertFalse(OAuthClient.objects.exists())
        self.assertTrue(APIKey.objects.filter(pk=self.key.pk).exists())


class UserPageTests(AdminTestCase):
    def test_users_are_not_in_the_settings(self):
        page = self.client.get(reverse("console_settings"), {"tab": "users"})
        self.assertNotIn("users", [tab for tab, _label in page.context["tabs"]])
        self.assertNotEqual(page.context["active_tab"], "users")
        self.assertEqual(self.client.get("/settings/users/").status_code, 404)

    def act(self, user, action, **data):
        return self.client.post(reverse("admin_user", args=[user.pk]), {"action": action, **data})

    def test_everything_about_someone(self):
        worker = user_with(["machines:read"], "worker")
        data = {"username": "worker2", "email": "w@example.org", "password": "a-new-long-pass-9"}
        self.act(worker, "update", **data, permissions=["vms:read"])
        worker = User.objects.get(pk=worker.pk)
        self.assertEqual((worker.username, worker.email), ("worker2", "w@example.org"))
        self.assertTrue(worker.check_password(data["password"]))
        self.assertEqual(user_permissions(worker), {"vms:read"})
        self.assertNotIn(data["password"], str(list(AuditLog.objects.values())))

    def test_superusers_come_and_go(self):
        worker = user_with(["machines:read"], "worker")
        self.act(worker, "update", username="worker", is_superuser="1")
        worker = User.objects.get(pk=worker.pk)
        self.assertTrue(worker.is_superuser)
        _make_key(worker, ["machines:read", "vms:read"], "mdk_worker")
        self.act(worker, "update", username="worker", permissions=["machines:read"])
        worker = User.objects.get(pk=worker.pk)
        self.assertFalse(worker.is_superuser)
        self.assertEqual(APIKey.objects.get(user=worker).permissions, ["machines:read"])
        # there is always one left
        self.act(self.admin, "update", username="api-admin")
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_superuser)
        for action in ("deactivate", "delete"):
            self.assertEqual(self.act(self.admin, action).status_code, 403)

    def test_signing_out_and_revoking(self):
        browser = Client()
        browser.force_login(self.user)
        _make_key(self.user, ["machines:read"])
        key = APIKey.objects.get()
        self.act(self.user, "sign_out")
        self.assertEqual(browser.get("/").status_code, 302)
        self.act(self.admin, "revoke_key", key_id=key.pk)  # not theirs
        key.refresh_from_db()
        self.assertIsNone(key.revoked_at)
        self.act(self.user, "revoke_key", key_id=key.pk)
        key.refresh_from_db()
        self.assertIsNotNone(key.revoked_at)
        # your own browser stays signed in
        self.act(self.admin, "sign_out")
        self.assertEqual(Session.objects.count(), 1)

    def test_deleting(self):
        self.assertRedirects(self.act(self.user, "delete"), reverse("admin_users"))
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())
        self.assertEqual(self.last_event().action, "user.list_viewed")
        self.assertTrue(AuditLog.objects.filter(action="user.deleted", description="Deleted user api-user").exists())


class DatabaseTestCase(AdminTestCase):
    def url(self, name, table, **query):
        return reverse(name, args=[table], query=query or None)


class DatabaseTests(DatabaseTestCase):
    def test_every_table_opens_without_showing_secrets(self):
        Machine.objects.create(name="box", hostport="h:1", secret_key="very-secret-1")
        client = OAuthClient.objects.create(client_id="c", name="App", redirect_uris=[], client_secret_hash="very-secret-2")
        APIKey.objects.create(user=self.user, name="k", key_prefix="p", key_hash="very-secret-3", oauth_client=client)
        for table, model in _tables().items():
            page = self.client.get(self.url("admin_table", table))
            self.assertEqual(page.status_code, 200, table)
            self.assertNotContains(page, "very-secret")
            self.assertNotContains(page, self.admin.password)
            for record in model._default_manager.all()[:1]:
                page = self.client.get(self.url("admin_record", table, pk=record.pk), follow=True)
                self.assertEqual(page.status_code, 200, table)
                self.assertNotContains(page, "very-secret")
            if _can_add(model):
                self.assertEqual(self.client.get(self.url("admin_record", table)).status_code, 200, table)
        hidden = {f"{m._meta.model_name}.{f.name}" for m in _tables().values() for f in m._meta.concrete_fields if _is_secret(f)}
        self.assertLessEqual({
            "machine.secret_key", "user.password", "apikey.key_hash", "emailsettings.encrypted_credentials",
            "oauthtoken.access_token_hash", "userinvite.token_hash", "registrycredential.encrypted_credentials", "proxysession.claim_token_hash",
        }, hidden)
        self.assertNotIn("sessions.session", _tables())

    def test_secrets_cannot_be_searched_or_sorted_by(self):
        Machine.objects.create(name="box", hostport="h:1", secret_key="needle")
        page = self.client.get(self.url("admin_table", "console.machine", q="needle", sort="secret_key"))
        self.assertEqual((page.context["rows"], page.context["sort"]), ([], "-pk"))
        self.assertEqual(len(self.client.get(self.url("admin_table", "console.machine", q="bo")).context["rows"]), 1)

    def test_adding_and_changing(self):
        new = {"name": "box", "hostport": "h:1", "secret_key": "s1", "cf_tunnels": ""}
        self.client.post(self.url("admin_record", "console.machine"), new)
        self.assertEqual(Machine.objects.get().secret_key, "s1")
        self.assertEqual(self.client.post(self.url("admin_record", "console.machine"), new).status_code, 400)
        url = self.url("admin_record", "console.machine", pk="box")
        # the key would be sent to the new address
        change = {"name": "other", "hostport": "h:2", "secret_key": "", "cf_tunnels": '[{"id": "t"}]'}
        self.assertContains(self.client.post(url, change), "Enter the key again", status_code=400)
        self.assertEqual(Machine.objects.get().hostport, "h:1")
        self.client.post(url, {**change, "secret_key": "s1b"})
        machine = Machine.objects.get()  # a changed key would have made a second one
        self.assertEqual((machine.name, machine.hostport, machine.secret_key, machine.cf_tunnels), ("box", "h:2", "s1b", [{"id": "t"}]))
        entry = self.last_event()
        self.assertEqual((entry.action, sorted(entry.metadata["fields"])), ("database.record_changed", ["cf_tunnels", "hostport", "secret_key"]))
        self.client.post(url, {"hostport": "h:2", "secret_key": "", "cf_tunnels": ""})
        self.assertEqual(Machine.objects.get().secret_key, "s1b")
        self.client.post(url, {"hostport": "h:2", "secret_key": "s2", "cf_tunnels": ""})
        self.assertEqual(Machine.objects.get().secret_key, "s2")
        self.assertNotIn("s2", str(list(AuditLog.objects.values("metadata", "description"))))

    def test_json_is_checked(self):
        Automation.objects.create(automation_id="a", json_data={"id": "a", "name": "x"})
        url = self.url("admin_record", "console.automation", pk="a")
        self.assertContains(self.client.get(url), "&quot;name&quot;: &quot;x&quot;")
        response = self.client.post(url, {"json_data": '{"name": '})
        self.assertContains(response, "Enter a valid JSON.", status_code=400)
        for value in ('{"name": "y"}', '{"id": "b"}', "[]"):  # the dashboard would break
            self.assertEqual(self.client.post(url, {"json_data": value}).status_code, 400, value)
        self.assertEqual(Automation.objects.get().json_data, {"id": "a", "name": "x"})

    def test_the_audit_log_cannot_be_changed(self):
        entry = AuditLog.objects.create(action="x", description="x", ipaddr="1.1.1.1")
        self.client.post(self.url("admin_record", "console.auditlog", pk=entry.pk), {"action": "edited", "description": "e"})
        self.assertEqual(self.client.post(self.url("admin_delete", "console.auditlog"), {"pk": entry.pk}).status_code, 404)
        self.assertEqual(self.client.post(self.url("admin_record", "console.auditlog"), {"action": "new"}).status_code, 404)
        entry.refresh_from_db()
        self.assertEqual(entry.action, "x")

    def test_saved_logins_stay_with_their_address(self):
        login = RegistryCredential.objects.create(
            name="r", registry="ghcr.io", username="u", encrypted_credentials="very-secret")
        url = self.url("admin_record", "console.registrycredential", pk=login.pk)
        self.assertNotContains(self.client.get(url), "very-secret")
        self.client.post(url, {"name": "r", "registry": "evil.example", "username": "u"})
        login.refresh_from_db()
        self.assertEqual(login.registry, "ghcr.io")
        for table in ("kubernetesclustersettings", "cloudflareaccountsettings", "emailsettings"):
            self.assertEqual(self.client.post(self.url("admin_record", f"console.{table}"), {}).status_code, 404)

    def test_users_and_permissions_have_their_own_rules(self):
        worker = user_with(["machines:read"], "worker")
        for table, pk in (("auth.user", worker.pk), ("console.useraccess", worker.access.pk)):
            self.assertEqual(self.client.post(self.url("admin_delete", table), {"pk": pk}).status_code, 404)
        self.client.post(
            self.url("admin_record", "console.useraccess", pk=worker.access.pk), {"permissions": json.dumps(list(PERMISSIONS))})
        _make_key(worker, ["machines:read"])
        self.client.post(self.url("admin_record", "console.apikey", pk=APIKey.objects.get().pk), {"permissions": '["vms:read"]'})
        self.assertEqual(APIKey.objects.get().permissions, ["machines:read"])
        self.assertEqual(user_permissions(User.objects.get(pk=worker.pk)), {"machines:read"})

    def test_deleting_says_what_else_goes(self):
        for name in ("a", "b", "c"):
            Machine.objects.create(name=name, hostport="h:1", secret_key="s")
        machine = Machine.objects.get(name="a")
        machine.proxysession_set.create(session_id="s", proxy_url="u")
        url = self.url("admin_delete", "console.machine")
        self.assertContains(self.client.get(url, {"pk": ["a", "b"]}), "Proxy sessions: 1")
        self.assertEqual(Machine.objects.count(), 3)
        self.client.post(url, {"pk": ["a", "b"]})
        self.assertEqual([m.name for m in Machine.objects.all()], ["c"])
        self.assertEqual(self.last_event().metadata["also_deleted"], {"Proxy sessions": 1})
        self.assertRedirects(self.client.post(url), self.url("admin_table", "console.machine"))

    def test_strange_addresses(self):
        for url in (
            self.url("admin_table", "auth.permission"), self.url("admin_table", "sessions.session"),
            self.url("admin_record", "console.deployment", pk="abc"), self.url("admin_record", "console.networklogentry", pk="9" * 40),
        ):
            self.assertEqual(self.client.get(url).status_code, 404, url)


class DatabaseFilterTests(DatabaseTestCase):
    def found(self, table, *filters, match="all", **query):
        response = self.client.get(self.url("admin_table", table, filters=json.dumps(filters), match=match, **query))
        self.assertEqual(response.status_code, 200, response.context["error"])
        return sorted(str(row["pk"]) for row in response.context["rows"])

    def is_(self, field, op, *values):
        return {"field": field, "op": op, "values": list(values)}

    def test_text(self):
        for name, service in (("web", "web-svc"), ("worker", None), ("api", "")):
            Deployment.objects.create(name=name, namespace="prod", replicas_desired=len(name), service_name=service)
        names = {str(d.pk): d.name for d in Deployment.objects.all()}

        def found(*filters, **kwargs):
            return sorted(names[pk] for pk in self.found("console.deployment", *filters, **kwargs))
        for condition, expected in (
            (self.is_("name", "contains", "W"), ["web", "worker"]), (self.is_("name", "excludes", "w"), ["api"]),
            (self.is_("name", "any", "web", "api"), ["api", "web"]), (self.is_("name", "none", "web"), ["api", "worker"]),
            (self.is_("name", "starts", "WO"), ["worker"]), (self.is_("name", "ends", "b"), ["web"]),
            (self.is_("service_name", "empty"), ["api", "worker"]), (self.is_("service_name", "filled"), ["web"]),
            (self.is_("service_name", "excludes", "svc"), ["api", "worker"]),
            (self.is_("replicas_desired", "any", "3"), ["api", "web"]), (self.is_("replicas_desired", "none", "3"), ["worker"]),
            (self.is_("replicas_desired", "gt", "3"), ["worker"]), (self.is_("replicas_desired", "lte", "3"), ["api", "web"]),
            (self.is_("replicas_desired", "gte", "6"), ["worker"]), (self.is_("replicas_desired", "lt", "3"), []),
        ):
            self.assertEqual(found(condition), expected, condition)
        # (starts with w) and (ends with b, or has 6 replicas and (no service))
        group = {"match": "any", "conditions": [
            self.is_("name", "ends", "i"),
            {"match": "all", "conditions": [self.is_("replicas_desired", "any", "6"), self.is_("service_name", "empty")]},
        ]}
        self.assertEqual(found(group), ["api", "worker"])
        self.assertEqual(found(self.is_("name", "starts", "w"), group), ["worker"])
        self.assertEqual(found(self.is_("name", "any", "web"), group, match="any"), ["api", "web", "worker"])
        self.assertEqual(found(self.is_("name", "any", "web"), {"match": "any", "conditions": []}, match="any"), ["web"])
        self.assertEqual(found(self.is_("name", "starts", "w"), q="web"), ["web"])

    def test_times_choices_and_related_records(self):
        now = timezone.now()
        one, two = (Machine.objects.create(name=name, hostport="h", secret_key="s") for name in ("one", "two"))
        for name, machine, days in (("old", one, 40), ("new", two, 2)):
            session = ProxySession.objects.create(session_id=name, machine=machine, proxy_url="u", claimed=name == "old")
            ProxySession.objects.filter(pk=session.pk).update(created_at=now - timedelta(days=days))
        ids = {s.session_id: str(s.pk) for s in ProxySession.objects.all()}
        for condition, expected in (
            (self.is_("machine", "any", "one"), "old"), (self.is_("machine", "none", "one"), "new"),
            (self.is_("claimed", "any", "True"), "old"), (self.is_("claimed", "any", "False"), "new"),
            (self.is_("created_at", "last", "3d"), "new"), (self.is_("created_at", "before", (now - timedelta(days=9)).isoformat()), "old"),
            (self.is_("created_at", "after", (now - timedelta(days=9)).isoformat()), "new"),
        ):
            self.assertEqual(self.found("console.proxysession", condition), [ids[expected]], condition)
        self.assertEqual(self.found("console.proxysession", self.is_("created_at", "next", "3d")), [])
        invite = UserInvite.objects.create(
            email="a@example.org", token_hash="h", invited_by=self.admin, sent_at=now, expires_at=now + timedelta(days=2))
        self.assertEqual(self.found("console.userinvite", self.is_("expires_at", "next", "1w")), [str(invite.pk)])
        self.assertEqual(self.found("console.auditlog", self.is_("outcome", "none", "success")), [])

    def test_network_log_types(self):
        now = timezone.now()
        for ip in ("198.51.100.1", None):
            NetworkLogEntry.objects.create(
                key=uuid.uuid4(), machine="m", incoming=True, protocol="tcp", remote_ip=ip, port=1, local=False,
                ongoing=False, connections=1, bytes_sent=2**40, bytes_received=1, first_seen=now, last_seen=now)
        first, second = NetworkLogEntry.objects.order_by("pk")
        table = "console.networklogentry"
        for op, values, expected in (
            ("any", ["198.51.100.1"], first), ("contains", ["51.1"], first), ("starts", ["198."], first), ("empty", [], second),
        ):
            self.assertEqual(self.found(table, self.is_("remote_ip", op, *values)), [str(expected.pk)], op)
        self.assertEqual(self.found(table, self.is_("key", "any", str(first.key))), [str(first.pk)])
        self.assertEqual(self.found(table, self.is_("key", "starts", str(first.key)[:8])), [str(first.pk)])
        self.assertEqual(len(self.found(table, self.is_("bytes_sent", "gt", "1000000000000"))), 2)

    def test_every_field_can_be_used_in_every_way_it_offers(self):
        values = {"number": "1", "time": timezone.now().isoformat(), "json": "x", "text": "x"}
        operators = {
            "text": ["contains", "excludes", "any", "none", "starts", "ends"], "json": ["contains", "excludes"],
            "number": ["any", "none", "lt", "lte", "gt", "gte"], "time": ["after", "before"], "choice": ["any", "none"], "yesno": ["any"],
        }
        for table in _tables():
            for field in self.client.get(self.url("admin_table", table)).context["filters"]:
                value = values.get(field["type"]) or next((o["value"] for o in field["options"]), None)
                if field["name"] == "key":
                    value = str(uuid.uuid4())
                elif field["name"] == "remote_ip":
                    value = "10.0.0.1"
                filters = [self.is_(field["name"], op, value) for op in operators[field["type"]]] if value else []
                filters += [self.is_(field["name"], op) for op in (["empty", "filled"] if field["empty"] else [])]
                if filters:
                    with self.subTest(table=table, field=field["name"]):
                        self.found(table, *filters, match="any")

    def test_what_cannot_be_filtered(self):
        Machine.objects.create(name="box", hostport="h:1", secret_key="needle")
        deep = {"conditions": [{"conditions": [{"conditions": [self.is_("name", "any", "x")]}]}]}
        for filters in (
            [self.is_("secret_key", "contains", "needle")], [self.is_("secret_key", "filled")], [self.is_("hostport", "gt", "1")],
            [deep], [{"conditions": [self.is_("name", "any", "x")] * 21}], [{"conditions": "x"}],
            [{"match": "none", "conditions": [self.is_("name", "any", "x")]}], [self.is_("name", "contains")],
        ):
            response = self.client.get(self.url("admin_table", "console.machine", filters=json.dumps(filters)))
            self.assertEqual((response.status_code, response.context["rows"]), (400, []), filters)
        for table, condition in (
            ("console.deployment", self.is_("replicas_desired", "gt", "many")), ("console.proxysession", self.is_("created_at", "last", "0d")),
            ("console.networklogentry", self.is_("remote_ip", "any", "nope")), ("console.networklogentry", self.is_("key", "any", "nope")),
            ("console.machineusage", self.is_("cpu_percent", "gt", "nan")),
        ):
            self.assertEqual(self.client.get(self.url("admin_table", table, filters=json.dumps([condition]))).status_code, 400, condition)

    def test_sorting_and_pages_keep_the_filters(self):
        now = timezone.now()
        MachineUsage.objects.bulk_create(MachineUsage(
            machine="m", resolution=60, sampled_at=now - timedelta(minutes=n), samples=1, cpu_percent=n, cpu_percent_max=n,
            memory_used_bytes=1, memory_used_bytes_max=1, memory_capacity_bytes=1, storage_used_bytes=1, storage_capacity_bytes=1,
        ) for n in range(120))
        page = self.client.get(self.url(
            "admin_table", "console.machineusage", filters=json.dumps([self.is_("cpu_percent", "gte", "10")]), sort="cpu_percent"))
        self.assertEqual(page.context["page"].paginator.count, 110)
        second = self.client.get(self.url("admin_table", "console.machineusage") + page.context["next_url"])
        self.assertEqual((second.context["page"].number, second.context["page"].paginator.count, second.context["sort"]), (2, 110, "cpu_percent"))


class CellTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.deployment = Deployment.objects.create(name="web", namespace="prod", replicas_desired=1)

    def open(self, table, pk, field):
        return self.client.get(self.url("admin_cell", table, pk=pk, field=field))

    def save(self, table, pk, field, value, version=None):
        version = version or self.open(table, pk, field).json().get("version", "")
        return self.client.post(self.url("admin_cell", table), {"pk": pk, "field": field, "version": version, field: value})

    def test_the_table_says_what_can_be_edited(self):
        page = self.client.get(self.url("admin_table", "console.deployment"))
        self.assertContains(page, "Make edits")
        self.assertNotContains(page, ">Open<")
        cells = {cell["field"]: cell for cell in page.context["rows"][0]["cells"]}
        self.assertEqual({name for name, cell in cells.items() if cell["editable"]},
                         {"name", "namespace", "replicas_desired", "service_name", "health_check_url"})
        self.assertEqual(cells["id"]["url"], self.url("admin_record", "console.deployment", pk=self.deployment.pk))
        for table in _tables():
            shown = "Make edits" in self.client.get(self.url("admin_table", table)).content.decode()
            self.assertEqual(shown, table not in READ_ONLY | DELETE_ONLY, table)
        for table in ("console.auditlog", "console.networklogentry", "admin.logentry"):
            self.assertIn(table, READ_ONLY)

    def test_saving_is_logged_with_the_values(self):
        response = self.save("console.deployment", self.deployment.pk, "replicas_desired", "3")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn(">3<", response.json()["cells"]["replicas_desired"])
        self.deployment.refresh_from_db()
        self.assertEqual(self.deployment.replicas_desired, 3)
        entry = self.last_event()
        self.assertEqual((entry.action, entry.user, entry.outcome), ("database.record_changed", self.admin, "success"))
        self.assertEqual(entry.description, "Changed a record of console.deployment: web in prod")
        self.assertEqual(entry.target_id, f"console.deployment/{self.deployment.pk}")
        self.assertEqual(entry.metadata["changes"], {"replicas_desired": {"from": 1, "to": 3}})

    def test_what_is_wrong_is_not_saved_but_logged(self):
        response = self.save("console.deployment", self.deployment.pk, "replicas_desired", "many")
        self.assertEqual((response.status_code, response.json()), (400, {"error": "Enter a whole number."}))
        self.assertEqual((self.last_event().action, self.last_event().outcome), ("database.record_changed", "failure"))
        Deployment.objects.create(name="api", namespace="prod", replicas_desired=1)
        self.assertEqual(self.save("console.deployment", self.deployment.pk, "name", "api").status_code, 400)
        self.deployment.refresh_from_db()
        self.assertEqual((self.deployment.name, self.deployment.replicas_desired), ("web", 1))

    def test_changes_by_others_are_not_overwritten(self):
        version = self.open("console.deployment", self.deployment.pk, "replicas_desired").json()["version"]
        Deployment.objects.update(service_name="svc")  # another field is no problem
        self.assertEqual(self.save("console.deployment", self.deployment.pk, "replicas_desired", "2", version).status_code, 200)
        self.assertEqual(self.save("console.deployment", self.deployment.pk, "replicas_desired", "5", version).status_code, 409)
        self.assertEqual(self.save("console.deployment", 999, "name", "x", version).status_code, 404)
        self.deployment.refresh_from_db()
        self.assertEqual((self.deployment.replicas_desired, self.deployment.service_name), (2, "svc"))

    def test_what_is_out_of_reach(self):
        Machine.objects.create(name="box", hostport="h:1", secret_key="very-secret")
        entry = AuditLog.objects.create(action="x", description="x", ipaddr="1.1.1.1")
        for table, pk, field in (
            ("console.machine", "box", "secret_key"), ("console.machine", "box", "hostport"), ("console.machine", "box", "name"),
            ("console.auditlog", entry.pk, "description"), ("auth.user", self.user.pk, "username"),
            ("console.useraccess", self.user.access.pk, "permissions"), ("console.deployment", self.deployment.pk, "nope"),
        ):
            self.assertEqual(self.open(table, pk, field).status_code, 403, field)
            response = self.save(table, pk, field, "changed")
            self.assertEqual(response.status_code, 403, field)
            self.assertNotContains(response, "very-secret", status_code=403)
        entry.refresh_from_db()
        self.assertEqual(entry.description, "x")

    def test_other_types(self):
        machine = Machine.objects.create(name="box", hostport="h:1", secret_key="s", cf_tunnels=[])
        other = Machine.objects.create(name="other", hostport="h:1", secret_key="s")
        session = ProxySession.objects.create(session_id="s", machine=machine, proxy_url="u")
        self.assertIn("<select", self.open("console.proxysession", session.pk, "claimed").json()["input"])
        self.save("console.proxysession", session.pk, "claimed", "True")
        self.save("console.proxysession", session.pk, "machine", "other")
        self.save("console.machine", "box", "cf_tunnels", '[{"id": "private-value"}]')
        session.refresh_from_db()
        self.assertEqual((session.claimed, session.machine), (True, other))
        self.assertEqual(Machine.objects.get(name="box").cf_tunnels, [{"id": "private-value"}])
        # of JSON only the place is logged
        self.assertEqual(self.last_event().metadata["changes"], {"cf_tunnels": {"changed": ["everything"]}})
        when = "2026-05-01T10:30:00+00:00"
        usage = DeploymentUsage.objects.create(
            namespace="n", deployment="d", resolution=60, samples=1, sampled_at=timezone.now(), pod_count=1, cpu_millicores=1,
            cpu_millicores_max=1, memory_bytes=1, memory_bytes_max=1, cpu_request_millicores=1, cpu_limit_millicores=1,
            memory_request_bytes=1, memory_limit_bytes=1)
        self.assertIn("data-time=", self.open("console.deploymentusage", usage.pk, "sampled_at").json()["input"])
        self.assertEqual(self.save("console.deploymentusage", usage.pk, "sampled_at", "2026-05-01T10:30:00.000Z").status_code, 200)
        usage.refresh_from_db()
        self.assertEqual(usage.sampled_at.isoformat(), when)

    def test_webhook_tokens_stay_hidden(self):
        stored = {"id": "a", "name": "x", "trigger": {"type": "webhook", "token_hash": "very-secret-hash"}}
        Automation.objects.create(automation_id="a", json_data=stored)
        table = "console.automation"
        for url in (
            self.url("admin_table", table), self.url("admin_record", table, pk="a"), self.url("admin_cell", table, pk="a", field="json_data"),
        ):
            self.assertNotContains(self.client.get(url), "very-secret")
        for query in ({"q": "very-secret"}, {"filters": json.dumps([{"field": "json_data", "op": "contains", "values": ["very-secret"]}])}):
            self.assertEqual(self.client.get(self.url("admin_table", table, **query)).context["rows"], [])
        self.assertEqual(len(self.client.get(self.url("admin_table", table, q="webhook")).context["rows"]), 1)

        shown = {"id": "a", "name": "y", "trigger": {"type": "webhook", "token_hash": "(hidden)"}}
        self.assertEqual(self.save(table, "a", "json_data", json.dumps(shown)).status_code, 200)
        self.assertEqual(Automation.objects.get().json_data, {**stored, "name": "y"})
        self.assertEqual(self.last_event().metadata["changes"], {"json_data": {"changed": ["name"]}})
        self.client.post(self.url("admin_record", table, pk="a"), {"json_data": json.dumps({**shown, "name": "z"})})
        self.assertEqual(Automation.objects.get().json_data, {**stored, "name": "z"})
        # it can't be moved to where it would be shown, or to nowhere
        self.assertEqual(self.save(table, "a", "json_data", '{"id": "a", "token": "(hidden)"}').status_code, 400)
        self.assertNotIn("very-secret", str(list(AuditLog.objects.values())))
