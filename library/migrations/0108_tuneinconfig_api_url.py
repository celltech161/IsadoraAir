from django.db import migrations, models

import library.services.tunein_endpoint


class Migration(migrations.Migration):
    """Additive: the TuneIn AIR endpoint becomes a column. Existing and new rows get the HTTPS default; the
    database default also covers an insert from a process still running the previous release."""

    dependencies = [("library", "0107_remove_track_file_hash")]

    operations = [
        migrations.AddField(
            model_name="tuneinconfig",
            name="api_url",
            field=models.CharField(
                db_default="https://air.radiotime.com/Playing.ashx",
                default="https://air.radiotime.com/Playing.ashx",
                help_text="TuneIn AIR submission endpoint. HTTPS only, and only on a TuneIn host this release "
                          "supports; redirects are never followed.",
                max_length=200,
                validators=[library.services.tunein_endpoint.validate],
                verbose_name="API URL",
            ),
        ),
    ]
