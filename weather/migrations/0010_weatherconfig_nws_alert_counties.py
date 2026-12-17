from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("weather", "0009_weatherconfig_alert_sound_trigger_events_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="weatherconfig",
            name="nws_alert_counties",
            field=models.JSONField(
                blank=True, default=None, null=True, verbose_name="NWS alert counties",
                help_text='List of NWS county codes monitored for alerts, e.g. ["MOC021", "KSC043"]. '
                          "NULL means the single nws_alert_zone above, exactly as before this field "
                          "existed. See alert_coverage().",
            ),
        ),
    ]
