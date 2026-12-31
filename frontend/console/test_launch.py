from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse

from .models import AuditLog, Machine
from .test_vm_display_and_files import FakeResponse
from .tests import APITestCase, MCPTestCase, _make_key

SECRET_URL = "https://files.example/setup.exe?token=hunter2"


def variant(desktop, ready):
    return {"desktop": desktop, "ready": ready, "vcpus": 2, "memory_mib": 4096, "disk_gib": 40, "min_memory_mib": 2048, "min_disk_gib": 20}


def system(id, family="linux", ready=False):
    return {"id": id, "name": id, "family": family, "variants": [variant(True, ready)] + ([variant(False, False)] if family == "linux" else [])}


OPTIONS = {
    "intel1": {"arch": "amd64", "max_vcpus": 8, "uploads": True, "systems": [system("debian-13"), system("windows-11", "windows")]},
    "intel2": {"arch": "amd64", "max_vcpus": 8, "systems": [system("debian-13", ready=True), system("windows-11", "windows")]},
    "pi": {"arch": "arm64", "max_vcpus": 4, "uploads": True, "systems": [system("debian-13")]},
}


def launch(name="box", state="preparing", has_vm=False):
    return {"name": name, "system": "debian-13", "system_name": "Debian 13", "desktop": True, "state": state, "has_vm": has_vm,
            "files": [{"url": SECRET_URL, "state": "waiting"}, {"url": "", "name": "a.txt", "size": 5, "state": "uploading"}], "created_at": "2026-12-22T09:00:00Z"}


class FakeDaemons:
    """Answers as the daemons of the machines in OPTIONS."""

    def __init__(self):
        self.posted = []

    def __call__(self, machine, method, path, *, json=None, params=None, **kwargs):
        if machine.name == "old":
            return FakeResponse(404, {"message": "Not Found"})
        if machine.name == "off":
            raise ConnectionError("refused")
        if path == "/api/vms/launch-options":
            return FakeResponse(data=OPTIONS[machine.name])
        if path == "/api/vms/launches":
            return FakeResponse(data=[launch(), launch("done", "ready", True)])
        if path == "/api/vms/launch/content":
            body = kwargs["data"] if isinstance(kwargs["data"], bytes) else b"".join(kwargs["data"])
            self.posted.append((machine.name, method, path, (params, body)))
            received = params["offset"] + len(body)
            return FakeResponse(data={"name": "a.txt", "received": received, "complete": received == 5})
        self.posted.append((machine.name, method, path, json))
        if method == "GET" and params["name"] == "missing":
            return FakeResponse(404, {"error": "this VM wasn't launched from an image"})
        return FakeResponse(data=launch((json or params).get("name") or "chosen"))


