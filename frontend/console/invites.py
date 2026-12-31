"""Inviting people by email. They choose their own username and password.

The link in the email works once, for a week. Only a hash of its token is stored, so the
link can't be shown or sent again: sending an invite again makes a new one.

An invite never gives more than the one who sent it holds when it is accepted. If they can't
invite people anymore by then, or were deactivated, it no longer works. The same goes for
the API key that sent it.
"""

import hashlib
import secrets
from datetime import timedelta

from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from . import audit
from .email_views import send_email
from .grants import Actor, require_grantable, requested_permissions, set_user_permissions
from .models import APIKey, UserInvite
from .ops import NotFound, OperationError
from .permissions import key_permissions, ordered, permission_summary, user_permissions
from .user_views import set_password, set_username, users_page

LASTS = timedelta(days=7)


# --- shared operations (used by the UI views below, the admin pages and the JSON API) -------

def clean_email(value, user=None):
    """An email address that no other account has."""
    email = User.objects.normalize_email(str(value or "").strip())
    try:
        validate_email(email)
    except ValidationError:
        raise OperationError("Enter a valid email address.") from None
    if User.objects.filter(email__iexact=email).exclude(pk=user.pk if user else None).exists():
        raise OperationError(f"There is already a user with the email address {email}.", status=409)
    return email


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _send(request, invite):
    """Save the invite with a new link, and email it. In a transaction, so that nothing
    changes if it can't be sent."""
    token = secrets.token_urlsafe(32)
    invite.token_hash = _hash(token)
    invite.sent_at = timezone.now()
    invite.expires_at = invite.sent_at + LASTS
    invite.save()
    url = request.build_absolute_uri(reverse("accept_invite", args=[token]))
    inviter = invite.invited_by.get_username()
    text = (
        f"{inviter} invited you to Mechanical Dinosaurs. Choose your username and password here:\n\n{url}\n\n"
        f"The link works once, for {LASTS.days} days. If you didn't expect this, you can ignore it."
    )
    html = format_html(
        '<div style="font-family:sans-serif;font-size:15px;line-height:1.5;color:#18181b">'
        "<p><strong>{}</strong> invited you to Mechanical Dinosaurs. Choose your username and password to get started.</p>"
        '<p><a href="{}" style="display:inline-block;padding:10px 18px;border-radius:6px;background:#18181b;color:#fff;'
        'text-decoration:none">Accept the invite</a></p>'
        '<p style="color:#666;font-size:13px">The link works once, for {} days. If you didn\'t expect this, '
        "you can ignore it.</p></div>",
        inviter, url, LASTS.days,
    )
    send_email(invite.email, "You're invited to Mechanical Dinosaurs", text, html, what="invite")


def invite_user(request, actor, email, permissions):
    requested = requested_permissions(permissions)
    require_grantable(requested, actor.permissions)
    email = clean_email(email)
    if UserInvite.objects.filter(email__iexact=email).exists():
        raise OperationError(f"{email} was already invited. Send that invite again, or withdraw it first.", status=409)
    invite = UserInvite(
        email=email, permissions=ordered(requested), invited_by=actor.user, api_key=actor.api_key,
    )
    with transaction.atomic():
        _send(request, invite)
    return invite


def _managed_invite(actor, invite_id):
    invite = UserInvite.objects.select_for_update().filter(pk=invite_id).first()
    if invite is None:
        raise NotFound("Invite not found.")
    if set(invite.permissions) - actor.permissions:
        raise OperationError("You can't change this invite, because it has permissions that you don't.", status=403)
    return invite


def resend_invite(request, actor, invite_id):
    """Send it again, now from the actor. The earlier link stops working."""
    with transaction.atomic():
        invite = _managed_invite(actor, invite_id)
        invite.invited_by, invite.api_key = actor.user, actor.api_key
        _send(request, invite)
    return invite


def withdraw_invite(request, actor, invite_id):
    with transaction.atomic():
        invite = _managed_invite(actor, invite_id)
        invite.delete()
    invite.pk = invite_id
    return invite


