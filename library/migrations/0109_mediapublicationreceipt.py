from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("library", "0108_tuneinconfig_api_url")]

    operations = [
        migrations.CreateModel(
            name="MediaPublicationReceipt",
            fields=[
                ("path_key", models.CharField(max_length=32, primary_key=True, serialize=False)),
                ("token", models.CharField(max_length=32)),
                ("track_id", models.PositiveBigIntegerField()),
                ("timing", models.JSONField()),
            ],
        ),
    ]
