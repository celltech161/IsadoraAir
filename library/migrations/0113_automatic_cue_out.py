import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('library', '0112_trackintegritycheck'),
    ]

    operations = [
        migrations.AddField(
            model_name='analysisconfig',
            name='cue_out_mode',
            field=models.CharField(choices=[('off', 'Off'), ('digital', 'Digital silence only'), ('threshold', 'Below threshold')], default='off', help_text='Whether D4-P analysis sets Cue Out where the final silence of a track begins. Digital silence only: the tail holds no sound at all. Below threshold: every sample of the tail is at or below the Cue Out threshold.', max_length=10, verbose_name='Automatic Cue Out'),
        ),
        migrations.AddField(
            model_name='analysisconfig',
            name='cue_out_threshold_db',
            field=models.FloatField(default=-90.0, help_text='-110 to -60. Used only with Below threshold. Measured on sample peaks in either channel, not on the RMS level the other two thresholds use.', validators=[django.core.validators.MinValueValidator(-110), django.core.validators.MaxValueValidator(-60)], verbose_name='Cue Out threshold (dBFS)'),
        ),
        migrations.AddField(
            model_name='category',
            name='cue_out_mode_override',
            field=models.CharField(blank=True, choices=[('off', 'Off'), ('digital', 'Digital silence only'), ('threshold', 'Below threshold')], default=None, help_text='Override: whether analysis sets Cue Out where the final silence of a track in this category begins. Blank = use the global Analysis Configuration. Changing it moves no cue point by itself: use Update Cue Points or Reanalyze.', max_length=10, null=True, verbose_name='Automatic Cue Out'),
        ),
        migrations.AddField(
            model_name='category',
            name='cue_out_threshold_db_override',
            field=models.FloatField(blank=True, help_text='Override: audio that stays at or below this level to the end of the file counts as silence, -110 to -60. Used only when the automatic Cue Out in effect is Below threshold. Blank = use the global threshold.', null=True, validators=[django.core.validators.MinValueValidator(-110), django.core.validators.MaxValueValidator(-60)], verbose_name='Cue Out Threshold (dBFS)'),
        ),
    ]
