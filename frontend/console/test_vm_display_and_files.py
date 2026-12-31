import hashlib
import json
from unittest.mock import patch

from django.test import Client, override_settings
from django.urls import reverse

from .models import AuditLog, Machine, ProxySession
from .tests import APITestCase, MCPTestCase, _make_key

VM = {"machine_name": "box", "vm_name": "vm1"}
RUNNING = {"config": {"name": "vm1", "graphics_type": "vnc"}, "status": "running", "browser_display": True}
FOLDER = {
    "enabled": True, "max_bytes": 1 << 30, "used_bytes": 5,
    "mount": {"url": "http://192.168.122.1:6338/secret-token/"},
}


class FakeResponse:
    def __init__(self, status=200, data=None, content=None, headers=None):
        self.status_code = status
        self.content = content if content is not None else json.dumps(data).encode()
        self.text = self.content.decode("utf-8", "replace")
        self.headers = headers or {}
        self.closed = False

    def json(self):
        return json.loads(self.content)

    def iter_content(self, size):
        for start in range(0, len(self.content), size):
            yield self.content[start:start + size]

    def close(self):
        self.closed = True


@override_settings(PROXY_HOSTPORT="proxy.example:7000", PROXY_WEBSOCKET_URL="", PROXY_SESSION_CLAIM_SECONDS=60)
class VMDisplayTests(APITestCase):
    def setUp(self):
        super().setUp()
        self.machine = Machine.objects.create(name="box", hostport="10.0.0.2:6337", secret_key="daemon-secret")
        self.url = reverse("vm_display", kwargs=VM)

    def open(self, vm=RUNNING):
        with patch("console.vm_views.daemon_request", return_value=FakeResponse(data=vm)):
            return self.client.post(self.url)

    def test_display_needs_a_signed_in_user_and_a_csrf_token(self):
        self.assertEqual(self.open().status_code, 401)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        self.assertEqual(strict.post(self.url).status_code, 403)
        self.assertFalse(ProxySession.objects.exists())

    def test_display_session_is_claimed_only_with_its_token(self):
        self.client.force_login(self.user)
        response = self.open()
        self.assertEqual(response.status_code, 201)
        url = response.json()["websocket_url"]
        self.assertTrue(url.startswith("ws://proxy.example:7000/?token="))
        token = url.partition("token=")[2]
        session = ProxySession.objects.get()
        self.assertTrue(session.initial_req_is_http)
        self.assertEqual(session.claim_token_hash, hashlib.sha256(token.encode()).hexdigest())
        self.assertEqual(session.proxy_url, "http://10.0.0.2:6337/api/vms/vm1/display")
        self.assertEqual(self.last_event().action, "vm.display_opened")
        self.assertNotIn(token, str(list(AuditLog.objects.values())))

    @override_settings(PROXY_WEBSOCKET_URL="wss://md-proxy.example")
    def test_browsers_use_the_public_websocket_address(self):
        self.client.force_login(self.user)
        self.assertTrue(self.open().json()["websocket_url"].startswith("wss://md-proxy.example/?token="))
        shell = self.client.get(reverse("shell", kwargs={"machine_name": "box"}))
        self.assertTrue(shell.context["websocket_url"].startswith("wss://md-proxy.example/?token="))

    def test_explains_why_a_display_cannot_be_opened(self):
        self.client.force_login(self.user)
        for change, words in (
            ({"status": "stopped"}, "Start the VM"),
            ({"browser_display": False}, "Stop it and start it again"),
        ):
            response = self.open({**RUNNING, **change})
            self.assertEqual(response.status_code, 409)
            self.assertIn(words, response.json()["error"])
        old_daemon = {k: v for k, v in RUNNING.items() if k != "browser_display"}
        self.assertIn("too old", self.open(old_daemon).json()["error"])
        with override_settings(PROXY_HOSTPORT=None):
            self.assertEqual(self.open().status_code, 503)
        self.assertFalse(ProxySession.objects.exists())

    def test_display_sessions_are_listed_and_closed_with_the_vm(self):
        self.client.force_login(self.user)
        self.open()
        session = ProxySession.objects.get()
        with patch("console.vm_views.daemon_request", return_value=FakeResponse(data=RUNNING)):
            page = self.client.get(reverse("vm_detail", kwargs=VM))
        self.assertContains(page, session.session_id)
        self.assertContains(page, 'id="vm-display"')
        url = reverse("vm_disconnect", kwargs={**VM, "session_id": session.session_id})
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertFalse(ProxySession.objects.exists())

    def test_api_creates_browser_and_raw_sessions(self):
        key = _make_key(self.user, ["vms:read", "vms:create", "vms:update", "vms:delete"])
        url = reverse("api_vm_sessions", kwargs=VM)
        with patch("console.vm_views.daemon_request", return_value=FakeResponse(data=RUNNING)):
            browser = self.call("POST", url, key, {"browser": True}).json()
        self.assertIn("token=", browser["websocket_url"])
        raw = self.call("POST", url, key, {}).json()
        self.assertNotIn("websocket_url", raw)
        listed = {s["session_id"]: s["browser"] for s in self.call("GET", url, key).json()["sessions"]}
        self.assertEqual(listed, {browser["session_id"]: True, raw["session_id"]: False})
        for session_id in listed:
            closing = reverse("api_vm_session", kwargs={**VM, "session_id": session_id})
            self.assertEqual(self.call("DELETE", closing, key).status_code, 204)


