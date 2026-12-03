import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('aircheck', '0004_manual_aircheck_config'),
    ]

    operations = [
        migrations.AddField(
            model_name='manualaircheckconfig',
            name='max_duration_minutes',
            field=models.PositiveSmallIntegerField(default=240, help_text='Minutes. The recorder ends a recording that reaches this length, counting handles, interruptions and continuations.', validators=[django.core.validators.MinValueValidator(30), django.core.validators.MaxValueValidator(1440), django.core.validators.StepValueValidator(30)], verbose_name='maximum recording duration'),
        ),
    ]
