from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("weather", "0011_iweather_observations_identity"),
    ]

    operations = [
        migrations.AddField(
            model_name="weatherconfig",
            name="nws_alerts_enabled",
            field=models.BooleanField(default=True, help_text="Off: NWS alerts are still polled and shown in Weather Setup Status, but nothing is announced, reminded, beeped or sent as alert text. AMBER alerts have their own switch.", verbose_name="NWS alerts"),
        ),
    ]
