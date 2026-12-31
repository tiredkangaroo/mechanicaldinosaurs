"""Move API keys to the new permissions, and remove the accounts that had none of their own.

Until now everyone who could sign in could do nearly everything, and there was nothing to
convert that to, so accounts that aren't superusers are deleted, with their API keys. The
audit log keeps their entries, with the names of the user and the key.
"""

from django.db import migrations

ALL = ("create", "read", "update", "delete")
CHANGES = ("create", "update", "delete")


def _grant(sector, *actions):
    return {f"{sector}:{action}" for action in actions}


# Nothing here gives a key more than it had, except that keys which could only restart
# deployments can now also change them.
CONVERTED = {
    "machines:read": _grant("machines", "read"),
    # not machines:update, which includes the shell
    "machines:write": _grant("machines", "create", "delete") | _grant("networks", "update"),
    "shell": _grant("machines", "update"),
    "vms:read": _grant("vms", "read"),
    "vms:write": _grant("vms", *CHANGES),
    "deployments:read": _grant("deployments", "read"),
    "deployments:write": _grant("deployments", *CHANGES),
    "restart_deployment": _grant("deployments", "update"),
    "automations:read": _grant("automations", "read"),
    "automations:write": _grant("automations", *CHANGES),
    "network:read": _grant("networks", "read"),
    "network:write": _grant("networks", "create", "delete"),
    "settings:write": _grant("credentials", "write"),
    # "settings:read" has no equivalent: credentials can only be written
    "api_keys:read": _grant("api_keys", "read"),
    "api_keys:write": _grant("api_keys", "create", "delete"),
    "audit_log:read": _grant("audit_log", "read"),
}
ORDER = [
    f"{sector}:{action}"
    for sector, actions in (
        ("machines", ALL), ("vms", ALL), ("deployments", ALL), ("automations", ALL), ("networks", ALL),
        ("audit_log", ("read",)), ("credentials", ("write",)), ("api_keys", ALL),
    )
    for action in actions
]


def convert(permissions):
    granted = set().union(*(CONVERTED.get(permission, ()) for permission in permissions))
    return [permission for permission in ORDER if permission in granted]


def forwards(apps, schema_editor):
    User = apps.get_model("auth", "User")
    APIKey = apps.get_model("console", "APIKey")
    AuditLog = apps.get_model("console", "AuditLog")
    OAuthAuthorizationCode = apps.get_model("console", "OAuthAuthorizationCode")

    # first, while the users and keys are still there
    for user in User.objects.all():
        AuditLog.objects.filter(user=user, actor="").update(actor=user.username)
    for key in APIKey.objects.all():
        suffix = "app" if key.oauth_client_id else f"{key.key_prefix}…"
        AuditLog.objects.filter(api_key=key, api_key_name="").update(api_key_name=f"{key.name} ({suffix})")

    # Without a superuser nobody could sign in any more, so then leave the accounts.
    if User.objects.filter(is_superuser=True, is_active=True).exists():
        User.objects.filter(is_superuser=False).delete()

    # approved with the old permissions, and only valid for minutes
    OAuthAuthorizationCode.objects.all().delete()
    # deactivated people have no keys
    APIKey.objects.filter(user__is_active=False).delete()
    for key in APIKey.objects.all():
        key.permissions = convert(key.permissions)
        key.save(update_fields=["permissions"])


class Migration(migrations.Migration):

    dependencies = [
        ("console", "0031_permissions"),
        ("auth", "0012_alter_user_first_name_max_length"),
        # deleting a user also deletes what the Django admin logged about their changes there
        ("admin", "0003_logentry_add_action_flag_choices"),
    ]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
