from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("console", "0015_deployment_namespace"),
    ]

    operations = [
        migrations.CreateModel(
            name="KubernetesClusterSettings",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("api_server", models.URLField(max_length=512)),
                ("encrypted_credentials", models.TextField(blank=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
