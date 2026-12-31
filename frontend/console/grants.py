"""Handing out permissions, and taking them back.

These rules hold everywhere, so nobody can end up with more than they were given:

- People and keys can only grant what they hold themselves.
- A key never holds more than its owner, nor than the key that created it.
- Whatever someone loses, their keys lose too, for good. Whatever a key loses, the keys
  it created lose too. Revoking a key revokes the keys it created.
- Deactivating someone deletes their keys. The audit log keeps the keys' names.

The signal receivers at the end make the ones about users hold for changes from anywhere,
such as the database pages in the admin.
"""

import hashlib
import secrets
from dataclasses import dataclass

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone

from .models import APIKey, OAuthAuthorizationCode, OAuthToken, UserAccess
from .ops import NotFound, OperationError
from .permissions import (
    KEY_PERMISSIONS,
    VALID_PERMISSIONS,
    key_permissions,
    ordered,
    request_permissions,
    user_permissions,
)


@dataclass(frozen=True)
class Actor:
    """Who is making a change: a signed-in person, or one of their API keys."""

    user: User
    permissions: frozenset
    api_key: APIKey | None = None

    @classmethod
    def of(cls, request):
        api_key = getattr(request, "api_key", None)
        user = api_key.user if api_key else request.user
        return cls(user, frozenset(request_permissions(request)), api_key)

    @property
    def is_superuser(self):
        # a superuser's key only has its own permissions
        return self.user.is_superuser and self.api_key is None


def requested_permissions(permissions):
    """Check a list of permissions from a form or the API."""
    if not isinstance(permissions, (list, tuple)):
        raise OperationError("permissions must be a list.")
    requested = {str(permission) for permission in permissions}
    unknown = requested - VALID_PERMISSIONS
    if unknown:
        raise OperationError(f"Unknown permissions: {', '.join(sorted(unknown))}.")
    return requested


def require_grantable(permissions, grantable):
    forbidden = set(permissions) - set(grantable)
    if forbidden:
        raise OperationError(f"You can't grant these permissions: {', '.join(ordered(forbidden))}.", status=403)


def _lock(user):
    """Changes to what someone and their keys may do wait for each other. In a transaction."""
    return User.objects.select_for_update().get(pk=user.pk)


# --- keys ------------------------------------------------------------------------------

def _descendants(api_key):
    """The keys that a key created, and those that they created, and so on."""
    children = {}
    for key in APIKey.objects.filter(user_id=api_key.user_id, created_by__isnull=False):
        children.setdefault(key.created_by_id, []).append(key)
    found, queue = [], [api_key.pk]
    while queue:
        created = children.pop(queue.pop(), [])
        found += created
        queue += [key.pk for key in created]
    return found


def _limit(keys, permissions):
    """Take away everything but ``permissions`` from ``keys``."""
    for key in keys:
        kept = ordered(set(key.permissions) & set(permissions))
        if kept != key.permissions:
            key.permissions = kept
            key.save(update_fields=["permissions"])


def grantable_to_key(api_key, holder_permissions):
    """What someone with ``holder_permissions`` could have an existing key hold."""
    limit = KEY_PERMISSIONS & user_permissions(api_key.user)
    if api_key.created_by_id:
        limit &= key_permissions(api_key.created_by)
    return limit & (set(holder_permissions) | set(api_key.permissions))


def _held_now(actor):
    """What the actor can do at this moment, which may be less than when the request came in."""
    held = actor.permissions & user_permissions(User.objects.get(pk=actor.user.pk))
    if actor.api_key:
        api_key = APIKey.objects.filter(pk=actor.api_key.pk, revoked_at__isnull=True).first()
        if api_key is None:
            raise OperationError("This API key was revoked.", status=403)
        held &= key_permissions(api_key)
    return held


def _name(name):
    name = str(name or "").strip()
    if not name:
        raise OperationError("Give this API key a name.")
    return name[:100]


def issue_api_key(actor, name, permissions):
    """Create a key for the actor's user; returns ``(api_key, raw_key)``.

    The raw key is never stored (only its SHA-256), so it can be shown once.
    """
    name = _name(name)
    requested = requested_permissions(permissions)
    if not requested:
        raise OperationError("Select at least one permission for this API key.")
    raw_key = f"mdk_{secrets.token_urlsafe(32)}"
    with transaction.atomic():
        user = _lock(actor.user)
        grantable = KEY_PERMISSIONS & _held_now(actor)
        require_grantable(requested, grantable)
        api_key = APIKey.objects.create(
            user=user,
            name=name,
            key_prefix=raw_key[:12],
            key_hash=hashlib.sha256(raw_key.encode("utf-8")).hexdigest(),
            permissions=ordered(requested),
            created_by=actor.api_key,
        )
    return api_key, raw_key


