from django.db import migrations, models


class Migration(migrations.Migration):
    """Media Upload History: files registered from Library Reconciliation. Only the choices change, not the database."""

    dependencies = [("library", "0122_waveform_refresh")]

    operations = [
        migrations.AlterField(
            model_name="uploadsession",
            name="source",
            field=models.CharField(choices=[
                ("browser", "Browser upload"), ("cd_rip", "CD rip"), ("command", "Command-line import"), ("split", "Track split"),
                ("register", "Library Reconciliation")], max_length=8),
        ),
    ]
