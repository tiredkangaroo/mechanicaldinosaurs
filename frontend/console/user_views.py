"""People's accounts: what they may do, deactivating and deleting them. They are made with
an invite (invites.py).

Nobody can use this to get more than they have:

- You can only give permissions that you hold.
- You can only change accounts that hold nothing you don't, or you could take one over by
  setting its password. Superusers take a signed-in superuser.
- Nobody changes their own permissions, or deactivates or deletes themselves. API keys can't
  change their owner at all.

Whether someone is a superuser is only changed by a signed-in superuser, in the admin pages.
"""

from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from . import audit
from .grants import Actor, require_grantable, requested_permissions, set_user_permissions
from .linked_api_context import linked_api_context
from .models import APIKey
from .ops import NotFound, OperationError
from .permissions import granted_permissions, ordered


# --- shared operations (used by the UI views below and the JSON API) -------

def cannot_manage(actor, user):
    """Why the actor can't change this account, or None."""
    if user.pk == actor.user.pk:
        return "An API key can't change the account it belongs to." if actor.api_key else None
    if user.is_superuser:
        return None if actor.is_superuser else "Only a signed-in superuser can change this account."
    if granted_permissions(user) - actor.permissions:
        return "You can't change this account, because it has permissions that you don't."
    return None


def find_user(user_id):
    user = User.objects.filter(pk=user_id).first()
    if user is None:
        raise NotFound("User not found.")
    return user


def _managed_user(actor, user_id, *, self_error=None):
    """The account, locked, if the actor may change it. In a transaction."""
    user = User.objects.select_for_update().filter(pk=user_id).first()
    if user is None:
        raise NotFound("User not found.")
    if user.pk == actor.user.pk and self_error:
        raise OperationError(self_error, status=403)
    reason = cannot_manage(actor, user)
    if reason:
        raise OperationError(reason, status=403)
    return user


def set_username(user, username):
    user.username = User.normalize_username(str(username or "").strip())
    try:
        user.full_clean(exclude=[field.name for field in User._meta.fields if field.name != "username"])
    except ValidationError as error:
        raise OperationError(" ".join(error.messages)) from None


def set_password(user, password):
    if not isinstance(password, str) or not password:
        raise OperationError("Enter a password.")
    try:
        validate_password(password, user)
    except ValidationError as error:
        raise OperationError(" ".join(error.messages)) from None
    user.set_password(password)


def update_user_account(actor, user_id, *, username=None, password=None, email=None, permissions=None, is_superuser=None):
    """Change what is given; ``None`` leaves it as it is."""
    from .invites import clean_email

    with transaction.atomic():
        user = _managed_user(actor, user_id)
        if username is not None:
            set_username(user, username)
        if email is not None and email != user.email:
            user.email = clean_email(email, user) if email else ""
        if password is not None:
            set_password(user, password)
        if is_superuser is not None and is_superuser != user.is_superuser:
            if not actor.is_superuser:
                raise OperationError("Only a signed-in superuser can change who is one.", status=403)
            if user.pk == actor.user.pk:  # so there is always one left
                raise OperationError("You can't change whether you are a superuser yourself.", status=403)
            user.is_superuser = is_superuser
        if permissions is not None:
            requested = requested_permissions(permissions)
            if user.is_superuser:
                raise OperationError("Superusers can do everything. Only a superuser can change that, in the admin pages.")
            if requested != granted_permissions(user):
                if user.pk == actor.user.pk:
                    raise OperationError("You can't change your own permissions.", status=403)
                require_grantable(requested, actor.permissions)
                set_user_permissions(user, requested)
        user.save(update_fields=["username", "email", "password", "is_superuser"])
    return user


def set_user_active(actor, user_id, active):
    """Deactivating signs someone out and deletes their API keys and connected apps."""
    with transaction.atomic():
        user = _managed_user(actor, user_id, self_error="You can't deactivate yourself.")
        user.deleted_keys = [] if active else [str(key) for key in APIKey.objects.filter(user=user)]
        user.is_active = active
        user.save(update_fields=["is_active"])
    return user


def delete_user_account(actor, user_id):
    with transaction.atomic():
        user = _managed_user(actor, user_id, self_error="You can't delete yourself.")
        user.deleted_keys = [str(key) for key in APIKey.objects.filter(user=user)]
        username = user.username
        user.delete()
    user.username = username
    return user


def user_summary(user):
    return {
        "id": user.pk,
        "username": user.username,
        "email": user.email,
        "is_active": user.is_active,
        "is_superuser": user.is_superuser,
        "permissions": ordered(granted_permissions(user)),
        "created_at": user.date_joined,
        "last_login": user.last_login,
    }


def annotate_user(request, user):
    keys = getattr(user, "deleted_keys", None)
    audit.annotate(
        request, context={"username": user.username}, metadata={"deleted_api_keys": keys} if keys else None,
    )


# --- UI views ---------------------------------------------------------------

def users_page(request, status=200, **extra):
    return render(request, "linked_apis.html", linked_api_context("users", request, **extra), status=status)


@login_required
@require_GET
def users(request):
    return users_page(request)


def _change(operation, notice):
    @login_required
    @require_POST
    def view(request, **kwargs):
        user_id = kwargs.get("user_id")
        target = User.objects.filter(pk=user_id).first()
        if target is not None:
            audit.annotate(request, context={"username": target.username})
        try:
            user = operation(request, Actor.of(request), **kwargs)
        except OperationError as error:
            audit.annotate(request, error=error.message)
            return users_page(
                request, status=error.status, users_error=error.message, open_user=user_id,
            )
        annotate_user(request, user)
        audit.annotate(request, context={"user_id": user_id or user.pk})
        return redirect(reverse("users") + f"?notice={notice}")
    return view


def _update(request, actor, user_id):
    user = update_user_account(
        actor, user_id,
        username=request.POST.get("username"),
        password=request.POST.get("password") or None,
        # the form has no permissions for yourself and superusers
        permissions=request.POST.getlist("permissions") if "has_permissions" in request.POST else None,
    )
    if user.pk == request.user.pk:
        update_session_auth_hash(request, user)  # stay signed in with a new password
    return user


update_user = _change(_update, "saved")
deactivate_user = _change(lambda request, actor, user_id: set_user_active(actor, user_id, False), "deactivated")
activate_user = _change(lambda request, actor, user_id: set_user_active(actor, user_id, True), "activated")
delete_user = _change(lambda request, actor, user_id: delete_user_account(actor, user_id), "deleted")
