from django.db import migrations, models

import library.services.tunein_endpoint


class Migration(migrations.Migration):
    """Additive: the TuneIn AIR endpoint becomes a nullable column (no database default, so the updater
    classifies it as an ordinary nullable AddField). Existing rows are filled with the HTTPS default by this
    migration, new rows through the model default, and a row inserted by a process still running the previous
    release is NULL, which the application reads as the same default."""

    dependencies = [("library", "0107_remove_track_file_hash")]

    operations = [
        migrations.AddField(
            model_name="tuneinconfig",
            name="api_url",
            field=models.CharField(
                default="https://air.radiotime.com/Playing.ashx",
                null=True,
                help_text="TuneIn AIR submission endpoint. HTTPS only, and only on a TuneIn host this release "
                          "supports; redirects are never followed.",
                max_length=200,
                validators=[library.services.tunein_endpoint.validate],
                verbose_name="API URL",
            ),
        ),
    ]
