import json

import django.db.models.deletion
from django.db import migrations, models


def convert_request_rows(apps, schema_editor):
    """Old rows were "<METHOD> <route>" request records. Keep them, labelled."""
    AuditLog = apps.get_model("console", "AuditLog")
    for entry in AuditLog.objects.all().iterator():
        try:
            metadata = json.loads(entry.detail or "{}")
        except ValueError:
            metadata = {"detail": entry.detail}
        if not isinstance(metadata, dict):
            metadata = {"detail": metadata}
        entry.metadata = metadata
        entry.description = f"Legacy request record: {entry.action}"[:512]
        entry.action = "legacy.request"
        entry.actor = entry.user.username if entry.user_id else ""
        entry.save(update_fields=["metadata", "description", "action", "actor"])


class Migration(migrations.Migration):

    dependencies = [
        ("console", "0020_deployment_health_check_url"),
    ]

    operations = [
        migrations.AddField(
            model_name="auditlog",
            name="actor",
            field=models.CharField(blank=True, max_length=150),
        ),
        migrations.AddField(
            model_name="auditlog",
            name="api_key",
            field=models.ForeignKey(
                blank=True, null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="audit_events", to="console.apikey",
            ),
        ),
        migrations.AddField(
            model_name="auditlog",
            name="source",
            field=models.CharField(
                choices=[("ui", "Web console"), ("api", "API")],
                default="ui", max_length=8,
            ),
        ),
        migrations.AddField(
            model_name="auditlog",
            name="description",
            field=models.CharField(default="", max_length=512),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="auditlog",
            name="target_type",
            field=models.CharField(blank=True, db_index=True, max_length=32),
        ),
        migrations.AddField(
            model_name="auditlog",
            name="target_id",
            field=models.CharField(blank=True, max_length=512),
        ),
        migrations.AddField(
            model_name="auditlog",
            name="outcome",
            field=models.CharField(
                choices=[("success", "Succeeded"), ("failure", "Failed"), ("denied", "Denied")],
                default="success", max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="auditlog",
            name="status_code",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="auditlog",
            name="metadata",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="auditlog",
            name="user_agent",
            field=models.CharField(blank=True, max_length=512),
        ),
        migrations.RunPython(convert_request_rows, migrations.RunPython.noop),
        migrations.RemoveField(model_name="auditlog", name="detail"),
        migrations.AlterField(
            model_name="auditlog",
            name="action",
            field=models.CharField(db_index=True, max_length=64),
        ),
        migrations.AlterField(
            model_name="auditlog",
            name="timestamp",
            field=models.DateTimeField(auto_now_add=True, db_index=True),
        ),
        migrations.AlterField(
            model_name="auditlog",
            name="user",
            field=models.ForeignKey(
                blank=True, null=True,
                on_delete=django.db.models.deletion.PROTECT, to="auth.user",
            ),
        ),
        migrations.AlterModelOptions(
            name="auditlog",
            options={"ordering": ["-timestamp", "-id"]},
        ),
    ]
