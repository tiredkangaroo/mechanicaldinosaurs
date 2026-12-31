"""People's accounts: what they may do, deactivating and deleting them. They are made with
an invite (invites.py). Used by the admin pages and the JSON API.

Nobody can use this to get more than they have:

- You can only give permissions that you hold.
- You can only change accounts that hold nothing you don't, or you could take one over by
  setting its password. Superusers take a signed-in superuser.
- Nobody changes their own permissions, or deactivates or deletes themselves. API keys can't
  change their owner at all.

Whether someone is a superuser is only changed by a signed-in superuser, in the admin pages.
"""

from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction

from . import audit
from .grants import require_grantable, requested_permissions, set_user_permissions
from .models import APIKey
from .ops import NotFound, OperationError
from .permissions import granted_permissions, ordered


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
