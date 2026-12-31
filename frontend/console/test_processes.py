from unittest.mock import patch

from django.urls import reverse

from .models import AuditLog, Machine
from .permissions import PERMISSIONS
from .test_vm_display_and_files import FakeResponse
from .testing import user_with
from .tests import APITestCase

BOX = {"machine_name": "box"}
LIST = {"memory_capacity": 100, "processes": [{"pid": 1, "name": "init", "command": "init --token hunter2"}]}


@patch("console.shared_folder_views.daemon_request")
class ProcessesTests(APITestCase):
    def setUp(self):
        super().setUp()
        Machine.objects.create(name="box", hostport="10.0.0.2:6337", secret_key="daemon-secret")
        self.url = reverse("processes_data", kwargs=BOX)

    def test_they_take_permission_to_update_machines(self, daemon):
        self.assertIn(self.call("GET", self.url).status_code, (302, 401))
        self.client.force_login(user_with([p for p in PERMISSIONS if p != "machines:update"]))
        self.assertEqual(self.call("GET", self.url).status_code, 403)
        page = self.client.get(reverse("machine_detail", kwargs=BOX))
        self.assertNotContains(page, 'id="processes"')
        self.assertNotContains(page, 'id="services-preview"')
        daemon.assert_not_called()

    def test_reading(self, daemon):
        self.client.force_login(self.admin)
        page = self.client.get(reverse("machine_detail", kwargs=BOX))
        self.assertContains(page, self.url)
        self.assertContains(page, reverse("services_data", kwargs=BOX))
        daemon.assert_not_called()  # the page loads them itself

        daemon.return_value = FakeResponse(data=LIST)
        self.assertEqual(self.call("GET", self.url).json(), LIST)
        self.assertEqual(self.last_event().action, "machine.processes_viewed")
        self.assertNotIn("hunter2", str(list(AuditLog.objects.values())))

        before = AuditLog.objects.count()
        self.call("GET", self.url + "?refresh=1")
        self.assertEqual(AuditLog.objects.count(), before)

    def test_old_daemons(self, daemon):
        self.client.force_login(self.admin)
        daemon.return_value = FakeResponse(404, {"message": "Not Found"})
        self.assertIn("too old for showing processes", self.call("GET", self.url).json()["error"])
