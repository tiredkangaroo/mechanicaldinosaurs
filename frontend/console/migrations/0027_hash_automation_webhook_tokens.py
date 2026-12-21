import hashlib

from django.db import migrations


def hash_webhook_tokens(apps, schema_editor):
    """Replace each webhook trigger's plaintext token with its SHA-256 hash.

    Existing webhook URLs keep working: the console hashes the token in the URL and
    compares hashes. Restart the automation engine after migrating so it does not
    write back an old in-memory copy (it also hashes plaintext tokens when it loads).
    """
    Automation = apps.get_model("console", "Automation")
    for automation in Automation.objects.all():
        data = automation.json_data
        trigger = (data or {}).get("trigger") if isinstance(data, dict) else None
        if not isinstance(trigger, dict) or "token" not in trigger:
            continue
        trigger = dict(trigger)
        token = trigger.pop("token")
        if token and not trigger.get("token_hash"):
            trigger["token_hash"] = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        automation.json_data = {**data, "trigger": trigger}
        automation.save(update_fields=["json_data"])


class Migration(migrations.Migration):

    dependencies = [
        ('console', '0026_proxysession_claim_token'),
    ]

    operations = [
        migrations.RunPython(hash_webhook_tokens, migrations.RunPython.noop),
    ]
