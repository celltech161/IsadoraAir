import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("library", "0105_logitem_playback_reclaimed_at")]

    operations = [
        migrations.AlterField(
            model_name="playouttransportconfig",
            name="start_next_fade_ms",
            field=models.PositiveIntegerField(
                default=2000,
                help_text="Fade duration for Start Next and Fade to Stop (250-10000 ms). The next item is started so its cue-in lands at the end of the fade.",
                validators=[django.core.validators.MinValueValidator(250), django.core.validators.MaxValueValidator(10000)],
                verbose_name="Start Next / Fade to Stop duration (ms)",
            ),
        ),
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
