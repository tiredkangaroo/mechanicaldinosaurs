"""Inviting people by email, and what an invite can't be used for."""

import re
from datetime import timedelta
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from .grants import set_user_permissions
from .models import APIKey, AuditLog, EmailSettings, UserInvite
from .permissions import user_permissions
from .testing import user_with
from .tests import APITestCase, _make_key

ACCOUNT = {"username": "newcomer", "password": "a-long-test-pass-9", "password_again": "a-long-test-pass-9"}


class InviteTests(APITestCase):
    def setUp(self):
        super().setUp()
        EmailSettings.objects.create(pk=1, email_address="console@example.net", domain="example.net", encrypted_credentials="x")
        decrypt = patch("console.email_views.decrypt_credentials", return_value={"api_key": "re_secret"})
        decrypt.start()
        self.addCleanup(decrypt.stop)
        sending = patch("console.email_views.requests.post", return_value=Mock(ok=True))
        self.post_email = sending.start()
        self.addCleanup(sending.stop)
        self.manager = User.objects.create_superuser("manager")
        self.client.force_login(self.manager)

    def invite(self, email="new@example.org", permissions=("machines:read",)):
        return self.act("invite", email=email, permissions=permissions)

    def act(self, action, **data):
        return self.client.post(reverse("admin_users"), {"action": action, **data})

    def demote(self, *permissions):
        """The inviter is no superuser anymore, and only has these."""
        self.manager.is_superuser = False
        self.manager.save()
        set_user_permissions(self.manager, permissions)

    def link(self):
        """The one in the last email."""
        message = self.post_email.call_args.kwargs["json"]
        url = re.search(r"http://testserver(/invite/\S+)", message["text"])[1]
        self.assertIn(url, message["html"])
        return url

    def test_they_choose_their_own_username_and_password(self):
        self.assertRedirects(self.invite(), reverse("admin_users"))
        self.assertEqual(self.post_email.call_args.kwargs["json"]["to"], ["new@example.org"])
        self.assertContains(self.client.get(reverse("admin_users")), "new@example.org")
        url = self.link()
        self.client.logout()
        # mail scanners open links too
        for _ in range(2):
            self.assertContains(self.client.get(url), "Create your account")
        self.assertRedirects(self.client.post(url, ACCOUNT), "/")
        user = User.objects.get(username="newcomer")
        self.assertEqual((user.email, user.is_superuser, user.is_staff), ("new@example.org", False, False))
        self.assertTrue(user.check_password(ACCOUNT["password"]))
        self.assertEqual(user_permissions(user), {"machines:read"})
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))
        # and only once
        self.assertEqual(self.client.post(url, {**ACCOUNT, "username": "again"}).status_code, 410)
        self.assertFalse(UserInvite.objects.exists())

    def test_bad_input_keeps_the_invite(self):
        self.invite()
        url = self.link()
        for change in ({"password_again": "other"}, {"password": "123", "password_again": "123"},
                       {"username": "manager"}, {"username": "no spaces"}):
            self.assertEqual(self.client.post(url, {**ACCOUNT, **change}).status_code, 400, change)
        self.assertEqual(User.objects.filter(email="new@example.org").count(), 0)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_what_the_inviter_lost_since_is_not_given(self):
        self.invite(permissions=["machines:read", "users:read"])
        self.demote("users:create", "users:read")
        self.client.post(self.link(), ACCOUNT)
        self.assertEqual(user_permissions(User.objects.get(username="newcomer")), {"users:read"})

    def test_it_stops_working_when_the_inviter_cannot_invite(self):
        self.invite()
        url = self.link()
        self.demote("machines:read")
        self.assertEqual(self.client.post(url, ACCOUNT).status_code, 410)
        self.demote("machines:read", "users:create")
        self.assertEqual(self.client.get(url).status_code, 200)
        self.manager.is_active = False
        self.manager.save()
        self.assertEqual(self.client.post(url, ACCOUNT).status_code, 410)
        self.assertFalse(User.objects.filter(username="newcomer").exists())

    def test_it_expires_and_can_be_sent_again(self):
        self.invite()
        old = self.link()
        UserInvite.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.client.get(old).status_code, 410)
        invite = UserInvite.objects.get()
        self.act("resend", invite_id=invite.pk)
        self.assertNotEqual(self.link(), old)
        self.assertEqual(self.client.get(old).status_code, 410)
        self.assertEqual(self.client.get(self.link()).status_code, 200)
        self.act("withdraw", invite_id=invite.pk)
        self.assertEqual(self.client.get(self.link()).status_code, 410)

    def test_nothing_changes_when_the_email_is_not_sent(self):
        self.post_email.return_value = Mock(ok=False, reason="Forbidden", json=lambda: {"message": "bad key"})
        response = self.invite()
        self.assertContains(response, "bad key", status_code=502)
        self.assertContains(response, 'value="new@example.org"', status_code=502)
        self.assertFalse(UserInvite.objects.exists())

    def test_an_address_is_used_once(self):
        user_with([], "worker", email="taken@example.org")
        self.assertEqual(self.invite("Taken@example.org").status_code, 409)
        self.invite()
        self.assertEqual(self.invite("NEW@example.org").status_code, 409)

    def test_invites_with_more_permissions_are_out_of_reach(self):
        invite = UserInvite.objects.create(
            email="x@example.org", permissions=["vms:read"], token_hash="h", invited_by=self.admin,
            sent_at=timezone.now(), expires_at=timezone.now() + timedelta(days=1))
        limited = _make_key(user_with(["machines:read", "users:create"], "limited"), ["machines:read", "users:create"])
        for method, name in (("POST", "api_user_invite_resend"), ("DELETE", "api_user_invite")):
            self.assertEqual(self.call(method, reverse(name, args=[invite.pk]), limited).status_code, 403)
        self.assertTrue(UserInvite.objects.exists())

    def test_tokens_stay_out_of_the_audit_log(self):
        self.invite()
        url = self.link()
        self.client.get(url)
        self.client.get(url + "/")
        self.client.post(url, ACCOUNT)
        self.client.get(url)
        log = str(list(AuditLog.objects.values()))
        self.assertNotIn(url.split("/")[2], log)
        self.assertNotIn(ACCOUNT["password"], log)
        self.assertIn("Invited new@example.org", log)
        self.assertIn("Opened an invite link that doesn't work", log)
        self.assertNotIn("for ?", log)
        entry = AuditLog.objects.get(action="invite.accepted")
        self.assertEqual((entry.actor, entry.outcome), ("newcomer", "success"))

    def test_the_api(self):
        self.client.logout()
        raw = _make_key(self.manager, ["machines:read", "users:create"], "mdk_manager")
        url = reverse("api_user_invites")
        # the key's owner could give this, but the key can't
        new = {"email": "new@example.org"}
        self.assertEqual(self.call("POST", url, raw, {**new, "permissions": ["users:read"]}).status_code, 403)
        self.assertFalse(UserInvite.objects.exists())
        self.post_email.assert_not_called()
        response = self.call("POST", url, raw, {**new, "permissions": ["machines:read"]})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertNotIn(self.link().split("/")[2], response.content.decode())
        self.assertEqual(len(self.call("GET", url, raw).json()["invites"]), 1)
        self.assertEqual(self.client.get(self.link()).status_code, 200)
        APIKey.objects.update(revoked_at=timezone.now())
        self.assertEqual(self.client.post(self.link(), ACCOUNT).status_code, 410)
        # accounts can't be made with a password anymore
        self.assertEqual(self.call("POST", reverse("api_users"), raw, ACCOUNT).status_code, 401)
