import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("library", "0105_logitem_playback_reclaimed_at")]

    operations = [
        migrations.AddField(
            model_name="playouttransportconfig",
            name="fade_stop_silence_enabled",
            field=models.BooleanField(default=True, verbose_name="Enable Fade to Stop silence recovery"),
        ),
        migrations.AddField(
            model_name="playouttransportconfig",
            name="fade_stop_silence_timeout_s",
            field=models.PositiveSmallIntegerField(
                default=30,
                validators=[django.core.validators.MinValueValidator(5), django.core.validators.MaxValueValidator(120),
                            django.core.validators.StepValueValidator(5)],
                verbose_name="Continuous silence timeout",
            ),
        ),
        migrations.AddField(
            model_name="playouttransportconfig",
            name="fade_stop_silence_threshold_dbfs",
            field=models.SmallIntegerField(
                default=-55,
                validators=[django.core.validators.MinValueValidator(-70), django.core.validators.MaxValueValidator(-35)],
                verbose_name="Silence threshold",
            ),
        ),
    ]
