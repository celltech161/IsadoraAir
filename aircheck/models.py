from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, StepValueValidator
from django.db import models
from django.utils import timezone

from aircheck.manual.config import (DEFAULT_MAX_DURATION_MINUTES, MAX_DURATION_STEP_MINUTES,
                                    MAX_MAX_DURATION_MINUTES, MIN_MAX_DURATION_MINUTES)


FORMAT_CHOICES = [
    ("he_aac", "HE-AAC (fdkaac)"),
    ("mp3", "MP3 (libmp3lame)"),
    ("flac", "FLAC (lossless)"),
    ("wav", "WAV (uncompressed PCM)"),
]

class AircheckConfig(models.Model):
    """RETIRED (2.1-A) -- historical record only.

    The Liquidsoap-hosted Legacy Aircheck recorder that this singleton
    configured no longer exists: nothing reads it, renders from it or
    records with it.  The table and its row are kept, read-only, as
    provenance of how Legacy Aircheck was configured; the independent
    recorder is configured by ManualAircheckConfig.  Its field
    definitions are deliberately unchanged (and its help text left as
    historically written) so retirement needs no migration."""

    audio_format = models.CharField(
        max_length=16, choices=FORMAT_CHOICES, default="he_aac",
        help_text="ffmpeg encoder. HE-AAC (fdkaac) is the small, "
                   "compliance-archive default (~30 MB/hr at 64k). MP3 "
                   "320 is the high-quality option (~140 MB/hr) for "
                   "airchecks you might want to review or reuse. "
                   "FLAC/WAV for lossless (~1.4 GB/hr for WAV).",
    )
    bitrate = models.CharField(
        max_length=8, default="64k", blank=True,
        help_text="ffmpeg -b:a value (e.g. '64k', '128k', '320k'). "
                   "Ignored for FLAC/WAV. Blank falls back to the "
                   "format's default (64k for HE-AAC, 320k for MP3).",
    )
    # Legacy column: kept for database and migration compatibility, but not
    # editable in Admin and not read by the recorder. Aircheck always records
    # the default encoder group's shared source
    # (encoders.services.encoder_manager.DEFAULT_INPUT_DEVICE).
    source_device = models.CharField(
        max_length=64, default="airtap",
        help_text="ALSA device the ffmpeg -i argument reads from. "
                   "Default 'airtap' = dsnoop alias defined in "
                   "/etc/asound.conf that locks to the post-StereoTool "
                   "loopback (hw:Loopback_1,1,0) and lets encoders + "
                   "aircheck share one capture stream. Change to "
                   "plughw:3,1 only for diagnostics -- a bare hw open "
                   "collides with encoders and lands on a silent "
                   "unpaired subdevice.",
    )
    output_directory = models.CharField(
        max_length=255, default="/srv/isadoraair/aircheck",
        help_text="Directory where aircheck files land. Created on "
                   "first record if it doesn't exist. Should live on "
                   "a partition with plenty of headroom -- a full "
                   "day of 320 mp3 is ~3.4 GB.",
    )
    filename_template = models.CharField(
        max_length=100, default="aircheck-%Y%m%d-%H%M%S",
        help_text="Python strftime template (extension is added "
                   "automatically per audio_format). Default "
                   "'aircheck-%%Y%%m%%d-%%H%%M%%S' -> "
                   "'aircheck-20261225-143012.mp3'. Sorts "
                   "lexically = chronologically.",
    )

    class Meta:
        verbose_name = "Aircheck Configuration"
        verbose_name_plural = "Aircheck Configuration"

    def __str__(self):
        return "Aircheck Configuration"


class AircheckSession(models.Model):
    """RETIRED (2.1-A) -- historical record only.

    One row per Legacy Aircheck record-start -> record-stop cycle.  No
    code writes it any more; existing rows are kept read-only as
    provenance for the legacy recordings (and their Library tracks) and
    the Session 37 incident.  Field definitions are unchanged so
    retirement needs no migration."""
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    filename = models.CharField(max_length=512)  # absolute path
    audio_format = models.CharField(max_length=16, choices=FORMAT_CHOICES)
    bitrate = models.CharField(max_length=8, blank=True)
    source_device = models.CharField(max_length=64)
    ffmpeg_pid = models.PositiveIntegerField(null=True, blank=True)
    still_running = models.BooleanField(default=True)
    size_bytes = models.BigIntegerField(null=True, blank=True)
    exit_note = models.CharField(
        max_length=200, blank=True,
        help_text="Populated on stop with a short note if ffmpeg "
                   "exited non-zero, was killed abnormally, or hit "
                   "an edge case. Blank on a clean session.",
    )

    class Meta:
        ordering = ["-started_at"]
        verbose_name = "Aircheck Session"
        verbose_name_plural = "Aircheck Sessions"

    def __str__(self):
        return f"Legacy Aircheck {self.started_at.isoformat()}"


