from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("console", "0019_emailsettings"),
    ]

    operations = [
        migrations.AddField(
            model_name="deployment",
            name="health_check_url",
            field=models.URLField(blank=True, max_length=512),
        ),
    ]
