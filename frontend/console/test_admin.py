"""The admin pages."""

import json
from datetime import timedelta

from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from .access import ROUTES, SUPERUSER
from .admin_database import _can_add, _is_secret, _tables
from .models import APIKey, AuditLog, Automation, Machine, OAuthClient, RegistryCredential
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
        self.assertEqual(len(names), 9)
        arguments = {"admin_user": [self.admin.pk], **dict.fromkeys(
            ("admin_table", "admin_record", "admin_delete"), ["console.machine"])}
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


class UserPageTests(AdminTestCase):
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


class DatabaseTests(AdminTestCase):
    def url(self, name, table, **query):
        return reverse(name, args=[table], query=query or None)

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
        Automation.objects.create(automation_id="a", json_data={"name": "x"})
        url = self.url("admin_record", "console.automation", pk="a")
        self.assertContains(self.client.get(url), "&quot;name&quot;: &quot;x&quot;")
        response = self.client.post(url, {"json_data": '{"name": '})
        self.assertContains(response, "Enter a valid JSON.", status_code=400)
        self.assertEqual(Automation.objects.get().json_data, {"name": "x"})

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