class ManualRecording(models.Model):
    """Logical intent shared by every physical leg of one manual recording."""

    id = models.UUIDField(primary_key=True, editable=False)
    open = models.BooleanField(default=True)
    state = models.CharField(max_length=24, default="active")
    requested_at = models.DateTimeField()
    applied = models.JSONField()
    authority = models.CharField(max_length=128)
    name = models.CharField(max_length=160)
    current_leg_id = models.UUIDField()
    owner = models.UUIDField()
    cancelled = models.JSONField(default=dict)
    interruption = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["open"], condition=models.Q(open=True),
                                               name="aircheck_manual_one_open_intent")]


class ManualRecordingLeg(models.Model):
    """Append-only source identity and mutable disposition of one encoder session."""

    id = models.UUIDField(primary_key=True, editable=False)
    recording = models.ForeignKey(ManualRecording, on_delete=models.PROTECT, related_name="legs")
    predecessor = models.ForeignKey("self", null=True, on_delete=models.PROTECT)
    ordinal = models.PositiveIntegerField()
    started_at = models.DateTimeField(db_index=True)
    owner = models.UUIDField()
    manifest = models.JSONField()
    result = models.JSONField(default=dict)
    state = models.CharField(max_length=24, default="writing")
    recovered = models.BooleanField(default=False)
    problem = models.TextField(blank=True)
    due = models.DateTimeField(null=True)
    attempts = models.PositiveIntegerField(default=0)
    claim = models.UUIDField(null=True)
    publication = models.JSONField(default=dict)
    library_state = models.CharField(max_length=16, default="disabled")
    library_track = models.ForeignKey("library.Track", null=True, on_delete=models.SET_NULL)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["recording", "ordinal"], name="aircheck_manual_unique_leg")]
        indexes = [models.Index(fields=["state", "due"], name="aircheck_manual_work_idx"),
                   models.Index(fields=["ordinal", "started_at"], name="aircheck_manual_resume_idx")]


class ManualRecordingIssueAcknowledgement(models.Model):
    """An operator has seen one settled recording issue (r0163). Written by the web application only.

    Deliberately beside the recorder's rows, not on them, and with no foreign-key constraint: the recorder's
    state, evidence and error text are never changed, and a recorder still running the previous release, which
    does not know this table, is unaffected. ``revision`` is a digest of the whole issue (the attempt count,
    error, result and publication), the leg row's PostgreSQL version and the database's identity, so a changed
    issue, a new attempt with the same words, or a recreated database is a different issue that no old
    acknowledgment covers; ``database_xid`` is the transaction clock it was made at, which bounds how long a
    reused row version could be mistaken for it (see aircheck.manual.acknowledge)."""

    leg_id = models.UUIDField()
    revision = models.CharField(max_length=64)
    database_xid = models.BigIntegerField()
    state = models.CharField(max_length=24)
    library_state = models.CharField(max_length=16)
    attempts = models.PositiveIntegerField(default=0)
    problem = models.TextField()
    acknowledged_at = models.DateTimeField(default=timezone.now)
    acknowledged_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, db_constraint=False,
                                        on_delete=models.SET_NULL, related_name="+")
    acknowledged_by_name = models.CharField(max_length=150)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["leg_id", "revision"], name="aircheck_issue_ack_once")]


class ManualCommandReceipt(models.Model):
    """A permanent command UUID tombstone with the original durable response."""

    id = models.UUIDField(primary_key=True, editable=False)
    authority = models.CharField(max_length=128)
    action = models.CharField(max_length=8)
    target = models.UUIDField(null=True)
    requested = models.JSONField()
    response = models.JSONField()


class ManualOrphanStage(models.Model):
    """Inventory of unowned stages, which the worker must never remove."""

    id = models.CharField(primary_key=True, max_length=64)
    path = models.TextField()
    discovered_at = models.DateTimeField(auto_now_add=True, db_index=True)


