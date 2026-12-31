from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('library', '0121_integrity_census'),
    ]

    operations = [
        migrations.AddField(
            model_name='integritycensus',
            name='kind',
            field=models.CharField(choices=[('check', 'Integrity census'), ('refresh', 'Waveform refresh')], db_default='check', default='check', max_length=8),
        ),
        migrations.AddField(
            model_name='trackanalysisjob',
            name='refresh_only',
            field=models.BooleanField(db_default=False, default=False, help_text='Refresh Waveform: no cue point is calculated.'),
        ),
        migrations.AddField(
            model_name='trackanalysisjob',
            name='outstanding',
            field=models.JSONField(blank=True, null=True),
        ),
    ]