def find_key(user, key_id, *, app):
    """One of someone's keys or, with ``app``, one of the apps they connected."""
    api_key = APIKey.objects.filter(id=key_id, user=user, oauth_client__isnull=not app).first()
    if api_key is None:
        raise NotFound("Connected app not found." if app else "API key not found.")
    return api_key


def update_key(actor, key_id, *, app=False, name=None, permissions=None, owner=None):
    """Rename a key, or replace what it can do. ``None`` leaves either as it is.

    It is one of the actor's own, or for a signed-in superuser, of ``owner``.
    """
    if owner is not None and not actor.is_superuser:
        raise OperationError("Only a signed-in superuser can change someone else's keys.", status=403)
    owner = owner or actor.user
    with transaction.atomic():
        _lock(owner)
        api_key = find_key(owner, key_id, app=app)
        if api_key.revoked_at:
            raise OperationError("This was revoked and can't be changed.", status=409)
        if name is not None:
            api_key.name = _name(name)
        if permissions is not None:
            requested = requested_permissions(permissions)
            if not requested:
                raise OperationError("Select at least one permission.")
            require_grantable(requested, grantable_to_key(api_key, _held_now(actor)))
            api_key.permissions = ordered(requested)
        api_key.save(update_fields=["name", "permissions"])
        _limit(_descendants(api_key), api_key.permissions)
    return api_key


def revoke_key(user, key_id, *, app=False):
    """Revoke a key and the keys it created. Returns it, with their names in ``also_revoked``."""
    with transaction.atomic():
        _lock(user)
        api_key = find_key(user, key_id, app=app)
        if api_key.revoked_at:
            raise NotFound("Connected app not found." if app else "API key not found.")
        created = [key for key in _descendants(api_key) if key.revoked_at is None]
        now = timezone.now()
        APIKey.objects.filter(pk__in=[api_key.pk, *(key.pk for key in created)]).update(revoked_at=now)
        OAuthToken.objects.filter(api_key=api_key, revoked_at__isnull=True).update(revoked_at=now)
        api_key.revoked_at = now
    api_key.also_revoked = [key.name for key in created]
    return api_key


def connect_app(user, client, permissions, key_hash):
    """The person's connection to an app, with these permissions (reused if they connect again).

    Returns None if they no longer hold any of them.
    """
    with transaction.atomic():
        user = _lock(user)
        permissions = ordered(set(permissions) & KEY_PERMISSIONS & user_permissions(user))
        if not permissions:
            return None
        api_key = APIKey.objects.filter(user=user, oauth_client=client, revoked_at__isnull=True).first()
        if api_key is None:
            return APIKey.objects.create(
                user=user, name=client.name, key_prefix="oauth", key_hash=key_hash,
                permissions=permissions, oauth_client=client,
            )
        if api_key.permissions != permissions:
            api_key.permissions = permissions
            api_key.save(update_fields=["permissions"])
            _limit(_descendants(api_key), permissions)
    return api_key


# --- users -----------------------------------------------------------------------------

def set_user_permissions(user, permissions):
    with transaction.atomic():
        _lock(user)
        UserAccess.objects.update_or_create(user=user, defaults={"permissions": ordered(permissions)})


def _sync_keys(user):
    """Make someone's keys fit what they can do now."""
    if user.is_active:
        _limit(APIKey.objects.filter(user=user), user_permissions(user))
        return
    OAuthAuthorizationCode.objects.filter(user=user).delete()
    APIKey.objects.filter(user=user).delete()


@receiver(post_save, sender=User)
def _user_changed(sender, instance, created, raw=False, update_fields=None, **kwargs):
    if raw or created or (update_fields is not None and not {"is_active", "is_superuser"} & set(update_fields)):
        return
    _sync_keys(instance)


@receiver(post_save, sender=UserAccess)
@receiver(post_delete, sender=UserAccess)
def _access_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    user = User.objects.filter(pk=instance.user_id).first()  # None while they are being deleted
    if user is not None:
        _sync_keys(user)