def _inviter_permissions(invite):
    """What the sender can do now; nothing if they can't invite people anymore."""
    held = user_permissions(User.objects.get(pk=invite.invited_by_id))
    if invite.api_key_id:
        api_key = APIKey.objects.get(pk=invite.api_key_id)
        held = held & key_permissions(api_key) if api_key.revoked_at is None else frozenset()
    return held if "users:create" in held else frozenset()


def find_invite(token):
    """The invite of a link that still works, or None."""
    invite = UserInvite.objects.filter(token_hash=_hash(token), expires_at__gt=timezone.now()).first()
    return invite if invite and _inviter_permissions(invite) else None


def accept(token, username, password):
    """Make the account that the invite is for."""
    with transaction.atomic():
        # one at a time, so that a link can't make two accounts
        UserInvite.objects.select_for_update().filter(token_hash=_hash(token)).first()
        invite = find_invite(token)
        if invite is None:
            raise NotFound("This invite no longer works.")
        user = User(email=clean_email(invite.email))
        set_username(user, username)
        set_password(user, password)
        user.save()
        set_user_permissions(user, set(invite.permissions) & _inviter_permissions(invite))
        invite.delete()
    return user


def pending_invites(actor):
    invites = list(UserInvite.objects.select_related("invited_by"))
    now = timezone.now()
    for invite in invites:
        invite.expired = invite.expires_at <= now
        invite.summary = permission_summary(invite.permissions)
        invite.locked = bool(set(invite.permissions) - actor.permissions)
    return invites


def invite_summary(invite):
    return {
        "id": invite.pk,
        "email": invite.email,
        "permissions": invite.permissions,
        "invited_by": invite.invited_by.get_username(),
        "sent_at": invite.sent_at,
        "expires_at": invite.expires_at,
    }


def annotate_invite(request, invite):
    audit.annotate(request, context={"invite_id": invite.pk, "email": invite.email})


# --- UI views ---------------------------------------------------------------

def _change(operation, notice):
    @login_required
    @require_POST
    def view(request, **kwargs):
        try:
            invite = operation(request, Actor.of(request), **kwargs)
        except OperationError as error:
            audit.annotate(request, error=error.message)
            return users_page(
                request, status=error.status, users_error=error.message,
                new_email=request.POST.get("email", ""), new_user_permissions=request.POST.getlist("permissions"),
            )
        annotate_invite(request, invite)
        return redirect(reverse("users") + f"?notice={notice}")
    return view


invite_user_view = _change(
    lambda request, actor: invite_user(request, actor, request.POST.get("email"), request.POST.getlist("permissions")),
    "invited",
)
resend_invite_view = _change(resend_invite, "invited")
withdraw_invite_view = _change(withdraw_invite, "withdrawn")


@never_cache
@sensitive_post_parameters("password", "password_again")
@require_http_methods(["GET", "HEAD", "POST"])
def accept_invite(request, token):
    """Where the link in the email goes. Opening it doesn't use it up, as mail scanners do that."""
    invite = find_invite(token)
    if invite is None:
        audit.annotate(
            request, description="Opened an invite link that doesn't work", error="The invite was used or withdrawn, or has expired.")
        return render(request, "accept_invite.html", status=410)
    annotate_invite(request, invite)
    username, error = "", ""
    if request.method == "POST":
        username = request.POST.get("username", "")
        try:
            if request.POST.get("password") != request.POST.get("password_again"):
                raise OperationError("The passwords aren't the same.")
            user = accept(token, username, request.POST.get("password"))
        except OperationError as problem:
            error = problem.message
            audit.annotate(request, error=error)
        else:
            login(request, user)
            audit.annotate(request, actor=user, context={"username": user.get_username()})
            return redirect("index")
    return render(
        request, "accept_invite.html", {"invite": invite, "username": username, "error": error},
        status=400 if error else 200,
    )
