"""What people and API keys can be allowed to do: a few actions for each sector.

A permission is written ``sector:action``, such as ``machines:read``. Superusers hold
all of them; everyone else holds what was granted to them (:class:`UserAccess`). An API
key, or an app someone connected, holds a part of what its owner holds.
"""

import hashlib

READ = "read"
CRUD = ("create", READ, "update", "delete")

# (name, label, actions)
SECTORS = (
    ("machines", "Machines", CRUD),
    ("vms", "Virtual machines", CRUD),
    ("deployments", "Deployments", CRUD),
    ("automations", "Automations", CRUD),
    ("networks", "Networks", CRUD),
    ("network_logs", "Network logs", (READ,)),
    ("audit_log", "Audit log", (READ,)),
    ("credentials", "Credentials", ("write",)),
    ("api_keys", "API keys", CRUD),
    ("apps", "Apps", CRUD),
    ("users", "Users", (*CRUD, "deactivate")),
)
# what isn't obvious from an action's name
HINTS = {"machines": "Update includes the shell, services and processes"}
# in the order they are shown
PERMISSIONS = tuple(f"{sector}:{action}" for sector, _, actions in SECTORS for action in actions)
VALID_PERMISSIONS = frozenset(PERMISSIONS)
# Connecting an app takes a person who signs in and approves it, so a key can't.
KEY_PERMISSIONS = VALID_PERMISSIONS - {"apps:create"}


def ordered(permissions):
    held = set(permissions)
    return [permission for permission in PERMISSIONS if permission in held]


def granted_permissions(user):
    """What a user has been granted, also while they are deactivated."""
    from .models import UserAccess

    if user.is_superuser:
        return VALID_PERMISSIONS
    access = UserAccess.objects.filter(user_id=user.pk).first()
    return VALID_PERMISSIONS & set(access.permissions) if access else frozenset()


def user_permissions(user):
    """What a user can do now."""
    if user is None or not user.is_authenticated or not user.is_active:
        return frozenset()
    return granted_permissions(user)


def key_permissions(api_key):
    """What a key can do now: never more than its owner."""
    return KEY_PERMISSIONS & set(api_key.permissions) & user_permissions(api_key.user)


def request_permissions(request):
    """What the caller can do: the API key if there is one, else the signed-in user."""
    if not hasattr(request, "permissions"):
        request.permissions = user_permissions(getattr(request, "user", None))
    return request.permissions


def permissions_tag(request):
    """Changes with what the caller can do. Pages keep their last content in the browser under it."""
    held = " ".join(ordered(request_permissions(request)))
    return hashlib.sha256(held.encode()).hexdigest()[:8]


def permission_map(permissions):
    """``{sector: {action: bool, "any": bool}}``, for templates: ``can.vms.update``."""
    return {
        sector: {
            **{action: f"{sector}:{action}" in permissions for action in actions},
            "any": any(f"{sector}:{action}" in permissions for action in actions),
        }
        for sector, _, actions in SECTORS
    }


def permission_grid(offered, checked=()):
    """The permission picker: a row for each sector and a column for each action, with only
    what can be granted. Actions of just one sector say what they are in their cell."""
    offered, checked = set(offered), set(checked)
    extra = "users:deactivate" in offered
    rows = []
    for sector, label, actions in SECTORS:
        if not any(f"{sector}:{action}" in offered for action in actions):
            continue
        by_column = dict.fromkeys((*CRUD, "extra") if extra else CRUD)
        for action in actions:
            permission = f"{sector}:{action}"
            if permission in offered:
                column = {"write": "update", "deactivate": "extra"}.get(action, action)
                by_column[column] = {
                    "value": permission, "action": action, "named": action not in CRUD,
                    "checked": permission in checked,
                }
        rows.append({"label": label, "hint": HINTS.get(sector, ""), "cells": list(by_column.values())})
    return {"columns": [*CRUD, *([""] if extra else [])], "rows": rows}


def permission_summary(permissions):
    """What is held in each sector, in a few words: ``[("Machines", "read, update"), …]``."""
    summary = []
    for sector, label, actions in SECTORS:
        held = [action for action in actions if f"{sector}:{action}" in permissions]
        if held:
            summary.append((label, "full access" if held == list(actions) and len(actions) > 1 else ", ".join(held)))
    return summary
