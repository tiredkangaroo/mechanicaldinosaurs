"""Registry logins: which one an image needs, reading images with it, and giving it to Kubernetes."""

import json
import os
from base64 import b64decode, b64encode
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from kubernetes import client
from kubernetes.client.rest import ApiException

from . import image_inspect, k3_views, pull_secrets
from .credential_crypto import encrypt_credentials
from .image_inspect import ImageUnavailable
from .models import AuditLog, RegistryCredential, RegistryPullSecret
from .ops import OperationError
from .registry_credentials import login_for
from .test_deploy import FakeRegistry, FakeResponse
from .testing import full_user, user_with
from .tests import APITestCase, _make_key

BASIC = "Basic " + b64encode(b"me:hunter2").decode()


class RegistryTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        key = patch.dict(os.environ, {"CONSOLE_CREDENTIALS_ENCRYPTION_KEY": Fernet.generate_key().decode()})
        key.start()
        self.addCleanup(key.stop)

    def login(self, registry="ghcr.io", path="", password="hunter2"):
        return RegistryCredential.objects.create(
            name=f"{registry} {path}", registry=registry, path=path, username="me",
            encrypted_credentials=encrypt_credentials({"password": password}))

    def patched(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()


class MatchingTests(RegistryTestCase):
    def test_the_most_specific_login_is_used(self):
        whole, org, app = self.login(), self.login(path="my-org"), self.login(path="my-org/app")
        hub = self.login("docker.io")
        for host, repository, expected in (
            ("ghcr.io", "other/app", whole), ("ghcr.io", "my-org/web", org), ("ghcr.io", "my-org/app", app),
            ("ghcr.io", "my-org/app/worker", app), ("ghcr.io", "my-organization/app", whole),
            ("GHCR.io", "x", whole), ("registry-1.docker.io", "library/nginx", hub), ("quay.io", "x/y", None),
        ):
            with self.subTest(repository):
                self.assertEqual(login_for(host, repository), expected)


class PrivateRegistry(FakeRegistry):
    """Only gives a token to the right login."""

    def get(self, url, headers, **_):
        if url.startswith("https://auth.example/") and headers.get("Authorization") != BASIC:
            self.requests.append((url, headers))
            return FakeResponse(401)
        return super().get(url, headers)


class PrivateImageTests(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.registry = PrivateRegistry()
        self.patched("console.image_inspect.requests.Session", return_value=self.registry)

    def test_a_saved_login_is_tried_right_away(self):
        with self.assertRaises(ImageUnavailable) as caught:
            image_inspect.read_image("ghcr.io/me/app")
        self.assertTrue(caught.exception.denied)
        login = self.login(password="wrong")
        with self.assertRaisesRegex(ImageUnavailable, "login for ghcr.io was refused"):
            image_inspect.read_image("ghcr.io/me/app")
        login.encrypted_credentials = encrypt_credentials({"password": "hunter2"})
        login.save()
        self.assertEqual(image_inspect.read_image("ghcr.io/me/app")["architectures"], ["amd64"])
        # the password only goes to where tokens come from
        for url, headers in self.registry.requests:
            if headers.get("Authorization", "").startswith("Basic"):
                self.assertTrue(url.startswith("https://auth.example/token?"))

    def test_the_password_does_not_follow_redirects(self):
        registry, sent = image_inspect._Registry("r.example", "app", ("me", "hunter2")), []

        def get(url, headers, **_):
            sent.append((url, headers.get("Authorization")))
            if "r.example" in url:
                return FakeResponse(302, headers={"Location": "https://elsewhere.example/x"})
            return FakeResponse(body=b"{}")

        registry.send_basic = True
        with patch.object(self.registry, "get", side_effect=get):
            registry.fetch("blobs/x")
        self.assertEqual(sent, [("https://r.example/v2/app/blobs/x", BASIC), ("https://elsewhere.example/x", None)])

    def test_registries_without_tokens(self):
        def get(url, headers, **_):
            if headers.get("Authorization") == BASIC:
                return FakeResponse(body=b"{}")
            return FakeResponse(401, headers={"WWW-Authenticate": 'Basic realm="r"'})

        with patch.object(self.registry, "get", side_effect=get):
            self.assertTrue(image_inspect.check_login("r.example", "me", "hunter2"))
            with self.assertRaisesRegex(ImageUnavailable, "r.example refused this login"):
                image_inspect.check_login("r.example", "me", "wrong")

    def test_an_unreadable_login_is_explained(self):
        self.login()
        with patch.dict(os.environ, {"CONSOLE_CREDENTIALS_ENCRYPTION_KEY": Fernet.generate_key().decode()}):
            with self.assertRaisesRegex(ImageUnavailable, "cannot be decrypted"):
                image_inspect.read_image("ghcr.io/me/app")


class ClusterTestCase(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.patched("console.k3.configure")
        core, apps = "console.k3.kube_core_api.", "console.k3.kube_app_api."
        self.patch_secret = self.patched(core + "patch_namespaced_secret")
        self.create_secret = self.patched(core + "create_namespaced_secret")
        self.create_volume = self.patched(core + "create_namespaced_persistent_volume_claim")
        self.patched(core + "list_namespaced_service", return_value=SimpleNamespace(items=[]))
        self.create = self.patched(apps + "create_namespaced_deployment")
        self.patch = self.patched(apps + "patch_namespaced_deployment")
        self.read = self.patched(apps + "read_namespaced_deployment")

    def running(self, image="ghcr.io/me/app", secrets=()):
        self.read.return_value = client.V1Deployment(
            metadata=client.V1ObjectMeta(name="web", namespace="default"),
            spec=client.V1DeploymentSpec(
                replicas=1, selector=client.V1LabelSelector(match_labels={"app": "web"}),
                template=client.V1PodTemplateSpec(spec=client.V1PodSpec(
                    containers=[client.V1Container(name="web", image=image)],
                    image_pull_secrets=[client.V1LocalObjectReference(name=name) for name in secrets] or None,
                )),
            ),
        )

    def patched_secrets(self):
        spec = self.patch.call_args.kwargs["body"]["spec"]["template"].get("spec", {})
        return [secret["name"] for secret in spec["imagePullSecrets"]] if "imagePullSecrets" in spec else None

    def auths(self, call):
        body = call.call_args.kwargs["body"]
        data = body["data"] if isinstance(body, dict) else body.data
        return json.loads(b64decode(data[".dockerconfigjson"]))["auths"]


class PullSecretTests(ClusterTestCase):
    def test_the_secret_is_created_once_and_has_every_login(self):
        self.login(path="my-org")
        self.login("docker.io")
        self.patch_secret.side_effect = ApiException(status=404)
        pull_secrets.save_pull_secret("prod")
        secret = self.create_secret.call_args.kwargs["body"]
        self.assertEqual((secret.metadata.name, secret.type), (pull_secrets.SECRET_NAME, "kubernetes.io/dockerconfigjson"))
        auths = self.auths(self.create_secret)
        self.assertEqual(set(auths), {"ghcr.io/my-org", "https://index.docker.io/v1/"})
        self.assertEqual(auths["ghcr.io/my-org"]["auth"], BASIC.removeprefix("Basic "))
        self.create_secret.reset_mock()
        self.patch_secret.side_effect = None
        pull_secrets.save_pull_secret("prod")
        self.create_secret.assert_not_called()
        self.assertEqual(RegistryPullSecret.objects.count(), 1)

    def test_a_secret_created_meanwhile_is_updated(self):
        self.login()
        self.patch_secret.side_effect = [ApiException(status=404), None]
        self.create_secret.side_effect = ApiException(status=409)
        pull_secrets.save_pull_secret("prod")
        self.assertEqual(self.patch_secret.call_count, 2)

    def test_failures_never_repeat_the_password(self):
        self.login()
        error = ApiException(status=422, reason="Invalid")
        error.body = "hunter2"
        self.patch_secret.side_effect = error
        with self.assertRaises(OperationError) as caught:
            pull_secrets.save_pull_secret("prod")
        self.assertIn("HTTP 422", caught.exception.message)
        self.assertNotIn("hunter2", caught.exception.message)

    def test_removed_logins_leave_every_namespace(self):
        for name in ("a", "gone", "z"):
            RegistryPullSecret.objects.create(namespace=name)
        self.patch_secret.side_effect = lambda name, namespace, **_: (
            (_ for _ in ()).throw(ApiException(status=404)) if namespace == "gone" else None)
        self.assertEqual(pull_secrets.update_pull_secrets(), "")
        self.assertEqual(self.auths(self.patch_secret), {})
        self.assertEqual(self.patch_secret.call_count, 3)
        self.assertEqual([record.namespace for record in RegistryPullSecret.objects.order_by("namespace")], ["a", "z"])
        self.patch_secret.side_effect = OSError("no route")
        self.assertIn("couldn't be reached", pull_secrets.update_pull_secrets())
        self.assertEqual(RegistryPullSecret.objects.count(), 2)  # to try again


class DeployPrivateImageTests(ClusterTestCase):
    def deploy(self, image):
        k3_views.create_deployment(name="web", image=image, persistent_storage={"size": "1Gi", "mount_path": "/d"})
        return self.create.call_args.kwargs["body"].spec.template.spec.image_pull_secrets

    def test_only_images_with_a_login_get_the_secret(self):
        self.login()
        self.assertIsNone(self.deploy("nginx"))
        self.patch_secret.assert_not_called()
        self.assertEqual(self.deploy("ghcr.io/me/app:1"), [{"name": pull_secrets.SECRET_NAME}])

    def test_nothing_is_created_without_access_to_secrets(self):
        self.login()
        self.patch_secret.side_effect = ApiException(status=403)
        with self.assertRaisesRegex(OperationError, "kubernetes-rbac.yaml"):
            self.deploy("ghcr.io/me/app")
        self.create_volume.assert_not_called()
        self.create.assert_not_called()

    def test_changing_the_image_keeps_other_pull_secrets(self):
        self.login()
        self.running("nginx", secrets=["mine"])
        k3_views.update_deployment_spec("default", "web", {"image": "ghcr.io/me/app"})
        self.assertEqual(self.patched_secrets(), ["mine", pull_secrets.SECRET_NAME])
        self.running(secrets=[pull_secrets.SECRET_NAME])
        k3_views.update_deployment_spec("default", "web", {"image": "ghcr.io/me/app:2"})
        self.assertIsNone(self.patched_secrets())

    def test_other_changes_do_not_start_new_pods(self):
        self.login()
        self.running()
        k3_views.update_deployment_spec("default", "web", {"replicas": 3})
        self.assertIsNone(self.patched_secrets())
        self.patch_secret.assert_not_called()

    def test_a_restart_picks_up_a_new_login(self):
        self.running()
        k3_views.restart_deployment_pods("default", "web")
        self.read.assert_not_called()  # nothing is saved
        self.login()
        k3_views.restart_deployment_pods("default", "web")
        self.assertEqual(self.patched_secrets(), [pull_secrets.SECRET_NAME])
        # what already runs can always be restarted
        self.patch_secret.side_effect = ApiException(status=403)
        with self.assertLogs("console.pull_secrets", "WARNING"):
            k3_views.restart_deployment_pods("default", "web")
        self.assertIsNone(self.patched_secrets())

    def test_why_a_pod_waits(self):
        def status(reason, message=None):
            waiting = SimpleNamespace(reason=reason, message=message)
            return SimpleNamespace(container_statuses=[SimpleNamespace(state=SimpleNamespace(waiting=waiting))])

        self.assertIsNone(k3_views._waiting(status("ContainerCreating")))
        self.assertIsNone(k3_views._waiting(SimpleNamespace(container_statuses=None)))
        self.assertEqual(
            k3_views._waiting(status("ImagePullBackOff", "denied")),
            {"reason": "ImagePullBackOff", "message": "denied", "image_pull": True})
        self.assertFalse(k3_views._waiting(status("CrashLoopBackOff"))["image_pull"])


NEW = {"registry": "ghcr.io", "path": "my-org", "username": "me", "password": "hunter2"}


class SettingsPageTests(ClusterTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(full_user())

    def post(self, name, registry_id=None, /, **data):
        kwargs = {"registry_id": registry_id} if registry_id else {}
        return self.client.post(reverse(name, kwargs=kwargs), data, follow=True)

    def test_save_change_and_delete(self):
        RegistryPullSecret.objects.create(namespace="prod")
        page = self.post("create_registry", **NEW)
        self.assertContains(page, "Login saved.")
        login = RegistryCredential.objects.get()
        self.assertEqual((login.name, login.scope), ("ghcr.io/my-org", "ghcr.io/my-org"))
        self.assertNotIn("hunter2", login.encrypted_credentials)
        self.assertNotContains(page, "hunter2")
        self.assertEqual(self.auths(self.patch_secret)["ghcr.io/my-org"]["password"], "hunter2")

        self.post("update_registry", login.pk, **{**NEW, "password": "", "path": "", "name": login.name})
        self.assertEqual(RegistryCredential.objects.get().name, "ghcr.io")
        self.assertEqual(self.auths(self.patch_secret)["ghcr.io"]["password"], "hunter2")

        self.patch_secret.side_effect = OSError("down")
        page = self.post("delete_registry", login.pk)
        self.assertContains(page, "Login deleted.")
        self.assertContains(page, "couldn&#x27;t be reached")
        self.assertFalse(RegistryCredential.objects.exists())
        events = AuditLog.objects.filter(action__startswith="settings.registry.").order_by("id")
        self.assertEqual([entry.action.rsplit(".")[-1] for entry in events], ["created", "updated", "deleted"])
        self.assertNotIn("hunter2", str(list(events.values())))

    def test_mistakes(self):
        self.login(path="taken")
        for changes, reason in (
            ({"registry": "ghcr"}, "address as in image names"), ({"registry": "a b.c"}, "address as in image names"),
            ({"registry": "index.docker.io"}, "Docker Hub can only"), ({"path": "a//b"}, "valid path"),
            ({"username": "a:b"}, "without a colon"), ({"password": ""}, "Enter a password"),
            ({"registry": "https://GHCR.io/Taken/", "path": ""}, "already is a login"), ({"name": "x" * 101}, "too long"),
        ):
            with self.subTest(changes):
                page = self.post("create_registry", **{**NEW, **changes})
                self.assertContains(page, reason, status_code=409 if "already" in reason else 400)
                self.assertNotContains(page, "hunter2", status_code=page.status_code)
        self.assertEqual(RegistryCredential.objects.count(), 1)

    def test_a_saved_password_is_only_sent_to_its_registry(self):
        login = self.login()
        with patch("console.registry_views.check_login") as check:
            for changes in ({"registry": "evil.example"}, {"username": "other"}):
                body = {**NEW, "password": "", "registry_id": login.pk, **changes}
                answer = self.client.post(reverse("test_registry"), body, content_type="application/json")
                self.assertEqual(answer.status_code, 400)
                self.assertIn("password again", answer.json()["error"])
                self.assertContains(
                    self.post("update_registry", login.pk, **{**NEW, "password": "", **changes}), "password again",
                    status_code=400)
            check.assert_not_called()
            self.client.post(reverse("test_registry"), {**NEW, "password": "", "path": "", "registry_id": login.pk},
                             content_type="application/json")
            check.assert_called_once_with("ghcr.io", "me", "hunter2", "")

    @patch("console.k3_views.deployment_details")
    def test_the_deployment_page_says_why_an_image_is_not_pulled(self, details):
        details.return_value = {
            "deployment": {"name": "web", "namespace": "default", "status": "Critical", "labels": {}, "replicas_desired": 1},
            "containers": [], "service_ports": [], "image_problems": [],
            "pods": [{"name": "web-1", "status": "Pending",
                      "waiting": {"reason": "ImagePullBackOff", "message": "<denied>", "image_pull": True}}],
        }
        url = reverse("deployment_detail_data", kwargs={"namespace": "default", "deployment_name": "web"})
        workload = self.client.get(url).json()["workload"]
        self.assertIn("<strong>ImagePullBackOff</strong> &lt;denied&gt;", workload)
        self.assertIn(reverse("registries"), workload)

    def test_needs_permission(self):
        self.client.force_login(user_with(["deployments:create"], username="deployer"))
        self.assertEqual(self.client.get(reverse("registries")).status_code, 403)
        self.assertNotContains(self.client.get(reverse("deploy")), "data-registries-url")


class RegistryAPITests(APITestCase, RegistryTestCase):
    def setUp(self):
        super().setUp()
        RegistryTestCase.setUp(self)
        self.key = _make_key(self.user, ["credentials:write"], "mdk_registries")

    def test_everything(self):
        created = self.call("POST", reverse("api_settings_registries"), self.key, NEW)
        self.assertEqual(created.status_code, 201, created.content)
        login = reverse("api_settings_registry", args=[created.json()["id"]])
        changed = self.call("PATCH", login, self.key, {"name": "Org"}).json()
        self.assertEqual((changed["name"], changed["path"], changed["warning"]), ("Org", "my-org", ""))
        self.assertEqual(self.call("PATCH", login, self.key, {}).status_code, 400)
        for url in (login, reverse("api_settings_registries"), reverse("api_settings")):
            answer = self.call("GET", url, self.key)
            self.assertContains(answer, "my-org")
            self.assertNotContains(answer, "hunter2")
        with patch("console.registry_views.check_login", return_value=True) as check:
            test = {"registry_id": created.json()["id"], "image": "ghcr.io/my-org/app"}
            url = reverse("api_settings_registries_test")
            self.assertIn("can read", self.call("POST", url, self.key, test).json()["message"])
            self.assertEqual(self.call("POST", url, self.key, {**test, "image": "ghcr.io/other/app"}).status_code, 400)
            check.side_effect = ImageUnavailable("refused")
            self.assertEqual(self.call("POST", url, self.key, test).status_code, 502)
        self.assertEqual(self.call("DELETE", login, self.key).json(), {"warning": ""})
        self.assertEqual(self.call("GET", login, self.key).status_code, 404)
