from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("weather", "0013_weatherconfig_forecast_music_bed"),
    ]

    operations = [
        migrations.AddField(
            model_name="weatherconfig",
            name="rbds_weather_mode",
            field=models.CharField(choices=[("off", "Off: no combined weather RadioText"), ("split", "Existing separate temperature and wind messages"), ("combined", "Combined: conditions, replaced by eligible alerts")], default="off", help_text="Off and Existing separate messages send nothing from here. Combined sends current conditions, and eligible alerts in their place while there are any, through an RBDS RT Rotation Message whose Source Type is iWeather. Nothing in RBDS changes until you add that message.", max_length=8, verbose_name="Weather RadioText"),
        ),
        migrations.AddField(
            model_name="weatherconfig",
            name="rbds_amber_enabled",
            field=models.BooleanField(default=False, help_text="Also send AMBER, Blue and Missing Person alerts in the combined RadioText. Needs the AMBER master switch on; spoken AMBER announcements do not depend on this.", verbose_name="AMBER-family alerts on RadioText"),
        ),
        migrations.AddField(
            model_name="weatheralerttype",
            name="radiotext",
            field=models.BooleanField(blank=True, default=None, help_text="Show this alert in the combined RBDS RadioText. Default: Warnings that are announced or reminded; yes or no overrides that for this type.", null=True, verbose_name="RadioText"),
        ),
    ]