class ManualAircheckConfig(models.Model):
    """Station configuration for the dedicated recorder only."""

    PRESETS = (
        ("he-aacv2-64", "HE-AACv2 64 kbps"),
        ("aac-lc-256", "AAC-LC 256 kbps"),
        ("mp3-320", "LAME MP3 320 kbps"),
        ("flac", "FLAC"),
    )
    enabled = models.BooleanField(default=False)
    preset = models.CharField(max_length=16, choices=PRESETS, default="he-aacv2-64")
    pre_roll = models.PositiveSmallIntegerField(default=5, validators=[MaxValueValidator(15)],
                                                help_text="Seconds retained immediately before Start. Zero disables pre-roll.")
    post_roll = models.PositiveSmallIntegerField(default=5, validators=[MaxValueValidator(15)],
                                                 help_text="Seconds retained after Stop. Zero disables post-roll.")
    max_duration_minutes = models.PositiveSmallIntegerField(
        "maximum recording duration", default=DEFAULT_MAX_DURATION_MINUTES,
        validators=[MinValueValidator(MIN_MAX_DURATION_MINUTES), MaxValueValidator(MAX_MAX_DURATION_MINUTES),
                    StepValueValidator(MAX_DURATION_STEP_MINUTES)],
        help_text="Minutes. The recorder ends a recording that reaches this length, "
                  "counting handles, interruptions and continuations.")
    staging_directory = models.CharField(max_length=512, default="/srv/isadoraair/aircheck")
    staging_mount = models.CharField(max_length=255, blank=True, help_text="Persistent mount identity. Use UUID= or PARTUUID= when available.")
    destination = models.CharField(max_length=512, default="/srv/isadoraair/aircheck")
    destination_mount = models.CharField(max_length=255, blank=True, help_text="Leave blank if this is the staging mount.")
    register_library = models.BooleanField(default=False)
    library_category = models.ForeignKey("library.Category", null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        verbose_name = "Manual Aircheck configuration"
        verbose_name_plural = "Manual Aircheck configuration"
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name="aircheck_manual_configuration_singleton")]

    def __str__(self):
        return "Aircheck configuration"

    def clean(self):
        from aircheck.manual.configuration import validate_configuration

        validate_configuration(self)

    def save(self, *args, actor=None, **kwargs):
        from django.utils import timezone
        from aircheck.manual.authority import write_authority

        self.pk = 1
        self.full_clean()
        # Django Admin already wraps the form save in a transaction. The station
        # fence and the configuration update must share its outer commit.
        with write_authority(durable=False):
            super().save(*args, **kwargs)
            if ManualAircheckConfig.objects.filter(pk=1, enabled=False).exists():
                ManualRecording.objects.filter(open=True).update(
                    open=False, state="ended", cancelled={"reason": "disabled", "authority": actor,
                                                           "committed_utc": timezone.now().isoformat()})


# ---------------------------------------------------------------------------
# 2.1-B Release B: automated program recording.
#
# The coordinator (aircheck.scheduling) decides; the recorder above captures
# and publishes. Rules say what to record; occurrences are the concrete,
# durable program airings (or clock windows) the rules resolved to; coverage
# rows link each occurrence to the recordings that actually captured it.
# ---------------------------------------------------------------------------

class RecordingRule(models.Model):
    """One operator instruction to record (or not record) program occurrences.

    Scope (``kind``):

    * ``occurrence`` -- the program airing at one date and local start minute;
    * ``weekly``     -- the program airing at a weekday and local start minute;
    * ``rotation``   -- every airing of one Rotation;
    * ``playlist``   -- every airing of one Playlist;
    * ``clock``      -- a standalone clock window, on one ``date`` or on
      ``weekdays``, independent of programming;
    * ``date``       -- exclusions only: a whole local date.

    Precedence at one occurrence: occurrence (3) > weekly and clock-weekly (2)
    > rotation/playlist (1). A ``skip`` suppresses records at its own level and
    below; a skip with a ``parent`` suppresses only that rule, which is how a
    single date or position is excepted from a recurring rule.
    """

    KIND_OCCURRENCE = "occurrence"
    KIND_WEEKLY = "weekly"
    KIND_ROTATION = "rotation"
    KIND_PLAYLIST = "playlist"
    KIND_CLOCK = "clock"
    KIND_DATE = "date"
    KINDS = [(KIND_OCCURRENCE, "Specific occurrence"), (KIND_WEEKLY, "Weekly position"),
             (KIND_ROTATION, "Every airing of a Rotation"), (KIND_PLAYLIST, "Every airing of a Playlist"),
             (KIND_CLOCK, "Clock window"), (KIND_DATE, "Whole date (exclusion)")]
    ACTIONS = [("record", "Record"), ("skip", "Do not record")]
    MODE_PROGRAM = "program"
    MODE_CLOCK = "clock"
    MODES = [(MODE_PROGRAM, "Follow program (actual air)"), (MODE_CLOCK, "Follow clock")]
    LIBRARY = [("inherit", "Use station setting"), ("on", "Add to Library"), ("off", "Do not add to Library")]

    uuid = models.UUIDField(unique=True, editable=False)
    kind = models.CharField(max_length=12, choices=KINDS)
    action = models.CharField(max_length=8, choices=ACTIONS, default="record")
    mode = models.CharField(max_length=8, choices=MODES, default=MODE_PROGRAM)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.CASCADE, related_name="exceptions")
    date = models.DateField(null=True, blank=True)
    weekday = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MaxValueValidator(6)])
    start_minute = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MaxValueValidator(1439)],
                                                    help_text="Local minute of the day of the program position.")
    rotation = models.ForeignKey("library.Rotation", null=True, blank=True, on_delete=models.PROTECT,
                                 related_name="recording_rules")
    playlist = models.ForeignKey("library.Playlist", null=True, blank=True, on_delete=models.PROTECT,
                                 related_name="recording_rules")
    clock_start = models.TimeField(null=True, blank=True)
    clock_end = models.TimeField(null=True, blank=True)
    weekdays = models.JSONField(default=list, blank=True)
    label = models.CharField(max_length=60, blank=True)
    library = models.CharField(max_length=8, choices=LIBRARY, default="inherit")
    enabled = models.BooleanField(default=True)
    created_by = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["kind", "date", "weekday", "start_minute", "id"]
        constraints = [
            models.CheckConstraint(condition=~models.Q(rotation__isnull=False, playlist__isnull=False),
                                   name="aircheck_rule_one_content"),
        ]

    def __str__(self):
        from aircheck.scheduling.describe import describe_rule

        return describe_rule(self)

    def clean(self):
        from aircheck.scheduling.rules import validate_rule

        validate_rule(self)