class VMEditTests(APITestCase):
    def setUp(self):
        super().setUp()
        Machine.objects.create(name="box", hostport="10.0.0.2:6337", secret_key="daemon-secret")
        self.url = reverse("vm_edit", kwargs=VM)
        self.config = {
            "name": "vm1", "vcpus": 2, "memory_mib": 977, "disk_gib": 9, "boot_file": "seed.iso", "graphics_type": "vnc",
        }
        self.vm = {"config": self.config, "status": "stopped"}
        self.update_response = FakeResponse(data=None)
        self.sent = []
        patcher = patch("console.vm_views.daemon_request", side_effect=self.daemon)
        patcher.start()
        self.addCleanup(patcher.stop)

    def daemon(self, machine, method, path, **kwargs):
        if path == "/api/vms/update":
            self.sent.append((method, kwargs["json"]))
            return self.update_response
        return FakeResponse(data={
            "/api/vms/get": self.vm,
            "/api/vms/boot-files": ["debian.iso"],
            "/api/info": {"memory": 8 << 30, "cpu_num": 4, "storage_capacity": 100 << 30},
        }[path])

    def form(self, **changes):
        return {**{k: v for k, v in self.config.items() if k != "name"}, **changes}

    def test_only_a_stopped_vm_has_an_edit_button_and_form(self):
        self.client.force_login(self.user)
        page = reverse("vm_detail", kwargs=VM)
        self.assertContains(self.client.get(page), self.url)
        form = self.client.get(self.url)
        self.assertContains(form, 'value="977"')
        self.assertContains(form, '<option value="seed.iso" selected>')
        self.assertContains(form, '<option value="debian.iso">')
        for status in ("running", "paused"):
            self.vm["status"] = status
            self.assertNotContains(self.client.get(page), self.url)
            self.assertRedirects(self.client.get(self.url), page)
            self.assertEqual(self.client.post(self.url, self.form(vcpus=3)).status_code, 409)
        self.assertEqual(self.sent, [])

    def test_saves_the_form(self):
        self.assertEqual(self.client.post(self.url, self.form()).status_code, 302)
        self.assertEqual(self.sent, [])  # not signed in
        self.client.force_login(self.user)
        response = self.client.post(self.url, self.form(vcpus=3, disk_gib=20, boot_file="debian.iso"))
        self.assertRedirects(response, reverse("vm_detail", kwargs=VM))
        self.assertEqual(self.sent, [("PATCH", {**self.config, "vcpus": 3, "disk_gib": 20, "boot_file": "debian.iso"})])
        self.assertTrue(AuditLog.objects.filter(action="vm.updated").exists())

    def test_shows_what_is_wrong_and_keeps_what_was_entered(self):
        self.client.force_login(self.user)
        for changes, words in (
            ({"disk_gib": 8}, "smaller"), ({"vcpus": "1.5"}, "whole number"), ({"memory_mib": ""}, "whole number"),
            ({"graphics_type": "x"}, "vnc or spice"),
        ):
            response = self.client.post(self.url, self.form(**changes))
            self.assertContains(response, words, status_code=400)
        self.assertEqual(self.sent, [])
        self.update_response = FakeResponse(400, {"error": "too many vcpus"})
        response = self.client.post(self.url, self.form(vcpus=64))
        self.assertContains(response, "Failed to update VM: too many vcpus", status_code=400)
        self.assertContains(response, 'value="64"', status_code=400)

    def test_api_changes_only_what_it_is_given(self):
        url = reverse("api_vm", kwargs=VM)
        self.assertEqual(self.call("PATCH", url, _make_key(self.user, ["vms:read"]), {"vcpus": 3}).status_code, 403)
        key = _make_key(self.user, ["vms:create", "vms:update", "vms:delete"])
        self.assertEqual(self.call("PATCH", url, key, {}).status_code, 400)
        self.assertEqual(self.call("PATCH", url, key, {"name": "other"}).status_code, 400)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.call("PATCH", url, key, {"memory_mib": 2048}).json()["vm"], self.vm)
        self.assertEqual(self.sent, [("PATCH", {**self.config, "memory_mib": 2048})])


