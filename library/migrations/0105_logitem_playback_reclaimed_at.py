from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("library", "0104_program_provenance")]

    operations = [
        migrations.AddField(
            model_name="logitem",
            name="playback_reclaimed_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
    ]
