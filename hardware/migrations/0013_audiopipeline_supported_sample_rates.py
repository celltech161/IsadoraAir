# r0155: station pipeline rates are 44.1 and 48 kHz. Choices and help text only;
# no SQL, and a stored retired rate is left as it is (see hardware/admin.py).
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("hardware", "0012_audiopipeline_audio_gap_diagnostics_enabled"),
    ]

    operations = [
        migrations.AlterField(
            model_name="audiopipeline",
            name="sample_rate",
            field=models.PositiveIntegerField(
                choices=[(44100, "44.1 kHz"), (48000, "48 kHz")],
                default=48000,
                help_text=(
                    "IsadoraAir supports station pipeline rates of 44.1 kHz and 48 kHz; 48 kHz is the "
                    "recommended general-purpose default. Changing the station rate requires coordinated "
                    "reconciliation of the engine, audio hardware (ALSA), streaming encoders, the Aircheck "
                    "recorder and external audio processors such as StereoTool."
                ),
            ),
        ),
    ]
