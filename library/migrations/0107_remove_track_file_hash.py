from django.db import migrations


class Migration(migrations.Migration):
    """Roadmap 3.11: drop the obsolete persistent whole-file Track hash and its indexes.

    Destructive: the stored values are not recoverable by reversing this migration, which
    only recreates an empty column. Code that still declares the field cannot read Tracks
    once the column is gone, so every IsadoraAir process must be restarted around it.
    """

    dependencies = [
        ("library", "0106_playouttransportconfig_fade_stop_recovery"),
    ]

    operations = [
        migrations.RemoveField(model_name="track", name="file_hash"),
    ]