@patch("console.shared_folder_views.daemon_request")
class SharedFolderTests(APITestCase):
    def setUp(self):
        super().setUp()
        self.machine = Machine.objects.create(name="box", hostport="10.0.0.2:6337", secret_key="daemon-secret")
        self.key = _make_key(self.user, ["vms:read", "vms:create", "vms:update", "vms:delete"])

    def url(self, name, prefix="api_vm_", query=""):
        return reverse(prefix + name, kwargs=VM) + query

    def put(self, query, body, **extra):
        return self.client.put(
            self.url("shared_content", query=query), data=body, content_type="application/octet-stream",
            HTTP_AUTHORIZATION=f"Bearer {self.key}", **extra,
        )

    def test_every_page_endpoint_needs_a_user_and_a_csrf_token(self, daemon):
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        for name, methods in (
            ("shared_folder", ("get", "put", "delete")),
            ("shared_files", ("get", "post", "patch", "delete")),
            ("shared_content", ("get", "put")),
        ):
            for method in methods:
                url = self.url(name, "vm_", "?path=x")
                self.assertEqual(getattr(self.client, method)(url).status_code, 401, (name, method))
                if method != "get":
                    self.assertEqual(getattr(strict, method)(url).status_code, 403, (name, method))
        daemon.assert_not_called()

    def test_api_permissions(self, daemon):
        daemon.return_value = FakeResponse(data=FOLDER)
        read_only = _make_key(self.user, ["vms:read"], "mdk_reader")
        other = _make_key(self.user, ["machines:read"], "mdk_other")
        self.assertEqual(self.call("GET", self.url("shared_folder"), other).status_code, 403)
        for name, method in (
            ("shared_folder", "PUT"), ("shared_folder", "DELETE"), ("shared_files", "POST"),
            ("shared_files", "PATCH"), ("shared_files", "DELETE"), ("shared_content", "PUT"),
        ):
            self.assertEqual(self.call(method, self.url(name), read_only, {}).status_code, 403, (name, method))
        # the address would let a read-only key's holder change files
        self.assertNotIn("secret-token", self.call("GET", self.url("shared_folder"), read_only).content.decode())
        self.assertIn("secret-token", self.call("GET", self.url("shared_folder"), self.key).content.decode())

    def test_set_up_and_manage_files(self, daemon):
        daemon.return_value = FakeResponse(data=FOLDER)
        self.assertEqual(self.call("PUT", self.url("shared_folder"), self.key, {"max_gib": 5}).status_code, 200)
        self.assertEqual(daemon.call_args.kwargs["json"], {"name": "vm1", "max_gib": 5})
        self.assertEqual(self.last_event().action, "vm.shared_folder_set")
        for bad in ("5", True, 1.5):
            self.assertEqual(self.call("PUT", self.url("shared_folder"), self.key, {"max_gib": bad}).status_code, 400)

        moved = self.call("PATCH", self.url("shared_files"), self.key, {"path": "a", "new_path": "b/c"})
        self.assertEqual(moved.json(), {"path": "b/c"})
        self.assertIn("Moved a to b/c", self.last_event().description)
        self.assertEqual(self.call("DELETE", self.url("shared_files"), self.key, {"path": "b"}).status_code, 204)
        for path in ("", "/", None, 3):
            self.assertEqual(self.call("DELETE", self.url("shared_files"), self.key, {"path": path}).status_code, 400)

        daemon.return_value = FakeResponse(data={"received": 3, "complete": True})
        created = self.call("POST", self.url("shared_files"), self.key, {"path": "é.txt", "type": "file", "content": "é!"})
        self.assertEqual(created.status_code, 201)
        self.assertEqual(daemon.call_args.kwargs["data"], "é!".encode())
        self.assertEqual(daemon.call_args.kwargs["params"]["total"], 3)

    def test_uploads_are_streamed_to_the_daemon(self, daemon):
        received = []

        def answer(machine, method, path, *, data, params, **kwargs):
            received.append((params, b"".join(data) if not isinstance(data, bytes) else data))
            size = params["offset"] + len(received[-1][1])
            return FakeResponse(data={"received": size, "complete": size == params["total"]})
        daemon.side_effect = answer

        body = bytes(range(256)) * 4000
        self.assertEqual(self.put("?path=dir/big.bin", body).json(), {"received": len(body), "complete": True})
        self.assertEqual(received[-1][1], body)
        self.assertEqual(received[-1][0]["path"], "dir/big.bin")
        self.assertEqual(self.last_event().action, "vm.shared_file_uploaded")

        before = AuditLog.objects.count()
        self.put("?path=x&upload_id=upload-1&offset=0&total=6", b"abc")
        self.assertEqual(AuditLog.objects.count(), before)  # one entry per file, not per part
        self.put("?path=x&upload_id=upload-1&offset=3&total=6", b"def")
        self.assertEqual(AuditLog.objects.count(), before + 1)

        self.assertEqual(self.put("?path=empty", b"").json()["complete"], True)
        for query in ("", "?path=x&offset=1&total=2", "?path=x&upload_id=upload-1&offset=-1&total=2", "?path=x&upload_id=upload-1"):
            self.assertEqual(self.put(query, b"x").status_code, 400, query)

    def test_downloads_are_never_shown_as_a_page(self, daemon):
        upstream = FakeResponse(content=b"<script>alert(1)</script>", headers={"Content-Length": "25"})
        daemon.return_value = upstream
        response = self.call("GET", self.url("shared_content", query="?path=dir/evil.html"), self.key, HTTP_RANGE="bytes=0-")
        self.assertEqual(b"".join(response.streaming_content), upstream.content)
        self.assertEqual(response["Content-Type"], "application/octet-stream")
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="evil.html"')
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("sandbox", response["Content-Security-Policy"])
        self.assertEqual(daemon.call_args.kwargs["headers"], {"Range": "bytes=0-"})
        response.close()
        self.assertTrue(upstream.closed)

    def test_daemon_errors_are_explained(self, daemon):
        for answer, status, words in (
            (FakeResponse(507, {"error": "the shared folder is full"}), 507, "The shared folder is full"),
            (FakeResponse(404, {"error": "no such file or folder"}), 404, "No such file or folder"),
            (FakeResponse(404, {"message": "Not Found"}), 502, "daemon is too old"),
            (FakeResponse(401, {"error": "unauthorized"}), 502, "secret key"),
            (FakeResponse(500, content=b"oops"), 500, "status 500"),
        ):
            daemon.return_value = answer
            response = self.call("GET", self.url("shared_files"), self.key)
            self.assertEqual(response.status_code, status)
            self.assertIn(words, response.json()["error"])
        daemon.side_effect = OSError("refused")
        self.assertEqual(self.call("GET", self.url("shared_files"), self.key).status_code, 503)


@patch("console.shared_folder_views.daemon_request")
class SharedFolderMCPTests(MCPTestCase):
    def test_reading_a_huge_file_keeps_only_its_beginning(self, daemon):
        Machine.objects.create(name="box", hostport="10.0.0.2:6337", secret_key="daemon-secret")

        class Endless(FakeResponse):
            def iter_content(self, size):
                while True:
                    yield b"a" * size
        daemon.return_value = Endless(content=b"")
        key = _make_key(self.user, ["vms:read"])
        response = self.client.post(
            "/mcp", content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {key}",
            data={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "read_vm_shared_file", "arguments": {"machine": "box", "vm": "vm1", "path": "big.log"},
            }},
        )
        self.assertNotIn("isError", response.json()["result"], response.json())
        text = response.json()["result"]["content"][0]["text"]
        self.assertTrue(text.startswith("aaaa"))
        self.assertTrue(text.endswith("(truncated)"))
        self.assertLess(len(text), 201_000)
        self.assertTrue(daemon.return_value.closed)
