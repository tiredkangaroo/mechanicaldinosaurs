from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("console", "0014_remove_machine_cf_tunnel_ids_machine_cf_tunnels"),
    ]

    operations = [
        migrations.AddField(
            model_name="deployment",
            name="namespace",
            field=models.CharField(default="default", max_length=256),
        ),
        migrations.AddConstraint(
            model_name="deployment",
            constraint=models.UniqueConstraint(
                fields=("namespace", "name"),
                name="unique_deployment_per_namespace",
            ),
        ),
    ]