class RecordingOccurrence(models.Model):
    """One concrete program airing or clock window that rules asked to record.

    ``key`` is the stable identity: ``run|<kind>:<id>|<nominal start UTC>`` for
    a program, ``clock|<start>|<end>`` for a standalone window. It never names a
    log item, a title or an hour. Rows are created shortly before they are due
    (the Upcoming view resolves further ahead without persisting) and are never
    deleted; ``state`` is the disposition and ``outcome`` the evidence.
    """

    ACTIVE_STATES = ("scheduled", "waiting", "active", "ending")
    STATES = [("scheduled", "Scheduled"), ("waiting", "Waiting for air"), ("active", "Recording"),
              ("ending", "Ending"), ("completed", "Completed"), ("partial", "Partial"), ("missed", "Missed"),
              ("cancelled", "Cancelled"), ("failed", "Failed"), ("superseded", "Schedule changed")]

    id = models.UUIDField(primary_key=True, editable=False)
    key = models.CharField(max_length=160, unique=True)
    mode = models.CharField(max_length=8, choices=RecordingRule.MODES)
    content_kind = models.CharField(max_length=8, blank=True)
    content_id = models.BigIntegerField(null=True)
    label = models.CharField(max_length=160)
    provenance = models.CharField(max_length=16, default="log")
    nominal_start = models.DateTimeField(db_index=True)
    nominal_end = models.DateTimeField()
    pre_roll = models.PositiveSmallIntegerField(default=0)
    post_roll = models.PositiveSmallIntegerField(default=0)
    rule = models.ForeignKey(RecordingRule, null=True, on_delete=models.SET_NULL, related_name="+")
    rule_ids = models.JSONField(default=list)
    library = models.CharField(max_length=8, default="inherit")
    state = models.CharField(max_length=12, choices=STATES, default="scheduled", db_index=True)
    actual_start = models.DateTimeField(null=True)
    actual_end = models.DateTimeField(null=True)
    evidence = models.JSONField(default=dict)
    outcome = models.JSONField(default=dict)
    attempts = models.PositiveSmallIntegerField(default=0)
    retry_after = models.DateTimeField(null=True)
    cancelled_by = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    cancelled_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["nominal_start", "key"]


class RecordingCoverage(models.Model):
    """One recording's capture of one occurrence.

    ``opened``: the scheduler started this recording for the occurrence;
    ``associated``: the occurrence rode on a recording opened for another one
    (a combined recording); ``manual``: an operator's manual recording covered
    it. An occurrence may have several rows (a manual recording that stopped
    early, then a scheduled remainder; a restart after an interruption).
    ``recording`` is NULL only while a Start is in flight; ``start_command`` is
    then the durable, idempotent command ID that will be re-sent.
    """

    ROLES = [("opened", "Opened"), ("associated", "Combined"), ("manual", "Manual recording")]

    occurrence = models.ForeignKey(RecordingOccurrence, on_delete=models.PROTECT, related_name="coverage")
    recording = models.ForeignKey(ManualRecording, null=True, on_delete=models.PROTECT, related_name="coverage")
    role = models.CharField(max_length=12, choices=ROLES)
    start_command = models.UUIDField(null=True, unique=True)
    stop_command = models.UUIDField(null=True, unique=True)
    requested = models.JSONField(default=dict)
    begun_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True)
    end_reason = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["begun_at", "id"]
        constraints = [models.UniqueConstraint(fields=["occurrence", "recording"],
                                               condition=models.Q(recording__isnull=False),
                                               name="aircheck_coverage_once_per_recording")]
