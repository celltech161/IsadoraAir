import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """Additive: one new table. No existing table, column or row is touched."""

    dependencies = [
        ("aircheck", "0006_scheduled_recording"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ManualRecordingIssueAcknowledgement",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("leg_id", models.UUIDField()),
                ("revision", models.CharField(max_length=64)),
                ("database_xid", models.BigIntegerField()),
                ("state", models.CharField(max_length=24)),
                ("library_state", models.CharField(max_length=16)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("problem", models.TextField()),
                ("acknowledged_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("acknowledged_by_name", models.CharField(max_length=150)),
                ("acknowledged_by", models.ForeignKey(
                    blank=True, db_constraint=False, null=True, on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("leg_id", "revision"),
                                                             name="aircheck_issue_ack_once")]},
        ),
    ]
