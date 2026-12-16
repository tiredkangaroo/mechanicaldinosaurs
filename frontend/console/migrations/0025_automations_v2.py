from django.db import migrations, models


def upgrade_automations(apps, schema_editor):
    """Convert version 1 automations (one trigger, condition and action) to version 2.

    Restart the automation engine after migrating: it skips automations in a format
    it does not know.
    """
    from console.automation_schema import is_v1, upgrade_v1

    Automation = apps.get_model("console", "Automation")
    for automation in Automation.objects.all():
        if is_v1(automation.json_data):
            data = dict(automation.json_data)
            data.setdefault("id", automation.automation_id)
            automation.json_data = upgrade_v1(data)
            automation.save(update_fields=["json_data"])


class Migration(migrations.Migration):

    dependencies = [
        ('console', '0024_oauth_connection_admin'),
    ]

    operations = [
        migrations.AlterField(
            model_name='auditlog',
            name='source',
            field=models.CharField(choices=[('ui', 'Web console'), ('api', 'API'), ('mcp', 'MCP server'), ('auto', 'Automation')], default='ui', max_length=8),
        ),
        migrations.RunPython(upgrade_automations, migrations.RunPython.noop),
    ]