class LaunchTests(APITestCase):
    def setUp(self):
        super().setUp()
        for name in ("intel1", "intel2", "pi", "old", "off"):
            Machine.objects.create(name=name, hostport=f"{name}:6337", secret_key="s")
        self.daemons = FakeDaemons()
        patcher = patch("console.shared_folder_views.daemon_request", side_effect=self.daemons)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.key = _make_key(self.user, ["vms:read", "vms:create", "vms:update", "vms:delete"])

    def launch(self, **data):
        return self.call("POST", reverse("api_launches"), self.key, data)

    def test_page_needs_a_signed_in_user(self):
        self.assertEqual(self.client.get(reverse("launch")).status_code, 302)
        self.assertEqual(self.client.get(reverse("launch_options_data")).status_code, 401)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("launch")), 'id="launch"')
        self.assertContains(self.client.get(reverse("index")), reverse("launch"))

    @override_settings(PROXY_HOSTPORT="p:1")
    def test_options_cover_every_machine(self):
        self.client.force_login(self.user)
        data = self.client.get(reverse("launch_options_data")).json()
        self.assertTrue(data["browser_display"])
        machines = {m["machine"]: m for m in data["machines"]}
        self.assertEqual(set(machines), {"intel1", "intel2", "pi", "old", "off"})
        self.assertEqual([entry["name"] for entry in machines["pi"]["launches"]], ["box"])
        self.assertIn("too old for quick launch", machines["old"]["error"])
        self.assertIn("Could not reach", machines["off"]["error"])

    def test_chooses_a_machine(self):
        for request, expected in (
            ({"os": "debian-13", "desktop": True}, "intel2"),  # it has it ready
            ({"os": "debian-13"}, "intel1"),
            ({"os": "debian-13", "arch": "arm64"}, "pi"),
            ({"os": "debian-13", "desktop": True, "machine": "intel1"}, "intel1"),
        ):
            response = self.launch(**request)
            self.assertEqual(response.status_code, 202, response.content)
            self.assertEqual(response.json()["machine"], expected)
        response = self.launch(os="windows-11", arch="arm64", accept_windows_license=True)
        self.assertEqual(response.status_code, 409)
        self.assertIn("No machine can launch windows-11 on arm64", response.json()["error"])
        self.assertEqual(self.launch(os="debian-13", arch="arm64", machine="intel1").status_code, 409)

    def test_passes_the_request_on_without_logging_urls(self):
        self.launch(os="debian-13", urls=[SECRET_URL], name=" box ", memory_mib=4096, desktop=True)
        name, method, path, sent = self.daemons.posted[-1]
        self.assertEqual((name, method, path), ("intel2", "POST", "/api/vms/launch"))
        self.assertEqual(sent, {
            "system": "debian-13", "urls": [SECRET_URL], "files": [], "name": "box", "vcpus": 0, "memory_mib": 4096, "disk_gib": 0,
            "desktop": True, "accept_windows_license": False,
        })
        event = self.last_event()
        self.assertEqual((event.action, event.target_id), ("vm.launched", "intel2/box"))
        self.assertNotIn("hunter2", str(list(AuditLog.objects.values())))

    def test_rejects_bad_input(self):
        for data in (
            {}, {"os": 5}, {"os": "debian-13", "urls": "x"}, {"os": "debian-13", "urls": [1]}, {"os": "debian-13", "arch": "mips"},
            {"os": "debian-13", "vcpus": -1}, {"os": "debian-13", "vcpus": True}, {"os": "debian-13", "desktop": "yes"},
            {"os": "debian-13", "extra": 1}, {"os": "debian-13", "files": "a"}, {"os": "debian-13", "files": [{"name": "a"}]},
            {"os": "debian-13", "files": [{"name": "a", "size": "5"}]}, {"os": "debian-13", "files": [{"name": "a", "size": -1}]},
            {"os": "debian-13", "files": [{"name": "a", "size": 1, "url": ""}]},
        ):
            self.assertEqual(self.launch(**data).status_code, 400, data)
        self.assertEqual(self.daemons.posted, [])

    def test_files_need_a_daemon_that_takes_them(self):
        files = [{"name": "a.txt", "size": 5}]
        # intel2 has the system ready, but would launch the VM without the files
        response = self.launch(os="debian-13", desktop=True, files=files)
        self.assertEqual((response.status_code, response.json()["machine"]), (202, "intel1"))
        self.assertEqual(self.daemons.posted[-1][3]["files"], files)
        response = self.launch(os="debian-13", machine="intel2", files=files)
        self.assertEqual(response.status_code, 502)
        self.assertIn("too old for adding your own files", response.json()["error"])
        Machine.objects.filter(name="intel1").delete()
        response = self.launch(os="debian-13", arch="amd64", files=files)
        self.assertIn("too old for adding your own files", response.json()["error"])
        self.assertEqual(len(self.daemons.posted), 1)

    def test_upload(self):
        url = reverse("api_vm_launch_content", kwargs={"machine_name": "pi", "vm_name": "box"})
        headers = {"Authorization": f"Bearer {self.key}"}

        def put(query, body, key_headers=headers):
            return self.client.put(url + query, body, content_type="application/octet-stream", headers=key_headers)

        before = AuditLog.objects.count()
        self.assertEqual(put("?file=1&offset=0", b"he").json(), {"name": "a.txt", "received": 2, "complete": False})
        self.assertEqual(AuditLog.objects.count(), before)
        self.assertTrue(put("?file=1&offset=2", b"llo").json()["complete"])
        self.assertEqual(self.daemons.posted[-1], ("pi", "PUT", "/api/vms/launch/content", ({"name": "box", "file": 1, "offset": 2}, b"llo")))
        event = self.last_event()
        self.assertEqual((event.action, event.target_id), ("vm.launch_file_uploaded", "pi/box"))
        self.assertEqual((event.metadata["file_path"], event.metadata["size"]), ("a.txt", 5))
        for query in ("", "?file=x", "?file=-1", "?file=1&offset=x"):
            self.assertEqual(put(query, b"a").status_code, 400, query)
        reader = _make_key(self.user, ["vms:read"])
        self.assertEqual(put("?file=1", b"hello", {"Authorization": f"Bearer {reader}"}).status_code, 403)

    def test_status_and_cancel(self):
        url = reverse("api_vm_launch", kwargs={"machine_name": "pi", "vm_name": "box"})
        self.assertEqual(self.call("GET", url, self.key).json()["files"][0]["url"], SECRET_URL)
        reader = _make_key(self.user, ["vms:read"])
        self.assertNotIn("hunter2", self.call("GET", url, reader).content.decode())
        self.assertNotIn("hunter2", self.call("GET", reverse("api_launch_options"), reader).content.decode())
        self.assertEqual(self.call("DELETE", url, reader).status_code, 403)
        self.assertEqual(self.call("POST", reverse("api_launches"), reader, {"os": "debian-13"}).status_code, 403)
        self.assertEqual(self.call("DELETE", url, self.key).status_code, 204)
        missing = reverse("api_vm_launch", kwargs={"machine_name": "pi", "vm_name": "missing"})
        self.assertEqual(self.call("GET", missing, self.key).status_code, 404)


class LaunchMCPTests(MCPTestCase):
    def test_launch_tool(self):
        Machine.objects.create(name="pi", hostport="pi:6337", secret_key="s")
        with patch("console.shared_folder_views.daemon_request", side_effect=FakeDaemons()):
            key = _make_key(self.user, ["vms:read", "vms:create", "vms:update", "vms:delete"])
            result = self.rpc("tools/call", {
                "name": "launch_vm", "arguments": {"os": "debian-13", "urls": [SECRET_URL]},
            }, key=key).json()["result"]
        self.assertFalse(result.get("isError"), result)
        self.assertEqual(result["structuredContent"]["machine"], "pi")
