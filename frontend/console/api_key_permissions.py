"""Permissions an API key can be granted.

A key can only do what its owner could do in the web console *and* what its
permissions allow. ``audit_log:read`` additionally requires the key's owner to
be a superuser.
"""

RESTART_DEPLOYMENT_PERMISSION = "restart_deployment"
AUDIT_LOG_READ_PERMISSION = "audit_log:read"

API_KEY_PERMISSIONS = (
    ("machines:read", "Read machines"),
    ("machines:write", "Add, delete and link tunnels to machines"),
    ("vms:read", "Read virtual machines and their shared files"),
    ("vms:write", "Create, power, delete and connect to virtual machines; change their shared files; download ISOs"),
    ("shell", "Open and close machine shell sessions"),
    ("deployments:read", "Read deployments, metrics and pod logs"),
    ("deployments:write", "Create, update, start, stop, restart and delete deployments"),
    (RESTART_DEPLOYMENT_PERMISSION, "Restart a deployment (only)"),
    ("automations:read", "Read automations"),
    ("automations:write", "Create, enable, disable and delete automations (deployment and VM actions also need deployments:write or vms:write)"),
    ("network:read", "Read network routes and tunnels"),
    ("network:write", "Create and remove public routes"),
    ("settings:read", "Read linked API settings (never secrets)"),
    ("settings:write", "Change and test linked API settings"),
    ("api_keys:read", "List your API keys"),
    ("api_keys:write", "Create and revoke your API keys"),
    (AUDIT_LOG_READ_PERMISSION, "Read the audit log (superusers only)"),
)
VALID_PERMISSIONS = frozenset(permission for permission, _ in API_KEY_PERMISSIONS)
PERMISSION_LABELS = dict(API_KEY_PERMISSIONS)
SUPERUSER_ONLY_PERMISSIONS = frozenset({AUDIT_LOG_READ_PERMISSION})


def permissions_for_user(user):
    """(value, label) pairs the user may grant to one of their keys."""
    return tuple(
        (value, label) for value, label in API_KEY_PERMISSIONS
        if value not in SUPERUSER_ONLY_PERMISSIONS or getattr(user, "is_superuser", False)
    )
