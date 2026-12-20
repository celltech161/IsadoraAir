from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("weather", "0012_weatherconfig_nws_alerts_enabled"),
    ]

    operations = [
        migrations.AddField(
            model_name="weatherconfig",
            name="forecast_music_bed_enabled",
            field=models.BooleanField(default=False, help_text="Play music under the current conditions and one-day forecast (WxObs) and the three-day forecast (WxForecast). Nothing else gets a bed.", verbose_name="Forecast music bed"),
        ),
        migrations.AddField(
            model_name="weatherconfig",
            name="forecast_music_bed_path",
            field=models.CharField(blank=True, default="", help_text="One audio file of at least 10 seconds, shared by both forecasts. A shorter file than the forecast is repeated with a crossfade.", max_length=500, verbose_name="Music bed file"),
        ),
        migrations.AddField(
            model_name="weatherconfig",
            name="forecast_music_bed_gain_db",
            field=models.FloatField(default=-13.0, help_text="0 is the file's own level; negative is quieter. -40 to 6.", validators=[MinValueValidator(-40.0), MaxValueValidator(6.0)], verbose_name="Music bed gain (dB)"),
        ),
    ]
