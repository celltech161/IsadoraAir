"""2.1-B Release B: program provenance for scheduled recording.

Additive and nullable, with no data migration: existing logs and items keep
NULL, which scheduled recording reads as "provenance unavailable" rather than
reconstructing it from the (since possibly edited) schedule. Code from before
this migration keeps working because it never writes these columns.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("library", "0103_remotedjconfig_auto_reconnect_enabled"),
    ]

    operations = [
        migrations.AddField(
            model_name="playlistlog",
            name="segment_plan",
            field=models.JSONField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="logitem",
            name="segment_minute",
            field=models.PositiveSmallIntegerField(blank=True, editable=False, null=True),
        ),
    ]
