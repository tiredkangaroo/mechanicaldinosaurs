from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("console", "0016_kubernetesclustersettings"),
    ]

    operations = [
        migrations.CreateModel(
            name="CloudflareAccountSettings",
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
                ("account_id", models.CharField(max_length=128)),
                ("encrypted_credentials", models.TextField(blank=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
