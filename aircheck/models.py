from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator
from django.db import models


FORMAT_CHOICES = [
    ("he_aac", "HE-AAC (fdkaac)"),
    ("mp3", "MP3 (libmp3lame)"),
    ("flac", "FLAC (lossless)"),
    ("wav", "WAV (uncompressed PCM)"),
]

# Default ffmpeg bitrate per format. HE-AAC is intended for compliance-
# archive quality (~30 MB/hr), MP3 320 is for high-quality airchecks
# an operator might want to review or reuse (~140 MB/hr).
DEFAULT_BITRATE_BY_FORMAT = {
    "he_aac": "64k",
    "mp3": "320k",
    # FLAC/WAV don't take a bitrate arg -- the field is ignored for
    # those but stays visible in admin so switching format doesn't
    # lose the last-remembered value.
    "flac": "",
    "wav": "",
}


class AircheckConfig(models.Model):
    """Singleton -- one row edited via Django admin. Everything the
    aircheck recorder needs (format, bitrate, output directory). The
    manual on/off button on /monitoring/ reads this config each time
    a new session starts, so an admin change takes effect on the
    next Start Recording press without any restart."""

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

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def clean(self):
        if self.audio_format in ("he_aac", "mp3") and not self.bitrate:
            # Auto-fill rather than reject -- form-side friendlier.
            self.bitrate = DEFAULT_BITRATE_BY_FORMAT.get(self.audio_format, "")

    def effective_bitrate(self):
        return self.bitrate or DEFAULT_BITRATE_BY_FORMAT.get(self.audio_format, "")

    def file_extension(self):
        return {
            "he_aac": "m4a",
            "mp3": "mp3",
            "flac": "flac",
            "wav": "wav",
        }.get(self.audio_format, "bin")


class AircheckSession(models.Model):
    """One row per record-start -> record-stop cycle. Populated by
    the API endpoints (start_time on creation, end_time + size_bytes
    on stop). Rows aren't strictly needed for playback -- the files
    on disk are the authoritative record -- but the table is useful
    for a Recent Aircheck list on /monitoring/ and for cleanup
    (identifying orphaned files whose row is missing, or rows whose
    file was manually deleted).

    still_running defaults to True on create; the stop endpoint flips
    it and sets ended_at. The legacy ffmpeg_pid is not used by the
    Liquidsoap-owned recorder. Long logical sessions may have durable
    internal segments, but still produce this row's single filename.
    """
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
