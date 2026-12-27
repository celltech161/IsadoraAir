"""r0189 -- Media Upload History (docs/MEDIA_UPLOAD_HISTORY.md).

Additive only: two new tables and one defaulted setting. Indexes and the uniqueness rule are part of each CreateModel, so
the Update Center planner sees new tables and nothing that changes an existing one. No historical backfill.
"""
import uuid

import django.contrib.postgres.fields
import django.db.models.deletion
import django.db.models.functions.comparison
from django.conf import settings
from django.db import migrations, models

SOURCES = [("browser", "Browser upload"), ("cd_rip", "CD rip"), ("command", "Command-line import")]
RESULTS = [("pending", "Waiting for the file"), ("imported", "Imported"), ("rejected", "Rejected"), ("failed", "Failed"),
           ("not_received", "Not uploaded")]
ANALYSIS = [("pending", "Pending"), ("complete", "Complete"), ("failed", "Failed")]
CONDITIONS = [("excellent", "Excellent"), ("needs_review", "Needs Review"), ("damaged", "Damaged"), ("unknown", "Unknown"),
              ("analyzing", "Analyzing")]
HIDDEN = [("pending", "Pending"), ("none", "None found"), ("found", "Hidden track found"),
          ("disabled", "Detection switched off"), ("unavailable", "Not available"), ("failed", "Detection failed")]


def _id():
    return models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")


def _text(length, **extra):
    return models.CharField(blank=True, max_length=length, **extra)


def _codes():
    return django.contrib.postgres.fields.ArrayField(
        base_field=models.CharField(max_length=24), blank=True, default=list, size=None)


class Migration(migrations.Migration):

    dependencies = [
        ("library", "0118_recurring_deliveries"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="uploadconfig",
            name="hidden_track_detection",
            field=models.BooleanField(
                default=True, verbose_name="Detect hidden tracks in new imports",
                help_text="After a newly imported Track has been analyzed, look in its analysis for a long quiet gap "
                          "followed by more audio, and list it in Reports > Media Upload History. It is a note for the "
                          "operator only: nothing is held, rejected or changed. Applies to Tracks analyzed after saving."),
        ),
        migrations.CreateModel(
            name="UploadSession",
            fields=[
                ("id", _id()),
                ("key", models.UUIDField(default=uuid.uuid4, editable=False, unique=True,
                                         help_text="Names the session to the page that uploads into it.")),
                ("source", models.CharField(choices=SOURCES, max_length=8)),
                ("uploaded_by_name", _text(150)),
                ("created_at", models.DateTimeField()),
                ("last_activity_at", models.DateTimeField()),
                ("closed_at", models.DateTimeField(
                    blank=True, null=True, help_text="When every file was accounted for, or the upload was given up.")),
                ("note", _text(500, help_text="Why the upload stopped early.")),
                ("selected_count", models.PositiveIntegerField(default=0)),
                ("cd_rip_job_id", models.PositiveBigIntegerField(blank=True, null=True)),
                ("uploaded_by", models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+",
                    to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "verbose_name": "Media upload session",
                "indexes": [models.Index(fields=["-created_at"], name="upload_session_created"),
                            models.Index(fields=["cd_rip_job_id"], name="upload_session_cd_job")],
            },
        ),
        migrations.CreateModel(
            name="UploadItem",
            fields=[
                ("id", _id()),
                ("position", models.PositiveIntegerField()),
                ("created_at", models.DateTimeField()),
                ("original_filename", models.CharField(max_length=500)),
                ("size_bytes", models.PositiveBigIntegerField(blank=True, null=True)),
                ("sha256", _text(64)),
                ("result", models.CharField(choices=RESULTS, default="pending", max_length=12)),
                ("message", _text(500)),
                ("imported_at", models.DateTimeField(blank=True, null=True)),
                ("title", _text(255)),
                ("artist_name", _text(255)),
                ("album_title", _text(255)),
                ("genre_name", _text(255)),
                ("year", models.PositiveIntegerField(blank=True, null=True)),
                ("category_code", _text(100)),
                ("format", _text(20)),
                ("duration_seconds", models.FloatField(blank=True, null=True)),
                ("duplicate_of", models.PositiveBigIntegerField(
                    blank=True, null=True,
                    help_text="A Track that this very file content had been imported as when this file came in.")),
                ("imported_source", models.JSONField(blank=True, null=True, help_text="This file as it was imported.")),
                ("duplicate_source", models.JSONField(
                    blank=True, null=True,
                    help_text="The other Track's file, when it was confirmed to hold the same content.")),
                ("analysis", _text(8, choices=ANALYSIS)),
                ("analysis_outcome", _text(20)),
                ("condition", _text(12, choices=CONDITIONS)),
                ("codes", _codes()),
                ("summary", _text(300)),
                ("checked_at", models.DateTimeField(blank=True, null=True)),
                ("qualify_attempts", models.PositiveSmallIntegerField(
                    default=0, help_text="Failed tries at writing the result here.")),
                ("retry_at", models.DateTimeField(blank=True, null=True, help_text="When a failed try is made again.")),
                ("hidden_state", _text(12, choices=HIDDEN)),
                ("hidden", models.JSONField(blank=True, default=dict)),
                ("qualified_at", models.DateTimeField(blank=True, null=True)),
                ("original_condition", _text(12, choices=CONDITIONS)),
                ("original_codes", _codes()),
                ("original_summary", _text(300)),
                ("original_hidden_state", _text(12, choices=HIDDEN)),
                ("track", models.ForeignKey(
                    blank=True, db_constraint=False, null=True, on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="upload_items", to="library.track")),
                ("session", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="items", to="library.uploadsession")),
            ],
            options={
                "verbose_name": "Media upload file",
                "indexes": [models.Index(django.db.models.functions.comparison.Coalesce("imported_at", "created_at"),
                                         models.F("id"), name="upload_item_dated"),
                            models.Index(fields=["condition"], name="upload_item_condition"),
                            models.Index(fields=["sha256"], name="upload_item_sha256")],
                "constraints": [models.UniqueConstraint(
                    fields=("session", "position"), name="upload_item_one_per_position")],
            },
        ),
    ]
