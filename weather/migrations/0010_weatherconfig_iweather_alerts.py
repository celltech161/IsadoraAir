import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    """iWeather first release: alert areas, the new-station confirmation gate, timed reminders, the critical
    override and the alert type list.  Every operation is additive; an upgraded station keeps its single alert
    county and its alerts are not gated (alert_confirmation_required defaults to off)."""

    dependencies = [
        ("weather", "0009_weatherconfig_alert_sound_trigger_events_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="weatherconfig",
            name="nws_alert_areas",
            field=models.JSONField(
                blank=True, default=None, null=True, verbose_name="NWS alert areas",
                help_text="The home county followed by up to seven more NWS county or public-zone codes, e.g. "
                          "[\"KSC143\", \"KSC169\", \"KSZ049\"]. NULL means only the home county above, exactly "
                          "as before this field existed. See alert_coverage().",
            ),
        ),
        migrations.AddField(
            model_name="weatherconfig",
            name="alert_confirmation_required",
            field=models.BooleanField(
                default=False,
                help_text="Set on a newly installed station: automatic alerts (spoken announcements, reminders, the "
                          "beep and alert text) stay off until an operator confirms the alert areas. An existing "
                          "station is upgraded with this off, so its alerts continue unchanged.",
            ),
        ),
        migrations.AddField(
            model_name="weatherconfig",
            name="alerts_confirmed_at",
            field=models.DateTimeField(
                blank=True, null=True,
                help_text="When an operator confirmed the alert areas and turned automatic alerts on.",
            ),
        ),
        migrations.AddField(
            model_name="weatherconfig",
            name="timed_reminders_enabled",
            field=models.BooleanField(
                default=False, verbose_name="Timed alert reminders",
                help_text="For a station without Weather rotation slots: re-air a short reminder of the alerts in "
                          "effect as a WxAlert insert at the interval below. Off (the default) leaves reminders to "
                          "the station's Weather segments.",
            ),
        ),
        migrations.AddField(
            model_name="weatherconfig",
            name="timed_reminder_interval_minutes",
            field=models.PositiveIntegerField(
                default=30,
                validators=[django.core.validators.MinValueValidator(10),
                            django.core.validators.MaxValueValidator(240)],
                verbose_name="Reminder interval (minutes)",
                help_text="Minimum time between the last alert that actually aired and the next timed reminder.",
            ),
        ),
        migrations.AddField(
            model_name="weatherconfig",
            name="critical_override_enabled",
            field=models.BooleanField(
                default=False, verbose_name="Critical hazards first",
                help_text="Announce alert types marked critical (for example a Tornado Warning) ahead of the home "
                          "county's other alerts, wherever in the alert areas they are. Off: the home county's "
                          "alerts always come first.",
            ),
        ),
        migrations.AddField(
            model_name="weatherconfig",
            name="alert_types_seeded",
            field=models.BooleanField(
                default=False,
                help_text="Set once the alert type list has been filled in from this station's earlier settings.",
            ),
        ),
        migrations.AlterField(
            model_name="weatherconfig",
            name="nws_alert_zone",
            field=models.CharField(
                default="KSC143", max_length=16,
                help_text="The station's home county as an NWS county code (UGC), e.g. KSC143 -- a COUNTY "
                          "code (the 'C' in KSC143), not a public forecast-zone code ('Z'): NWS alert lookup "
                          "by county returns both county-based alerts and zone-based alerts mapped to that "
                          "county. Alerts for the home county are announced first. The NWS Setup discovery "
                          "action above always discovers and offers this county code.",
            ),
        ),
        migrations.CreateModel(
            name="WeatherAlertType",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(help_text="The NWS event name, e.g. Tornado Warning.", max_length=80,
                                          unique=True)),
                ("position", models.PositiveIntegerField(db_index=True, default=0)),
                ("announce", models.BooleanField(
                    default=False,
                    help_text="Speak the full alert as a WxAlert insert when it is issued or materially changes.")),
                ("reminder", models.BooleanField(
                    default=False,
                    help_text="Mention the alert in short reminders (Weather segments, timed reminders) while it "
                              "is in effect.")),
                ("beep", models.BooleanField(
                    default=False, help_text="Fire the Alert FX Cart repeatedly while the alert is in effect.")),
                ("critical", models.BooleanField(
                    default=False,
                    help_text="With Critical hazards first on, announced ahead of the home county's other alerts.")),
            ],
            options={
                "verbose_name": "Weather Alert Type",
                "verbose_name_plural": "Weather Alert Types",
                "ordering": ["position", "name"],
            },
        ),
    ]
