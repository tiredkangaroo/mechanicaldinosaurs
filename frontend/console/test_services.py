from unittest.mock import patch

from django.test import Client
from django.urls import reverse

from .models import AuditLog, Machine
from .permissions import PERMISSIONS
from .test_vm_display_and_files import FakeResponse
from .testing import user_with
from .tests import APITestCase

BOX = {"machine_name": "box"}
APP = {**BOX, "service_name": "my-app.service"}
SERVICE = {"name": "my-app.service", "active": "active", "content": "[Service]\n", "revision": "abc"}


@patch("console.shared_folder_views.daemon_request")
class ServicesTests(APITestCase):
    def setUp(self):
        super().setUp()
        Machine.objects.create(name="box", hostport="10.0.0.2:6337", secret_key="daemon-secret")
        self.client.force_login(self.admin)

    def send(self, method, name, kwargs, data=None):
        return self.call(method, reverse(name, kwargs=kwargs), data=data)

    def test_they_take_permission_to_update_machines(self, daemon):
        routes = [
            ("GET", "services", BOX), ("GET", "create_service", BOX), ("GET", "service_detail", APP),
            ("GET", "services_data", BOX), ("POST", "services_data", BOX), ("GET", "service_data", APP),
            ("PUT", "service_data", APP), ("DELETE", "service_data", APP), ("POST", "service_action", APP),
            ("GET", "service_logs", APP),
        ]
        self.client.force_login(user_with([p for p in PERMISSIONS if p != "machines:update"]))
        for method, name, kwargs in routes:
            self.assertEqual(self.send(method, name, kwargs).status_code, 403, (method, name))
        self.assertNotContains(self.client.get(reverse("machine_detail", kwargs=BOX)), reverse("services", kwargs=BOX))
        self.client.logout()
        for method, name, kwargs in routes:
            self.assertIn(self.send(method, name, kwargs).status_code, (302, 401), (method, name))
        daemon.assert_not_called()

    def test_changes_need_a_csrf_token(self, daemon):
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.admin)
        response = strict.post(
            reverse("service_action", kwargs=APP), {"action": "stop"}, content_type="application/json")
        self.assertEqual(response.status_code, 403)
        daemon.assert_not_called()

    def test_pages(self, daemon):
        self.assertContains(self.client.get(reverse("machine_detail", kwargs=BOX)), reverse("services", kwargs=BOX))
        for name, kwargs in (("services", BOX), ("create_service", BOX), ("service_detail", APP)):
            self.assertEqual(self.send("GET", name, kwargs).status_code, 200)
        self.assertEqual(self.send("GET", "services", {"machine_name": "none"}).status_code, 404)
        daemon.assert_not_called()  # pages load what they show themselves

    def test_reading(self, daemon):
        daemon.return_value = FakeResponse(data=[SERVICE])
        self.assertEqual(self.send("GET", "services_data", BOX).json(), {"services": [SERVICE]})
        daemon.return_value = FakeResponse(data=SERVICE)
        self.assertEqual(self.send("GET", "service_data", APP).json(), SERVICE)
        self.assertEqual(daemon.call_args.kwargs["params"], {"name": "my-app.service"})
        daemon.return_value = FakeResponse(data={"lines": ["one"]})
        self.assertEqual(self.send("GET", "service_logs", APP).json(), {"lines": ["one"]})
        self.assertEqual(self.last_event().action, "service.logs_viewed")

        before = AuditLog.objects.count()
        self.client.get(reverse("service_logs", kwargs=APP) + "?refresh=1")
        self.assertEqual(AuditLog.objects.count(), before)

    def test_changing(self, daemon):
        daemon.return_value = FakeResponse(data=SERVICE)
        secret = "[Service]\nEnvironment=TOKEN=hunter2\n"
        created = self.send("POST", "services_data", BOX, {"name": "my-app.service", "content": secret})
        self.assertEqual(created.status_code, 201)
        self.assertEqual(daemon.call_args.kwargs["json"], {"name": "my-app.service", "content": secret, "revision": ""})
        self.assertEqual(self.last_event().action, "service.created")
        self.assertEqual(self.last_event().target_id, "box/my-app.service")

        self.assertEqual(self.send("PUT", "service_data", APP, {"content": secret, "revision": "abc"}).status_code, 200)
        self.assertEqual(daemon.call_args.kwargs["json"]["revision"], "abc")
        self.assertEqual(self.last_event().action, "service.updated")

        self.assertEqual(self.send("POST", "service_action", APP, {"action": "stop"}).status_code, 200)
        self.assertEqual(daemon.call_args.kwargs["json"], {"name": "my-app.service", "action": "stop"})
        self.assertEqual(self.last_event().description, "Stopped service my-app.service on machine box")

        self.assertEqual(self.send("DELETE", "service_data", APP).status_code, 204)
        self.assertEqual(self.last_event().action, "service.deleted")
        self.assertNotIn("hunter2", str(list(AuditLog.objects.values())))

    def test_bad_input_never_reaches_the_daemon(self, daemon):
        for method, name, kwargs, data in (
            ("POST", "services_data", BOX, {"name": "a.service"}),
            ("POST", "services_data", BOX, {"name": 1, "content": "x"}),
            ("PUT", "service_data", APP, {"content": "x"}),  # could overwrite someone else's change
            ("POST", "service_action", APP, {"action": "kill"}),
            ("POST", "service_action", APP, {"action": ["stop"]}),
        ):
            self.assertEqual(self.send(method, name, kwargs, data).status_code, 400, data)
        daemon.assert_not_called()

    def test_daemon_errors_are_passed_on(self, daemon):
        daemon.return_value = FakeResponse(409, {"error": "the file was changed"})
        response = self.send("PUT", "service_data", APP, {"content": "x", "revision": "old"})
        self.assertEqual((response.status_code, response.json()["error"]), (409, "The file was changed"))
        self.assertEqual(self.last_event().outcome, "failure")
        daemon.return_value = FakeResponse(404, {"message": "Not Found"})  # it has no such route
        self.assertIn("too old for managing services", self.send("GET", "services_data", BOX).json()["error"])
