import math
import os
import re
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, StepValueValidator, URLValidator
from django.db import models, router, transaction
from django.db.models.functions import Coalesce
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex
from django.utils import timezone

from library.storage import royalty_report_storage
from library.services import fade_to_stop_policy, tunein_endpoint
from rbds.services.rbds_pty import CATEGORY_PTY_OVERRIDE_CHOICES


# Track.art_source values that mean "resolved via an admin-configured
# station-hosted artwork server" (UITheme.hosted_album_art_base_url),
# as opposed to embedded/Deezer/iTunes/none. "oakgrove" is the
# historical token from when this lookup was hard-coded to Oak Grove
# Radio's own server; "hosted" is the generic token new resolutions
# write going forward (see library/services/album_art.py's module
# docstring for the full rationale). Both are recognized everywhere
# "was this hosted-sourced?" matters for DISPLAY purposes -- daily
# cache-busting -- so existing "oakgrove" rows keep working correctly
# with no data migration required.
HOSTED_ART_SOURCES = {"oakgrove", "hosted"}

# Track.art_source values that must be invalidated when
# hosted_album_art_base_url actually changes (see UITheme.save()
# below) -- a STRICTLY BROADER set than HOSTED_ART_SOURCES above.
# "none" is deliberately included here even though a "none" result
# didn't itself come FROM the hosted source: it's a conclusion drawn
# by exhausting the WHOLE chain (including hosted) under whatever
# hosted config was active AT THE TIME. That conclusion stops being
# trustworthy the moment the config changes -- blank->URL means a
# previously-unresolved track never got a real hosted check at all
# and deserves one now; URL A->URL B means a track absent on A might
# genuinely exist on B. Leaving "none" rows uninvalidated would
# silently and permanently strand them on default art after an admin
# enables or repoints hosted lookup, exactly the kind of surprising,
# hard-to-notice bug this feature must not introduce. embedded/
# deezer/itunes are excluded -- those results don't depend on the
# hosted config at all and remain valid regardless.
HOSTED_ART_INVALIDATION_SOURCES = HOSTED_ART_SOURCES | {"none"}


def validate_category_storage_component(value):
    """Require a Category code used as a media directory to be one component.

    This validation gives operator-facing forms and APIs a useful error, but it
    is not the filesystem security boundary: relocation repeats the check and
    uses descriptor-relative, no-follow operations so a legacy database value
    cannot bypass confinement.
    """
    invalid = (
        not isinstance(value, str)
        or not value
        or value in (".", "..")
        or "\x00" in value
        or os.path.isabs(value)
        or os.sep in value
        or (os.altsep is not None and os.altsep in value)
    )
    if invalid:
        raise ValidationError(
            "Category code must be one directory name, not an absolute or nested path."
        )
    return value


# ---------------------------------------------------------------
# Lookup / supporting models
# ---------------------------------------------------------------

class Artist(models.Model):
    name = models.CharField(max_length=255, unique=True)
    # Manual album-art override, checked ahead of embedded/Deezer/iTunes
    # lookup — mainly for artists whose tracks have no embedded art and no
    # good remote match (used as a fallback when a track has no Album).
    cover_art = models.ImageField(upload_to="artist_covers/", blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @classmethod
    def get_or_create_ci(cls, name):
        """Case-insensitive get_or_create. Returns (artist, created).
        Same signature as Artist.objects.get_or_create(name=name), but
        treats 'CoshiKi' and 'Coshiki' as the same artist -- the
        second-seen casing maps back to the first-seen row instead of
        creating a duplicate row with the alternate case.

        Why we care: the recency check in log_builder excludes recently-
        played artists by artist_id (FK). Two case-variant Artist rows
        have DIFFERENT ids, so neither excludes the other, and both
        end up in the same hour's rotation. Reported live 2026-07-24
        after CoshiKi + Coshiki both landed in the same hour.

        Use this everywhere Artist rows are created from
        untrusted-case input (tag reads, CD rip metadata, API PATCH
        bodies, MusicBrainz responses, etc). The first-seen casing
        is preserved; if the operator later wants a specific
        capitalization they can rename in the admin (which updates
        the single row and every reference automatically)."""
        existing = cls.objects.filter(name__iexact=name).first()
        if existing is not None:
            return existing, False
        return cls.objects.get_or_create(name=name)


class Album(models.Model):
    title = models.CharField(max_length=255)
    # Separate from Track.artist - covers compilations/various-artists
    # albums where the album-level credit differs from individual track
    # artists (mirrors the ID3 TPE1 vs TPE2 distinction).
    album_artist = models.CharField(max_length=255, blank=True)
    year = models.PositiveIntegerField(null=True, blank=True)
    # Manual album-art override, checked ahead of embedded/Deezer/iTunes
    # lookup — takes priority over Artist.cover_art for tracks that have
    # an Album.
    cover_art = models.ImageField(upload_to="album_covers/", blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["title"]
        unique_together = [("title", "album_artist")]

    def __str__(self):
        return self.title


class Genre(models.Model):
    name = models.CharField(max_length=100, unique=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class CategoryKind(models.Model):
    """What broad kind of content a Category holds (music/imaging/spot/
    talk, and eventually things like a remote-URL stream). Admin-managed
    (add/remove) rather than a hardcoded choices list, since new kinds can
    imply different playback handling down the line."""
    code = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=50)
    fill_color = models.CharField(
        max_length=50, default="#374151",
        help_text="Any CSS color value (hex, rgb, rgba) — background fill "
                   "for items of this kind in the dashboard's Coming Up list.",
    )
    sort_order = models.PositiveIntegerField(default=0)
    send_to_tunein_air = models.BooleanField(
        default=False,
        verbose_name="Send to TuneIn AIR",
        help_text=(
            "Whether tracks of this kind are pushed to TuneIn's now-playing API "
            "when they air. Turn OFF for kinds you don't want listeners to see "
            "on TuneIn (imaging jingles, spots, station IDs). New kinds default "
            "to OFF so an unexpected content category never pushes to TuneIn "
            "until the operator explicitly opts it in."
        ),
    )

    class Meta:
        ordering = ["sort_order", "name"]
        verbose_name = "Category Kind"
        verbose_name_plural = "Category Kinds"

    def __str__(self):
        return self.name


#: Values of Category.analysis_backend. Retired in r0197 (library.services.analysis_backend).
ANALYSIS_BACKEND_CHOICES = [("legacy", "Legacy"), ("d4p", "D4-P")]
#: Automatic Cue Out (library.services.cue_out).
CUE_OUT_MODE_CHOICES = [("off", "Off"), ("digital", "Digital silence only"), ("threshold", "Below threshold")]
CUE_OUT_THRESHOLD_VALIDATORS = [MinValueValidator(-110), MaxValueValidator(-60)]


class Category(models.Model):
    """Rotation category - e.g. HOT_CURR, DEEP_80S. Distinct from Genre,
    which is descriptive only; Category is what actually drives rotation
    logic (RotationSlot references this, not Genre)."""
    RECENCY_MODE_CHOICES = [
        ("time", "Time-based"),
        ("proportional", "Proportional to category size"),
    ]

    code = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=100)
    kind = models.ForeignKey(CategoryKind, on_delete=models.PROTECT, related_name="categories")
    description = models.TextField(blank=True)
    color = models.CharField(max_length=20, blank=True)
    sort_order = models.PositiveIntegerField(default=0)
    artist_separation = models.FloatField(
        null=True, blank=True,
        verbose_name="Artist separation (hours)",
        help_text="Override: minimum hours before repeating the same artist in this category. Blank = use global default.",
    )
    title_separation = models.FloatField(
        null=True, blank=True,
        verbose_name="Title separation (hours)",
        help_text="Override: minimum hours before repeating the same title in this category. Blank = use global default.",
    )
    recency_mode = models.CharField(
        max_length=12, choices=RECENCY_MODE_CHOICES, default="time",
        help_text="Time-based uses fixed hour windows. Proportional scales separation to category size.",
    )
    next_start_threshold_db_override = models.FloatField(
        null=True, blank=True,
        verbose_name="Next Start Threshold (dBFS)",
        help_text="Override: dBFS threshold analyze_tracks uses to pick the "
                   "next-start trigger point on tracks in this category. Blank = "
                   "use the global AnalysisConfig default. Set MORE NEGATIVE "
                   "(quieter, e.g. -35 dBFS vs the default -26) for programme "
                   "material that runs quiet -- classical, ambient -- so we "
                   "don't fire the next track over the natural tail.",
    )
    cue_in_threshold_db_override = models.FloatField(
        null=True, blank=True,
        verbose_name="Cue In Threshold (dBFS)",
        help_text="Override: dBFS threshold for the cue-in point (first "
                   "audible content) on tracks in this category. Blank = use "
                   "global. Same reasoning as Next Start Threshold above -- "
                   "quiet material needs a quieter threshold, otherwise the "
                   "cue-in lands too far into the intro.",
    )
    cue_out_mode_override = models.CharField(
        max_length=10, null=True, blank=True, default=None, choices=CUE_OUT_MODE_CHOICES,
        verbose_name="Automatic Cue Out",
        help_text="Override: whether analysis sets Cue Out where the final silence of a track in this category "
                   "begins. Blank = use the global Analysis Configuration. Changing it moves no cue point by itself: "
                   "use Update Cue Points or Reanalyze.",
    )
    cue_out_threshold_db_override = models.FloatField(
        null=True, blank=True, validators=CUE_OUT_THRESHOLD_VALIDATORS,
        verbose_name="Cue Out Threshold (dBFS)",
        help_text="Override: audio that stays at or below this level to the end of the file counts as silence, -110 to "
                   "-60. Used only when the automatic Cue Out in effect is Below threshold. Blank = use the global "
                   "threshold.",
    )
    analysis_backend = models.CharField(
        max_length=8, null=True, blank=True, default=None,
        choices=ANALYSIS_BACKEND_CHOICES,
        verbose_name="Analysis backend",
        help_text="Not used since r0197: every category is analyzed with D4-P. Kept for services that an update does not restart.",
    )
    rbds_pty_override = models.PositiveSmallIntegerField(
        null=True, blank=True, default=None,
        choices=CATEGORY_PTY_OVERRIDE_CHOICES,
        verbose_name="RBDS PTY override",
        help_text="Overrides the station-wide PTY (Program Type) from RBDS "
                   "Config while a track from this category is playing. "
                   "'-- Default --' uses whatever PTY is set at "
                   "/admin/rbds/rbdsconfig/1/change/. Takes effect the "
                   "moment a track from this category starts (checked at "
                   "deck creation, not polled).",
    )
    rbds_ptyn = models.CharField(
        "RBDS PTYN", max_length=8, blank=True, default="",
        help_text="Optional 8-character Program Type Name sent alongside "
                   "the PTY while a track from this category is playing "
                   "(e.g. 'CLASSIC' or 'LOCAL'). Longer text is truncated "
                   "to 8 characters. Blank clears any PTYN from the "
                   "previous track rather than leaving a stale one on air. "
                   "UECP-only: StereoTool's ASCII dialect has no PTYN "
                   "command, so this field is silently ignored when "
                   "Protocol is ASCII mode at /admin/rbds/rbdsconfig/1/ "
                   "change/ (the value is kept regardless so switching "
                   "back to UECP doesn't lose it). The PTY override above "
                   "still applies in both protocols.",
    )

    def clean(self):
        super().clean()
        validate_category_storage_component(self.code)

    class Meta:
        ordering = ["sort_order", "code"]
        verbose_name_plural = "categories"

    def __str__(self):
        return self.code


class Holiday(models.Model):
    """Holiday-themed rotation weighting with ramp-in/ramp-out."""
    code = models.CharField(
        max_length=20, primary_key=True,
        help_text="Short identifier, e.g. CHRISTMAS, JULY4TH, HALLOWEEN.",
    )
    name = models.CharField(max_length=100, help_text="Display name, e.g. 'Christmas', 'Independence Day'.")
    month = models.PositiveSmallIntegerField(help_text="Month of the holiday (1-12).")
    day = models.PositiveSmallIntegerField(help_text="Day of the month (1-31).")
    ramp_in_days = models.PositiveSmallIntegerField(
        default=0,
        help_text="How many days before the holiday to start mixing in holiday content.",
    )
    ramp_out_days = models.PositiveSmallIntegerField(
        default=0,
        help_text="How many days after the holiday to keep holiday content in rotation.",
    )
    max_share = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        help_text="Max fraction of an hour's playlist that can be holiday tracks. 0.25 = 25%, 1.00 = 100%.",
    )
    max_weight_boost = models.PositiveSmallIntegerField(
        default=0,
        help_text="Extra rotation weight added to holiday-tagged tracks during the ramp period.",
    )

    class Meta:
        ordering = ["month", "day"]

    def __str__(self):
        return self.name


# ---------------------------------------------------------------
# Track - the core model
# ---------------------------------------------------------------

# Write guards another app registers for Track columns it OWNS on some Tracks
# (spoken.apps registers the spoken projection's: a Track linked to a
# SpokenAsset is a projection, its file/category/title/artist/readiness come
# from the projection service, never from an ordinary edit). Each guard is a
# (save, update, bulk_update) triple of callables that raise to refuse; the
# library itself never calls into those apps directly.
TRACK_WRITE_GUARDS = []

# A save guard may return UPDATE_ONLY: it admits the write only as an UPDATE
# of the existing row. Track.save then forces an update, so a stale instance
# whose row was deleted fails instead of silently re-inserting it.
UPDATE_ONLY = "update_only"


class TrackWriteRefused(Exception):
    """A registered guard refused a Track write (e.g. a projection-owned
    column of a projected spoken Track)."""


def register_track_write_guard(save, update, bulk_update) -> None:
    if (save, update, bulk_update) not in TRACK_WRITE_GUARDS:
        TRACK_WRITE_GUARDS.append((save, update, bulk_update))


def _claim_source_paths(paths, using) -> None:
    """Take the per-path registration lock (library.services.source_paths) for every path, in a stable
    order, inside the caller's transaction.  Cleanup of a deleted Track's audio takes the same lock."""
    from library.services import source_paths
    for path in sorted({p for p in paths if p}):
        source_paths.acquire(path, using, timeout_ms=source_paths.REGISTRATION_LOCK_TIMEOUT_MS)


class TrackQuerySet(models.QuerySet):
    def update(self, **kwargs):
        from library.services import cue_markers
        cue_markers.guard_columns(kwargs)
        for _save, update, _bulk in TRACK_WRITE_GUARDS:
            update(self, kwargs)
        if kwargs.get("ready2air") is not None and kwargs["ready2air"] is not False:
            from library.services import media_holds
            with transaction.atomic(using=self.db):
                target = kwargs.get("filepath")
                if isinstance(target, str) and target:
                    _claim_source_paths([target], self.db)      # a path before any row, as everywhere
                ids, held = media_holds.lock_for_approval(self)
                if not held:
                    return self._approve(ids, kwargs) if ids else 0
                return ((self._approve(ids - held, kwargs) if ids - held else 0)
                        + self.filter(pk__in=held)._update_claimed({**kwargs, "ready2air": False}))
        return self._update_claimed(kwargs)

    def _approve(self, ids, kwargs):
        from library.services import new_music
        new_music.ready(ids)
        return self.filter(pk__in=ids)._update_claimed(kwargs)

    def _update_claimed(self, kwargs):
        target = kwargs.get("filepath")
        if isinstance(target, str) and target:
            with transaction.atomic(using=self.db):
                _claim_source_paths([target], self.db)
                return super().update(**kwargs)
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        from library.services import cue_markers
        cue_markers.guard_columns(fields)
        objs = list(objs)
        for _save, _update, bulk in TRACK_WRITE_GUARDS:
            bulk(objs, fields)
        # Django writes each batch through ``update``, which keeps the held ones of the batch off.
        return self._bulk_update_claimed(objs, fields, batch_size)

    def _bulk_update_claimed(self, objs, fields, batch_size):
        if "filepath" in fields:
            with transaction.atomic(using=self.db):
                _claim_source_paths([o.filepath for o in objs], self.db)
                return super().bulk_update(objs, fields, batch_size=batch_size)
        return super().bulk_update(objs, fields, batch_size=batch_size)

    def bulk_create(self, objs, *args, **kwargs):
        from library.services import cue_markers
        objs = list(objs)
        for obj in objs:
            cue_markers.guard_new_track(obj)
        # Creation at a projection-reserved path must pass the same guards as
        # Model.save()/objects.create().  Projection's exact grant deliberately
        # uses Django's base QuerySet primitive and therefore remains the only
        # bypass.
        for obj in objs:
            for save, _update, _bulk in TRACK_WRITE_GUARDS:
                save(obj, None)
        with transaction.atomic(using=self.db):
            _claim_source_paths([o.filepath for o in objs], self.db)
            return super().bulk_create(objs, *args, **kwargs)

    def update_or_create(self, defaults=None, create_defaults=None, **kwargs):
        """Django's update_or_create, with the path lock taken before its row lock (3.11).

        Django locks the matched row (``select_for_update``) and only then saves ``defaults``; a
        ``filepath`` there makes ``Track.save`` claim the new path while holding that row, the reverse of
        ``update(filepath=...)``, which claims the path before writing the row -- a lock-order cycle
        PostgreSQL aborts as a deadlock.  Claiming a literal ``defaults["filepath"]`` first, in the same
        transaction and on the same connection, makes every path-registering write path-then-row (the
        save's own claim is then re-entrant).  The lookup and ``create_defaults`` need no early claim: the
        creating branch holds no row lock when ``save`` claims its path.  A callable ``filepath`` default
        is not evaluated early, so it keeps Django's row-then-path order (no caller passes one)."""
        target = (defaults or {}).get("filepath")
        if not (isinstance(target, str) and target):
            return super().update_or_create(defaults, create_defaults, **kwargs)
        self._for_write = True
        with transaction.atomic(using=self.db):
            _claim_source_paths([target], self.db)
            return super().update_or_create(defaults, create_defaults, **kwargs)


class Track(models.Model):
    ENERGY_CHOICES = [
        ("slow", "Slow"),
        ("midtempo", "Midtempo"),
        ("upbeat", "Upbeat"),
    ]
    VOCAL_TYPE_CHOICES = [
        ("male", "Male"),
        ("female", "Female"),
        ("group", "Group"),
    ]
    END_TYPE_CHOICES = [
        ("auto", "Auto"),
        ("nofade", "No fade"),
        ("cold", "Cold"),
        ("fade", "Fade"),
    ]

    # --- File identity ---
    filepath = models.CharField(max_length=1024, unique=True)
    filename = models.CharField(max_length=255)
    format = models.CharField(max_length=20, blank=True)

    # --- Metadata ---
    title = models.CharField(max_length=255)
    artist = models.ForeignKey(Artist, on_delete=models.PROTECT, related_name="tracks")
    album = models.ForeignKey(Album, on_delete=models.SET_NULL, null=True, blank=True, related_name="tracks")
    genre = models.ForeignKey(Genre, on_delete=models.SET_NULL, null=True, blank=True, related_name="tracks")
    year = models.PositiveIntegerField(null=True, blank=True)
    track_number = models.PositiveSmallIntegerField(null=True, blank=True)
    disc_number = models.PositiveSmallIntegerField(null=True, blank=True)
    composer = models.CharField(max_length=255, blank=True)
    publisher = models.CharField(max_length=255, blank=True)
    record_label = models.CharField(max_length=255, blank=True)
    isrc = models.CharField(
        max_length=15, blank=True, default="",
        help_text="International Standard Recording Code (12 chars, format "
                    "CC-XXX-YY-NNNNN). Required by SoundExchange for royalty "
                    "reporting; falls back to album + record label when missing. "
                    "Auto-populated from ID3 TSRC / Vorbis ISRC at import if "
                    "present in the file's tags; can be filled in later via "
                    "the backfill_isrc management command or edited by hand.",
    )
    comments = models.TextField(blank=True)

    # --- Audio technical ---
    duration_seconds = models.FloatField(null=True, blank=True)
    sample_rate = models.PositiveIntegerField(null=True, blank=True)
    channels = models.PositiveSmallIntegerField(null=True, blank=True)
    bit_depth = models.PositiveSmallIntegerField(null=True, blank=True)

    # --- Playout marks (seconds from start of file) ---
    cue_in_seconds = models.FloatField(default=0)
    cue_out_seconds = models.FloatField(null=True, blank=True)
    next_start_seconds = models.FloatField(null=True, blank=True)  # auto-mix trigger point
    intro_until_seconds = models.FloatField(null=True, blank=True)
    sweep_start_seconds = models.FloatField(null=True, blank=True)
    outro_starts_seconds = models.FloatField(null=True, blank=True)
    hook_in_seconds = models.FloatField(null=True, blank=True)
    hook_out_seconds = models.FloatField(null=True, blank=True)
    # The eight markers above change only through library.services.cue_markers,
    # which keeps each marker's protection and provenance here and bumps the
    # revision on every change of a value or its protection (optimistic
    # concurrency for Track Detail and stale analyzers). An absent entry for a
    # marker with a value means historical, unknown provenance.
    cue_marker_state = models.JSONField(default=dict, db_default={}, blank=True)
    cue_marker_revision = models.PositiveBigIntegerField(default=0, db_default=0)
    # A pending (re)analysis request -- separate from the markers, so asking for
    # analysis never destroys a valid Next Start.
    analysis_requested_at = models.DateTimeField(null=True, blank=True, db_index=True)

    # --- Scheduling ---
    category = models.ForeignKey(Category, on_delete=models.SET_NULL, null=True, blank=True, related_name="tracks")
    additional_categories = models.ManyToManyField(
        Category, blank=True, related_name="secondary_tracks",
        help_text="Also eligible for rotation in these categories, on top of the "
                   "primary category above -- e.g. a blues-rock song filed under "
                   "Blues that should also play in the Rock rotation, without a "
                   "second physical copy of the file.",
    )
    rotation_weight = models.PositiveSmallIntegerField(
        default=2,
        help_text="0-5. How likely it is to be picked within its category. 2 is the neutral weight and what a new Track gets; "
                  "what each weight counts for is set under Rotation Weights and New Music. It never "
                  "overrides artist or title separation. 0 is seldom, not never: use ready2air to take a "
                  "track out of rotation.",
    )
    ready2air = models.BooleanField(default=False)  # gate: must be human-reviewed before entering rotation
    blocked_slots = ArrayField(
        models.PositiveSmallIntegerField(), blank=True, default=list,
        help_text="Hour x day-of-week slots blocked from auto-rotation, "
                   "encoded as day_of_week*24 + hour (day_of_week: Monday=0, "
                   "matching Python's .weekday() and ScheduleBlock's own "
                   "convention). Empty = always available.",
    )
    energy = models.CharField(max_length=10, choices=ENERGY_CHOICES, blank=True)
    vocal_type = models.CharField(max_length=10, choices=VOCAL_TYPE_CHOICES, blank=True)
    end_type = models.CharField(max_length=10, choices=END_TYPE_CHOICES, default="auto")
    holidays = models.ManyToManyField(Holiday, blank=True, related_name="tracks")

    # --- State ---
    play_count = models.PositiveIntegerField(default=0)
    last_played_at = models.DateTimeField(null=True, blank=True)
    waveform_path = models.CharField(max_length=1024, blank=True)
    related_artists = models.CharField(max_length=500, blank=True)  # extracted feat./ft. credits
    remote_url = models.URLField(blank=True)  # for syndicated/remote-hosted audio, not stored locally

    # --- Album art cache ---
    # Resolved once (embedded file art / Deezer / iTunes / none) and cached
    # here so repeat plays don't re-extract or re-query external APIs.
    # Album/Artist manual cover_art overrides are checked live, ahead of
    # this cache, and are never written into it (see album_art.py).
    ART_SOURCE_CHOICES = [
        ("embedded", "Embedded in file"),
        ("hosted", "Station-hosted artwork"),
        ("oakgrove", "Oak Grove Radio hosted art (legacy)"),  # pre-UITheme-
        # config rows; see HOSTED_ART_SOURCES above -- kept only so old
        # cached rows keep a friendly admin label, never written by new
        # resolutions.
        ("deezer", "Deezer"),
        ("itunes", "iTunes"),
        ("none", "None found"),
    ]
    art_url = models.CharField(max_length=1024, blank=True)
    art_source = models.CharField(max_length=20, choices=ART_SOURCE_CHOICES, blank=True)
    art_checked_at = models.DateTimeField(null=True, blank=True)

    # --- RBDS override ---
    alt_send_enabled = models.BooleanField(
        default=False,
        help_text="If checked, alt_send_text is sent to RBDS instead of the normal artist/title.",
    )
    alt_send_text = models.CharField(
        max_length=64, blank=True,
        help_text="Alternate RadioText sent to RBDS when alt_send_enabled is checked (64-char RBDS RadioText limit).",
    )

    # Populated by api_library_upload when a user in the Contributor
    # group (or any other future upload-capable role) submits a track.
    # NULL for historical tracks and for tracks imported via
    # management commands / CD ripping / syndicated ingest -- i.e.
    # anything that predates the Contributor feature. Displayed on
    # /track/<pk>/ so the reviewing operator can see who to follow up
    # with, and used by the middleware/view gating to enforce
    # "Contributors can delete their own not-yet-approved uploads."
    # SET_NULL on user delete so removing a former Contributor leaves
    # their contributed tracks in the library instead of cascading
    # them out.
    uploaded_by = models.ForeignKey(
        "auth.User", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="uploaded_tracks",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TrackQuerySet.as_manager()

    class Meta:
        ordering = ["artist", "title"]
        indexes = [
            models.Index(fields=["category", "ready2air"]),
            GinIndex(fields=["blocked_slots"]),
        ]

    def __str__(self):
        return f"{self.artist} - {self.title}"

    def check_write_guards(self, update_fields=None) -> bool:
        """Raise TrackWriteRefused if a registered guard refuses saving this
        instance as it is now (views call it BEFORE side effects). True when
        a guard admitted it only as an update of the existing row."""
        update_only = False
        for save, _update, _bulk in TRACK_WRITE_GUARDS:
            if save(self, update_fields) == UPDATE_ONLY:
                update_only = True
        return update_only

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        from library.services import cue_markers
        cue_markers.remember_loaded(instance)
        instance._remember_loaded_filepath()
        return instance

    def refresh_from_db(self, *args, **kwargs):
        super().refresh_from_db(*args, **kwargs)
        from library.services import cue_markers
        cue_markers.remember_loaded(self)
        self._remember_loaded_filepath()

    def _remember_loaded_filepath(self) -> None:
        if "filepath" in self.__dict__:
            self.__dict__["_loaded_filepath"] = self.__dict__["filepath"]

    def _filepath_to_claim(self, update_fields):
        """The path this save newly registers (a creation, or a changed ``filepath``), else None."""
        if "filepath" not in self.__dict__:
            return None
        if update_fields is not None and "filepath" not in update_fields:
            return None
        if self._state.adding or self.__dict__["filepath"] != self.__dict__.get("_loaded_filepath"):
            return self.filepath or None
        return None

    def save(self, *args, **kwargs):
        from library.services import cue_markers
        kwargs = cue_markers.guard_track_save(self, kwargs)
        if kwargs.get("update_fields") is not None and not kwargs["update_fields"]:
            return              # nothing but marker columns, which this save may not write
        if self.check_write_guards(kwargs.get("update_fields")):
            kwargs["force_update"] = True
        fields = kwargs.get("update_fields")
        if self.pk is not None and self.__dict__.get("ready2air") and (fields is None or "ready2air" in fields):
            # An operator's hold outlasts every delivery and edit that would approve the Track again.
            from library.services import media_holds
            using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
            with transaction.atomic(using=using):
                self._save_claimed(args, kwargs)
                if media_holds.keep_unapproved(self.pk, using):
                    self.ready2air = False
        else:
            self._save_claimed(args, kwargs)
        if self.__dict__.get("ready2air") and (fields is None or "ready2air" in fields):
            from library.services import new_music
            new_music.ready([self.pk])
        cue_markers.remember_loaded(self)
        self._remember_loaded_filepath()

    def _save_claimed(self, args, kwargs):
        claim = self._filepath_to_claim(kwargs.get("update_fields"))
        if claim is None:
            super().save(*args, **kwargs)
        else:
            # Registering a source path: hold its advisory lock for this write's transaction so a concurrent
            # post-delete cleanup of the same path cannot unlink the audio before this row is visible.
            using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
            with transaction.atomic(using=using):
                from library.services import media_publication
                media_publication.require_settled(self.__dict__.get("_loaded_filepath"))     # the path it leaves
                _claim_source_paths([claim], using)
                super().save(*args, **kwargs)


class MediaPublicationReceipt(models.Model):
    """The database half of a journaled publication, committed with its Track changes."""

    path_key = models.CharField(max_length=32, primary_key=True)
    token = models.CharField(max_length=32)
    track_id = models.PositiveBigIntegerField()
    timing = models.JSONField()


# ---------------------------------------------------------------
# MediaPlaybackIncident - durable attribution/validation queue
# ---------------------------------------------------------------

class MediaPlaybackIncident(models.Model):
    """Immutable playback evidence plus the asynchronous validation result.

    The playback engine creates one row only after the affected deck has been
    detached from the shared pipeline.  The row is also the durable work queue:
    a single background validator consumes pending rows without ever delaying
    the GLib/playout path.  It deliberately does not mutate Track readiness.
    """

    TRIGGER_WATCHDOG = "watchdog_stall"
    TRIGGER_DECK_ERROR = "deck_pipeline_error"
    TRIGGER_CHOICES = [
        (TRIGGER_WATCHDOG, "Deck watchdog stall"),
        (TRIGGER_DECK_ERROR, "Deck GStreamer error"),
    ]

    STATE_PENDING = "pending"
    STATE_VALIDATING = "validating"
    STATE_COMPLETE = "complete"
    STATE_CHOICES = [
        (STATE_PENDING, "Pending"),
        (STATE_VALIDATING, "Validating"),
        (STATE_COMPLETE, "Complete"),
    ]

    CLASS_CONFIRMED_MEDIA_FAILURE = "CONFIRMED_MEDIA_FAILURE"
    CLASS_GSTREAMER_COMPATIBILITY = "GSTREAMER_MEDIA_COMPATIBILITY_FAILURE"
    CLASS_ENGINE_COMPLETION_PATH = "ENGINE_COMPLETION_PATH_FAILURE"
    CLASS_VALIDATION_CLEAN = "MEDIA_VALIDATION_CLEAN"
    CLASS_FILE_MISSING_OR_CHANGED = "FILE_MISSING_OR_CHANGED"
    CLASS_INCONCLUSIVE = "INCONCLUSIVE"
    CLASSIFICATION_CHOICES = [
        (CLASS_CONFIRMED_MEDIA_FAILURE, "Confirmed media failure"),
        (CLASS_GSTREAMER_COMPATIBILITY, "GStreamer media compatibility failure"),
        (CLASS_ENGINE_COMPLETION_PATH, "Engine completion-path failure"),
        (CLASS_VALIDATION_CLEAN, "Media validation clean"),
        (CLASS_FILE_MISSING_OR_CHANGED, "File missing or changed"),
        (CLASS_INCONCLUSIVE, "Inconclusive"),
    ]

    NOTIFY_PENDING = "pending"
    NOTIFY_SENT = "sent"
    NOTIFY_SUPPRESSED = "suppressed"
    NOTIFY_DISABLED = "disabled"
    NOTIFY_NO_RECIPIENTS = "no_recipients"
    NOTIFY_FAILED = "failed"
    NOTIFICATION_CHOICES = [
        (NOTIFY_PENDING, "Pending"),
        (NOTIFY_SENT, "Sent"),
        (NOTIFY_SUPPRESSED, "Suppressed by cooldown"),
        (NOTIFY_DISABLED, "Notifications disabled"),
        (NOTIFY_NO_RECIPIENTS, "No recipients"),
        (NOTIFY_FAILED, "Delivery failed"),
    ]

    track = models.ForeignKey(
        Track, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="media_playback_incidents",
    )
    track_id_snapshot = models.BigIntegerField(null=True, blank=True)
    track_title_snapshot = models.CharField(max_length=255, blank=True, default="")
    track_artist_snapshot = models.CharField(max_length=255, blank=True, default="")
    filepath_snapshot = models.CharField(max_length=1024)
    slot = models.CharField(max_length=1)
    deck_generation = models.PositiveBigIntegerField()
    trigger = models.CharField(max_length=32, choices=TRIGGER_CHOICES)
    detected_at = models.DateTimeField(auto_now_add=True, db_index=True)
    runtime_commit = models.CharField(max_length=64, blank=True, default="")

    playback_position_seconds = models.FloatField(null=True, blank=True)
    track_duration_seconds = models.FloatField(null=True, blank=True)
    observed_duration_seconds = models.FloatField(null=True, blank=True)
    media_buffer_count = models.PositiveBigIntegerField(default=0)
    last_media_buffer_age_seconds = models.FloatField(null=True, blank=True)
    eos_snapshot = models.JSONField(default=dict, blank=True)
    gstreamer_error = models.TextField(blank=True, default="")
    gstreamer_debug = models.TextField(blank=True, default="")

    file_exists_snapshot = models.BooleanField(null=True, blank=True)
    file_size_snapshot = models.BigIntegerField(null=True, blank=True)
    file_mtime_ns_snapshot = models.BigIntegerField(null=True, blank=True)

    validation_state = models.CharField(
        max_length=16, choices=STATE_CHOICES, default=STATE_PENDING, db_index=True,
    )
    validation_attempts = models.PositiveSmallIntegerField(default=0)
    classification = models.CharField(
        max_length=48, choices=CLASSIFICATION_CHOICES, blank=True, default="", db_index=True,
    )
    validator_detail = models.JSONField(default=dict, blank=True)
    validated_at = models.DateTimeField(null=True, blank=True)

    notification_status = models.CharField(
        max_length=24, choices=NOTIFICATION_CHOICES, default=NOTIFY_PENDING,
    )
    notification_identity = models.CharField(max_length=64, blank=True, default="", db_index=True)
    notified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-detected_at"]
        indexes = [
            models.Index(fields=["validation_state", "detected_at"]),
            models.Index(fields=["classification", "detected_at"]),
            models.Index(fields=["track", "detected_at"]),
        ]

    def __str__(self):
        return (
            f"{self.detected_at:%Y-%m-%d %H:%M:%S} deck {self.slot} "
            f"generation {self.deck_generation}: "
            f"{self.classification or self.validation_state}"
        )


# ---------------------------------------------------------------
# DuplicateCandidate - recorded operator decisions about pairs of Tracks
# ---------------------------------------------------------------

class DuplicateCandidate(models.Model):
    """A recorded review of a pair of Tracks. Library Reconciliation writes
    only ``keep_both`` ("not a duplicate"). Other rows are records left by the
    retired whole-file-hash workflow: Reconciliation shows them, nothing acts
    on them, and deleting either Track removes them."""
    CONFIDENCE_CHOICES = [
        ("exact", "Exact (identical file bytes)"),
        ("probable", "Probable (same title/artist/duration)"),
    ]
    RESOLUTION_CHOICES = [
        ("unresolved", "Unresolved"),
        ("keep_a", "Keep A, delete B"),
        ("keep_b", "Keep B, delete A"),
        ("keep_both", "Keep both (not actually a duplicate)"),
    ]

    track_a = models.ForeignKey(Track, on_delete=models.CASCADE, related_name="duplicate_candidates_as_a")
    track_b = models.ForeignKey(Track, on_delete=models.CASCADE, related_name="duplicate_candidates_as_b")
    confidence = models.CharField(max_length=10, choices=CONFIDENCE_CHOICES)
    resolution = models.CharField(max_length=10, choices=RESOLUTION_CHOICES, default="unresolved")
    applied = models.BooleanField(default=False, help_text="Set by apply_duplicate_resolutions once it has actually acted on this resolution.")
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-confidence", "-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["track_a", "track_b"], name="unique_duplicate_pair"),
        ]

    def __str__(self):
        return f"{self.track_a} <-> {self.track_b} ({self.confidence})"


# ---------------------------------------------------------------
# Rotation - ordered hour template of Category slots
# ---------------------------------------------------------------

class Rotation(models.Model):
    """Ordered list of Category slots that fills an hour. The log
    builder walks slots in position order, picking one Track per slot
    from that slot's Category (respecting recency)."""
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class RotationSlot(models.Model):
    """One position within a Rotation. `position` is maintained by the
    drag-to-sort admin inline — don't set it by hand.

    Exactly one of `category`/`track` is set. A `category` slot is the
    original behavior — the log builder randomly picks an eligible track
    from that category, respecting recency separation. A `track` slot is
    a direct insert (the hybrid rotation/playlist ask) — the log builder
    uses that exact track every time, completely skipping recency
    separation on the way in (even if it's a music track that would
    otherwise violate it). The resulting LogItem still gets a real
    scheduled_time, so it counts as "recently played" for any category
    slots that come after it, in this build or in future ones."""
    rotation = models.ForeignKey(Rotation, on_delete=models.CASCADE, related_name="slots")
    position = models.PositiveIntegerField(default=0, db_index=True)
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="rotation_slots", null=True, blank=True)
    track = models.ForeignKey(
        Track, on_delete=models.PROTECT, related_name="rotation_slot_inserts", null=True, blank=True,
        help_text="Direct track insert — bypasses category random-pick and recency checks for this slot.",
    )

    class Meta:
        # ordering[0] must be the per-parent position field, not the
        # parent FK — django-admin-sortable2 reads ordering[0] to find
        # the sort field. The parent rotation is implicit when an
        # inline filters by its parent.
        ordering = ["position"]
        unique_together = [("rotation", "position")]

    def clean(self):
        if bool(self.category_id) == bool(self.track_id):
            raise ValidationError("Set exactly one of category or track, not both or neither.")

    def __str__(self):
        target = self.category if self.category_id else f"[track] {self.track}"
        return f"{self.rotation} #{self.position} -> {target}"


# ---------------------------------------------------------------
# Playlist - hand-curated ordered list of Tracks
# ---------------------------------------------------------------

class Playlist(models.Model):
    """Curated ordered list of specific Tracks. The log builder copies
    items into LogItems in position order, no recency or pool picking."""
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class PlaylistItem(models.Model):
    """One position within a Playlist. `position` is maintained by the
    drag-to-sort admin inline — don't set it by hand."""
    playlist = models.ForeignKey(Playlist, on_delete=models.CASCADE, related_name="items")
    position = models.PositiveIntegerField(default=0, db_index=True)
    track = models.ForeignKey(Track, on_delete=models.PROTECT, related_name="playlist_items")

    class Meta:
        # see RotationSlot.Meta.ordering — same reason
        ordering = ["position"]
        unique_together = [("playlist", "position")]

    def __str__(self):
        return f"{self.playlist} #{self.position} -> {self.track}"


# ---------------------------------------------------------------
# ScheduleProfile - a named, stable schedule namespace (roadmap 3.1)
# ---------------------------------------------------------------

class ScheduleProfileStateError(RuntimeError):
    """The active/default schedule profile pointers are missing and cannot
    be reconstructed without guessing."""


class ScheduleProfile(models.Model):
    """A named schedule namespace. Every ScheduleBlock (weekly recurring
    AND one-off specific_date) belongs to exactly one profile, and
    schedule resolution never crosses profiles: a specific-date block in
    profile A has no effect while resolving profile B, and a missing
    block in the selected profile does NOT fall through to another one.

    `uuid` is the immutable, station-independent identity that future
    schedule-aware features and portable configuration can reference;
    the integer pk stays the convenient internal key. The name is only a
    label. "Which profile is in use" lives in ScheduleProfileState, never
    in a per-row flag, so there is exactly one authoritative pointer.

    Lifecycle (create/clone/activate/archive UI) arrives in a later
    release; `is_archived` is reserved for it. Profiles referenced by a
    ScheduleBlock or a generated PlaylistLog cannot be deleted (PROTECT)."""
    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True, default="")
    sort_order = models.IntegerField(default=0)
    is_archived = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name


class ScheduleProfileState(models.Model):
    """Singleton (pk=1) holding the two distinct profile pointers.

    * active_profile  -- the profile used for NEW schedule resolution now.
    * default_profile -- the persistent normal/fallback profile that later
      lifecycle/event features return to.

    Both start out pointing at the migrated "Default Schedule". Changing
    the active pointer never rewrites existing PlaylistLogs and never
    rebuilds already-built future logs."""
    active_profile = models.ForeignKey(
        ScheduleProfile, on_delete=models.PROTECT, related_name="+",
    )
    default_profile = models.ForeignKey(
        ScheduleProfile, on_delete=models.PROTECT, related_name="+",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Schedule Profile State"
        verbose_name_plural = "Schedule Profile State"

    def __str__(self):
        return f"Active: {self.active_profile}; Default: {self.default_profile}"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        """The state row, with both profiles loaded in the same query.

        The 3.1A migration always creates it, so a missing row is an
        abnormal state and this fails closed rather than guessing:

        * row exists -> returned as is;
        * row missing and EXACTLY ONE profile exists -> the row is
          recreated with that sole profile as both active and default
          (there is nothing to choose between);
        * row missing and several profiles exist -> ScheduleProfileStateError.
          Which one is active or default is a station decision; picking by
          pk, sort order, name or archive flag could silently switch the
          on-air schedule;
        * row missing and no profile exists -> ScheduleProfileStateError.
          Configuration is never manufactured at runtime."""
        related = ("active_profile", "default_profile")
        try:
            return cls.objects.select_related(*related).get(pk=1)
        except cls.DoesNotExist:
            pass
        profile_ids = list(ScheduleProfile.objects.values_list("pk", flat=True)[:2])
        if len(profile_ids) != 1:
            raise ScheduleProfileStateError(
                "ScheduleProfileState is missing and cannot be reconstructed safely: "
                + ("no schedule profile exists" if not profile_ids
                   else "more than one schedule profile exists, so the active and default "
                        "profiles are ambiguous")
                + ". Restore the singleton row (pk=1) with the intended active_profile and "
                  "default_profile; nothing was changed."
            )
        cls.objects.get_or_create(
            pk=1, defaults={"active_profile_id": profile_ids[0], "default_profile_id": profile_ids[0]},
        )
        return cls.objects.select_related(*related).get(pk=1)

    @classmethod
    def get_active_profile(cls):
        return cls.load().active_profile


# ---------------------------------------------------------------
# ScheduleBlock - maps a Rotation or Playlist onto real time
# ---------------------------------------------------------------

class ScheduleBlock(models.Model):
    """Maps either a Rotation (algorithmic, category slots) or a
    Playlist (curated tracks) onto a real time range.

    Time matching: either recurring weekly pattern (day_of_week set) or
    one-off override for a specific date (specific_date set). Exactly
    one of the two must be set — never both, never neither.

    Content: exactly one of (rotation, playlist) must be set — also
    enforced by check constraint.

    Precedence is implicit, not an explicit priority field: within one
    profile, a ScheduleBlock with specific_date matching that date always
    wins over a recurring day_of_week match. Holiday specials and one-off
    remote broadcasts just override transparently.

    Every block belongs to exactly one ScheduleProfile. Within a profile
    a recurring slot is unique by (day_of_week, start_time) and a dated
    slot by (specific_date, start_time) -- exact start_time, not hour, so
    several blocks with different start times inside one hour remain
    representable later."""
    DAY_CHOICES = [
        (0, "Monday"), (1, "Tuesday"), (2, "Wednesday"), (3, "Thursday"),
        (4, "Friday"), (5, "Saturday"), (6, "Sunday"),
    ]

    profile = models.ForeignKey(
        ScheduleProfile, on_delete=models.PROTECT, related_name="schedule_blocks",
    )
    day_of_week = models.PositiveSmallIntegerField(choices=DAY_CHOICES, null=True, blank=True)
    specific_date = models.DateField(null=True, blank=True)
    start_time = models.TimeField()
    end_time = models.TimeField()
    rotation = models.ForeignKey(
        Rotation, on_delete=models.PROTECT,
        null=True, blank=True, related_name="schedule_blocks",
    )
    playlist = models.ForeignKey(
        Playlist, on_delete=models.PROTECT,
        null=True, blank=True, related_name="schedule_blocks",
    )

    class Meta:
        ordering = ["specific_date", "day_of_week", "start_time"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(day_of_week__isnull=False, specific_date__isnull=True)
                    | models.Q(day_of_week__isnull=True, specific_date__isnull=False)
                ),
                name="scheduleblock_exactly_one_of_day_or_date",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(rotation__isnull=False, playlist__isnull=True)
                    | models.Q(rotation__isnull=True, playlist__isnull=False)
                ),
                name="scheduleblock_exactly_one_of_rotation_or_playlist",
            ),
            # One side of day_of_week/specific_date is always NULL, so
            # plain NULL-tolerant uniqueness would never fire; these are
            # partial (conditional) unique constraints per block kind.
            models.UniqueConstraint(
                fields=["profile", "day_of_week", "start_time"],
                condition=models.Q(day_of_week__isnull=False),
                name="scheduleblock_unique_weekly_slot_per_profile",
            ),
            models.UniqueConstraint(
                fields=["profile", "specific_date", "start_time"],
                condition=models.Q(specific_date__isnull=False),
                name="scheduleblock_unique_dated_slot_per_profile",
            ),
        ]

    @property
    def content(self):
        return self.rotation or self.playlist

    @property
    def content_kind(self):
        if self.rotation_id:
            return "rotation"
        if self.playlist_id:
            return "playlist"
        return None

    def __str__(self):
        when = self.specific_date if self.specific_date is not None else self.get_day_of_week_display()
        return f"{when} {self.start_time}-{self.end_time}: {self.content}"


# ---------------------------------------------------------------
# PlaylistLog - a generated day's log
# ---------------------------------------------------------------

class PlaylistLog(models.Model):
    STATUS_CHOICES = [
        ("draft", "Draft"),
        ("approved", "Approved"),
    ]

    date = models.DateField()
    hour = models.PositiveSmallIntegerField(default=0)
    generated_at = models.DateTimeField(auto_now=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="draft")
    # Provenance: the profile actually used when this log was generated
    # (captured once at build start, never re-derived from the current
    # active pointer). NULL means legacy/unknown -- logs generated before
    # profiles existed, or built directly from a chosen playlist rather
    # than by schedule resolution. Historical rows are deliberately NOT
    # backfilled: assigning them to a profile would manufacture history.
    schedule_profile = models.ForeignKey(
        ScheduleProfile, on_delete=models.PROTECT, null=True, blank=True,
        related_name="playlist_logs",
    )
    # [P0] 1.21: the actual UTC start of the DST fall-back successor hour for
    # which this approved log's single replay was authorized -- set once by the
    # engine, under this row's lock, in the same transaction as the replay
    # occurrences (LogItem origin "dst_replay"). Once set, the log is never
    # authorized again, whatever later happens to those occurrences. NULL on
    # every other log. See library.services.dst_fallback.
    dst_replay_hour_start = models.DateTimeField(null=True, blank=True, editable=False)
    # 2.1-B Release B: the programming sources this log was built from, in
    # order -- [{"minute", "kind" ("rotation"/"playlist"), "id", "name",
    # "block_id", "origin"}]. Written once by _persist_log. NULL means the
    # log predates program provenance (or was written by another path):
    # scheduled recording then never infers which program an item belonged to.
    segment_plan = models.JSONField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ["-date", "hour"]
        unique_together = [("date", "hour")]

    def __str__(self):
        return f"Log for {self.date} {self.hour:02d}:00 ({self.status})"


class LogItem(models.Model):
    """One scheduled track within a PlaylistLog, produced by the
    rotation walker: ScheduleProfile -> ScheduleBlock -> Rotation ->
    RotationSlot (by weight) -> Category -> Track (or ScheduleBlock ->
    Playlist -> PlaylistItem -> Track). There is no Clock/ClockSlot layer.

    track_title/track_artist are a snapshot of the track's identity at
    the moment this LogItem was created -- kept independent of the live
    Track row so a historical log entry stays readable (what actually
    aired) even after the underlying Track/file is deleted (e.g. a
    library reorganization). track itself is SET_NULL rather than
    PROTECT for the same reason: old play history shouldn't block
    deleting a track that's no longer wanted."""
    playlist_log = models.ForeignKey(PlaylistLog, on_delete=models.CASCADE, related_name="items")
    position = models.PositiveIntegerField()
    scheduled_time = models.DateTimeField()
    track = models.ForeignKey(Track, on_delete=models.SET_NULL, null=True, blank=True, related_name="log_items")
    track_title = models.CharField(max_length=255, blank=True, default="")
    track_artist = models.CharField(max_length=255, blank=True, default="")
    category = models.ForeignKey(Category, on_delete=models.SET_NULL, null=True, blank=True)
    # One-way engine commitment for this concrete occurrence. This closes the
    # row to late scheduling/dedication mutation; it is not evidence of air.
    playback_claimed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # An existing occurrence can reopen. Keep its first claim immutable while recording the new admission.
    playback_reclaimed_at = models.DateTimeField(null=True, blank=True, editable=False)
    played_at = models.DateTimeField(null=True, blank=True)

    # Roadmap 2.27: which writer created this occurrence. Set once at
    # creation by the writers that can prove it; never derived from
    # position or category, and unchanged by reorder or a request Track
    # swap. NULL means unknown -- legacy rows, Play Now, admin-added rows and
    # any other writer -- and is never treated as generated programming.
    # Nullable (no database default) so code from before this migration can
    # keep inserting rows during an upgrade.
    ORIGIN_GENERATED_SCHEDULE = "generated_schedule"
    ORIGIN_GENERATED_FILL = "generated_fill"
    ORIGIN_LIVE_FILL = "live_fill"
    ORIGIN_OPERATOR_INSERTED = "operator_inserted"
    ORIGIN_ENGINE_INSERTED = "engine_inserted"
    # Roadmap 2.27 Phase C: a guarded hour-refill install. Never
    # generated_schedule, so it can never itself become an Eject cause.
    ORIGIN_REFILL_INSTALLED = "refill_installed"
    # [P0] 1.21: a new occurrence created by the single DST fall-back replay
    # (authorized by PlaylistLog.dst_replay_hour_start) -- a second physical
    # airing of approved scheduled programming. Not generated programming
    # (never an Hour Refill cause), not an urgent/operator insert.
    ORIGIN_DST_REPLAY = "dst_replay"
    ORIGIN_CHOICES = [
        (ORIGIN_GENERATED_SCHEDULE, "Generated schedule"),
        (ORIGIN_GENERATED_FILL, "Build-time fill"),
        (ORIGIN_LIVE_FILL, "Live fill"),
        (ORIGIN_OPERATOR_INSERTED, "Operator inserted"),
        (ORIGIN_ENGINE_INSERTED, "Engine inserted (urgent, native, dedication intro)"),
        (ORIGIN_REFILL_INSTALLED, "Hour-refill install (2.27)"),
        (ORIGIN_DST_REPLAY, "DST fall-back replay (1.21)"),
    ]
    origin = models.CharField(max_length=24, choices=ORIGIN_CHOICES, null=True, blank=True, editable=False)
    # 2.1-B Release B: the start minute of the PlaylistLog.segment_plan entry
    # whose build produced this row. NULL for rows no build segment produced
    # (live fill, inserts, legacy rows); scheduled recording attributes those
    # to the surrounding segment only when the log carries a segment plan.
    segment_minute = models.PositiveSmallIntegerField(null=True, blank=True, editable=False)
    # 2.27: what this row held before its FIRST live operator Swap, and that
    # track's effective airtime then. NULL = never swapped live. Hour Refill
    # measures every later Swap of the row against this, never against the
    # track just replaced. No foreign key: it outlives the track.
    swap_original_track_id = models.BigIntegerField(null=True, blank=True, editable=False)
    swap_original_airtime_seconds = models.FloatField(null=True, blank=True, editable=False)
    # 2.8-A: the new-music preference that this Track was drawn with for this row, and for which Track that was said. Written once, by
    # the builder; read through ``new_music_preference``. NULL: none, or not recorded (rows from before r0199, inserts, requests).
    NEW_MUSIC_CHOICES = [("weighted", "Weighted preference"), ("targeted", "Targeted exposure")]
    new_music_selection = models.CharField(max_length=10, choices=NEW_MUSIC_CHOICES, null=True, blank=True, editable=False)
    new_music_selection_track_id = models.BigIntegerField(null=True, blank=True, editable=False)

    @property
    def new_music_preference(self):
        """"targeted", "weighted" or "". Empty as soon as the row holds another Track, whoever put it there and however."""
        drawn = self.track_id is not None and self.new_music_selection_track_id == self.track_id
        return (self.new_music_selection or "") if drawn else ""

    def forget_new_music(self) -> list:
        """An operator or a listener chose the Track: also the one that had been drawn here is no longer a draw. The fields to save."""
        self.new_music_selection = self.new_music_selection_track_id = None
        return ["new_music_selection", "new_music_selection_track_id"]

    class Meta:
        ordering = ["playlist_log", "position"]
        unique_together = [("playlist_log", "position")]

    def __str__(self):
        return f"{self.playlist_log.date} #{self.position}: {self.track_title or self.track}"


# ---------------------------------------------------------------
# Site configuration (singleton models)
# ---------------------------------------------------------------

class AnalysisConfig(models.Model):
    """Singleton — audio analysis thresholds editable from admin."""
    next_start_threshold_db = models.FloatField(
        default=-26.0,
        verbose_name="Next Start threshold (dBFS)",
        help_text="Scan backward from end of track; last sample above this level sets the auto-mix trigger point.",
    )
    cue_in_threshold_db = models.FloatField(
        default=-45.0,
        verbose_name="Cue In threshold (dBFS)",
        help_text="Scan forward from start; first sample above this level sets the cue-in point.",
    )
    cue_in_min_seconds = models.FloatField(
        default=0.1,
        verbose_name="Cue In minimum (seconds)",
        help_text="Cue-in values smaller than this are treated as 0.",
    )
    cue_out_mode = models.CharField(
        max_length=10, default="off", choices=CUE_OUT_MODE_CHOICES,
        verbose_name="Automatic Cue Out",
        help_text="Whether D4-P analysis sets Cue Out where the final silence of a track begins. Digital silence only: the "
                   "tail holds no sound at all. Below threshold: every sample of the tail is at or below the Cue Out "
                   "threshold.",
    )
    cue_out_threshold_db = models.FloatField(
        default=-90.0, validators=CUE_OUT_THRESHOLD_VALIDATORS,
        verbose_name="Cue Out threshold (dBFS)",
        help_text="-110 to -60. Used only with Below threshold. Measured on sample peaks in either channel, not on the "
                   "RMS level the other two thresholds use.",
    )
    analysis_sample_rate = models.PositiveIntegerField(
        default=4410,
        verbose_name="Analysis sample rate (Hz)",
        help_text="Sample rate for the ffmpeg decode pass. Lower = faster but less precise.",
    )
    analysis_window_seconds = models.FloatField(
        default=0.05,
        verbose_name="RMS window (seconds)",
        help_text="Length of each RMS envelope window.",
    )
    waveform_points = models.PositiveIntegerField(
        default=1000,
        verbose_name="Waveform resolution",
        help_text="Number of data points in the UI waveform.",
    )
    waveform_left_color = models.CharField(
        max_length=7,
        default="#22c55e",
        verbose_name="Left channel color",
        help_text="Waveform color for the left channel (drawn above the zero line).",
    )
    waveform_right_color = models.CharField(
        max_length=7,
        default="#38bdf8",
        verbose_name="Right channel color",
        help_text="Waveform color for the right channel (drawn below the zero line).",
    )
    #: library.services.playout_end resolves the second of these two. "follow": the station's .env.
    track_analysis_backend = models.CharField(
        max_length=10, default="follow",
        choices=[("follow", "Follow legacy configuration (the station's .env file)"), ("d4p", "D4-P"),
                 ("legacy", "Legacy")],
        verbose_name="Track analysis backend",
        help_text="Not used since r0197: all audio is analyzed with D4-P. Kept for services that an update does not restart.",
    )
    cue_out_playout = models.CharField(
        max_length=10, default="follow",
        choices=[("follow", "Follow legacy configuration (the station's .env file)"), ("enabled", "Enabled"),
                 ("disabled", "Disabled")],
        verbose_name="Cue Out playout",
        help_text="Whether the audio engine ends a Track at its Cue Out instead of the end of its file. Applies to each "
                   "Track the engine loads after saving, without a restart; a Track already on a deck ends as planned.",
    )

    class Meta:
        verbose_name = "Analysis Configuration"
        verbose_name_plural = "Analysis Configuration"

    def __str__(self):
        return "Analysis Configuration"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _created = cls.objects.get_or_create(
            pk=1,
            defaults={
                "next_start_threshold_db": getattr(settings, "NEXT_START_THRESHOLD_DB", -26.0),
                "cue_in_threshold_db": getattr(settings, "CUE_IN_THRESHOLD_DB", -45.0),
                "cue_in_min_seconds": getattr(settings, "CUE_IN_MIN_SECONDS", 0.1),
                "analysis_sample_rate": getattr(settings, "ANALYSIS_SAMPLE_RATE", 4410),
                "analysis_window_seconds": getattr(settings, "ANALYSIS_WINDOW_SECONDS", 0.05),
                "waveform_points": getattr(settings, "ANALYSIS_WAVEFORM_POINTS", 1000),
            },
        )
        return obj


class RecencyConfig(models.Model):
    """Singleton — global recency avoidance defaults for the log builder."""
    artist_separation = models.FloatField(
        default=2.5,
        verbose_name="Artist separation (hours)",
        help_text="Default minimum hours before repeating the same artist. Can be overridden per category.",
    )
    title_separation = models.FloatField(
        default=8.0,
        verbose_name="Title separation (hours)",
        help_text="Default minimum hours before repeating the same title. Can be overridden per category.",
    )

    class Meta:
        verbose_name = "Recency Configuration"
        verbose_name_plural = "Recency Configuration"

    def __str__(self):
        return "Recency Configuration"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _created = cls.objects.get_or_create(
            pk=1,
            defaults={
                "artist_separation": 2.5,
                "title_separation": 8.0,
            },
        )
        return obj


class LogFillConfig(models.Model):
    """Singleton — how to top up a built log that falls short of a full
    hour (e.g. a playlist or rotation runs out early), so the engine never
    has to fall back to waiting/replaying at runtime."""
    STRATEGY_CHOICES = [
        ("repeat_last_category", "Repeat last category"),
        ("fixed_category", "Fixed category"),
    ]
    strategy = models.CharField(
        max_length=24, choices=STRATEGY_CHOICES, default="repeat_last_category",
        help_text="Which category to keep re-picking from when a log needs filling out.",
    )
    fallback_category = models.ForeignKey(
        "Category", null=True, blank=True, on_delete=models.SET_NULL,
        help_text="Used only when strategy is 'Fixed category'.",
    )

    class Meta:
        verbose_name = "Log Fill Configuration"
        verbose_name_plural = "Log Fill Configuration"

    def __str__(self):
        return "Log Fill Configuration"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _created = cls.objects.get_or_create(pk=1)
        return obj


class HourRefillPolicy(models.Model):
    """Singleton -- roadmap 2.27 hour-refill policy, separate from
    LogFillConfig so enabling causal refill can never change the accepted
    1.1 normal fill. Every flag defaults Off. `enabled` gates evidence
    capture and the Phase D runner; the two cause switches choose which
    causes are captured and may drive a refill; dry_run_only keeps the
    runner to advisory observation. Clearing dry_run_only needs migration
    0096 (which removes the Phase A check constraint, a reviewed manual
    migration) AND an effective arming: install_arming decides it here, or
    follows the legacy settings.HOUR_REFILL_INSTALL_ARMED. See
    docs/roadmap/2_27_PHASE_D_OPERATIONAL_CONTRACT.md and
    docs/roadmap/2_27_GENERAL_AVAILABILITY.md."""
    enabled = models.BooleanField(default=False)
    capture_request_substitution = models.BooleanField(default=False)
    capture_operator_eject = models.BooleanField(default=False)
    # r0121: a completed fade_and_start Start Next cut (its own switch; see
    # docs/roadmap/2_27_START_NEXT_CAUSALITY_EXTENSION.md).
    capture_start_next = models.BooleanField(default=False)
    # r0121: a committed automatic skip of missing media, and a whitelisted
    # media error before/after air (own switches; see
    # docs/roadmap/2_27_AUTOMATIC_FAILURE_CAUSALITY_EXTENSION.md).
    capture_automatic_skip = models.BooleanField(default=False)
    capture_media_failure = models.BooleanField(default=False)
    # An operator queue Swap that leaves the row shorter than its original track.
    capture_operator_swap = models.BooleanField(default=False)
    # A scheduled song that a crash or power loss interrupted and the restarted engine did not resume.
    capture_interrupted_playback = models.BooleanField(default=False)
    # An automatic skip because an operator holds the Track (HourRefillCause: automatic_skip, reason "media_hold").
    HOLD_CHOICES = [("follow", "Follow the Automatic skip cause"), ("on", "On"), ("off", "Off")]
    capture_media_hold = models.CharField(max_length=6, choices=HOLD_CHOICES, default="follow", null=True)   # empty: follow
    # library.services.hour_refill_arming.resolve_arming() is the only reader.
    INSTALL_ARMING_CHOICES = [
        ("legacy", "Follow legacy configuration (the station's .env file)"),
        ("allow", "Allow installation"),
        ("disallow", "Disallow installation"),
    ]
    install_arming = models.CharField(
        max_length=16, choices=INSTALL_ARMING_CHOICES, default="legacy", verbose_name="Installation",
        help_text="Whether refill tracks may be written to a log. Allow and Disallow take effect at once and "
                  "ignore the station's .env file. The master switch and Observation only still apply.",
    )
    dry_run_only = models.BooleanField(
        default=True, verbose_name="Observation only (dry run)",
        help_text="While checked, the hour-refill runner only reports advisory proposals and never "
                  "writes to a log.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Hour Refill Policy"
        verbose_name_plural = "Hour Refill Policy"

    def __str__(self):
        return "Hour Refill Policy"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def capture_flags(cls):
        """(request_substitution, operator_eject) capture switches. Read
        only -- never creates the row, so it is safe inside another
        transaction's locks. A missing row means everything Off."""
        row = (
            cls.objects.filter(pk=1)
            .values_list("enabled", "capture_request_substitution", "capture_operator_eject")
            .first()
        )
        if row is None or not row[0]:
            return False, False
        return bool(row[1]), bool(row[2])

    @classmethod
    def capture_switches(cls, *, include_automatic=False):
        """(request_substitution, operator_eject, start_next) capture
        switches, read like capture_flags(); with include_automatic also
        (automatic_skip, media_failure). On a database without a named
        column this raises; callers fail closed."""
        columns = ["enabled", "capture_request_substitution", "capture_operator_eject", "capture_start_next"]
        if include_automatic:
            columns += ["capture_automatic_skip", "capture_media_failure"]
        row = cls.objects.filter(pk=1).values_list(*columns).first()
        if row is None or not row[0]:
            return (False,) * (len(columns) - 1)
        return tuple(bool(v) for v in row[1:])

    @staticmethod
    def hold_enabled(choice, automatic_skip) -> bool:
        """Whether the On Hold cause is on. ``automatic_skip``: the Automatic skip switch, which it follows by default."""
        return choice == "on" or choice != "off" and bool(automatic_skip)

    @classmethod
    def captures_media_hold(cls):
        """Is the On Hold cause captured now? Read like capture_flags()."""
        row = cls.objects.filter(pk=1).values_list("enabled", "capture_media_hold", "capture_automatic_skip").first()
        return bool(row and row[0] and cls.hold_enabled(row[1], row[2]))

    @classmethod
    def captures_operator_swap(cls):
        """Is the operator Swap cause captured now? Read like capture_flags()."""
        row = cls.objects.filter(pk=1).values_list("enabled", "capture_operator_swap").first()
        return bool(row and row[0] and row[1])

    @classmethod
    def captures_interrupted_playback(cls):
        """Is the interrupted-playback cause captured now? Read like capture_flags()."""
        row = cls.objects.filter(pk=1).values_list("enabled", "capture_interrupted_playback").first()
        return bool(row and row[0] and row[1])


class HourRefillCause(models.Model):
    """Append-only evidence that one positively identified event shortened
    the planned airtime of one LogItem (roadmap 2.27 Phase A). Observed
    shortening of one occurrence, NOT a net hour deficit, and never a
    record of installed filler or aired content.

    Deliberately no foreign keys: every reference is an immutable scalar
    snapshot, so deleting a Track/LogItem/log/category never erases the
    cause, the insert takes no FOR KEY SHARE lock on referenced rows
    inside the request-swap transaction, and no deferred FK check can
    fail at COMMIT and roll back the swap it describes."""

    CAUSE_REQUEST_SUBSTITUTION = "request_substitution"
    CAUSE_OPERATOR_EJECT = "operator_eject"
    CAUSE_START_NEXT = "start_next"
    CAUSE_AUTOMATIC_SKIP = "automatic_skip"
    CAUSE_MEDIA_FAILURE = "media_failure"
    CAUSE_OPERATOR_SWAP = "operator_swap"
    CAUSE_INTERRUPTED_PLAYBACK = "interrupted_playback_recovery"
    CAUSE_CHOICES = [
        (CAUSE_REQUEST_SUBSTITUTION, "Shorter web-request substitution"),
        (CAUSE_OPERATOR_EJECT, "Completed operator Eject"),
        (CAUSE_START_NEXT, "Completed Start Next fade (r0121)"),
        (CAUSE_AUTOMATIC_SKIP, "Automatic skip: scheduled media missing (r0121)"),
        (CAUSE_MEDIA_FAILURE, "Media error ended a scheduled song (r0121)"),
        (CAUSE_OPERATOR_SWAP, "Operator Swap to a shorter song"),
        (CAUSE_INTERRUPTED_PLAYBACK, "Interrupted song not resumed after an engine restart"),
    ]
    PHASE_PRE_AIR = "pre_air"
    PHASE_POST_AIR = "post_air"
    STATE_RECORDED = "recorded"
    STATE_CHOICES = [
        (STATE_RECORDED, "Recorded (evidence only; nothing installed)"),
    ]

    source_key = models.CharField(max_length=160, unique=True)
    cause_type = models.CharField(max_length=32, choices=CAUSE_CHOICES)
    state = models.CharField(max_length=16, choices=STATE_CHOICES, default=STATE_RECORDED)
    occurred_at = models.DateTimeField()
    recorded_at = models.DateTimeField(auto_now_add=True)

    playlist_log_id_snapshot = models.BigIntegerField()
    log_date = models.DateField()
    log_hour = models.PositiveSmallIntegerField()
    log_item_id_snapshot = models.BigIntegerField()
    log_item_position = models.PositiveIntegerField()

    # The SCHEDULED LogItem.category, not the replacement Track's own category.
    scheduled_category_id_snapshot = models.BigIntegerField(null=True, blank=True)
    scheduled_category_code = models.CharField(max_length=64, blank=True, default="")
    scheduled_category_kind_code = models.CharField(max_length=64, blank=True, default="")

    original_track_id_snapshot = models.BigIntegerField(null=True, blank=True)
    original_track_title = models.CharField(max_length=255, blank=True, default="")
    original_track_artist = models.CharField(max_length=255, blank=True, default="")
    original_effective_airtime_seconds = models.FloatField()
    replacement_track_id_snapshot = models.BigIntegerField(null=True, blank=True)
    replacement_effective_airtime_seconds = models.FloatField(null=True, blank=True)
    observed_shortening_seconds = models.FloatField()

    # Internal id only -- never requester name, dedication or request text.
    song_request_id_snapshot = models.BigIntegerField(null=True, blank=True)

    # operator_eject evidence (live capture deferred past Phase A).
    engine_instance = models.CharField(max_length=64, blank=True, default="")
    deck_slot = models.CharField(max_length=1, blank=True, default="")
    deck_generation = models.BigIntegerField(null=True, blank=True)
    eject_position_seconds = models.FloatField(null=True, blank=True)

    # start_next evidence (r0121): the engine's accepted request id (server
    # derived, no user data) and the source position at the completed cut.
    start_next_request_id = models.CharField(max_length=64, blank=True, default="")
    start_next_position_seconds = models.FloatField(null=True, blank=True)

    # automatic_skip / media_failure evidence (r0121). failure_reason is an
    # internal code (e.g. "file_missing", "stream_decode"), never a path.
    # interrupted_playback_recovery uses the same three columns.
    failure_phase = models.CharField(max_length=16, blank=True, default="")
    failure_reason = models.CharField(max_length=32, blank=True, default="")
    failure_position_seconds = models.FloatField(null=True, blank=True)

    # operator_swap evidence: a random id the server gives each committed
    # Swap. Nullable, so an engine from before this column can still insert.
    queue_swap_id = models.CharField(max_length=32, null=True, blank=True)

    class Meta:
        ordering = ["occurred_at", "id"]
        indexes = [
            models.Index(fields=["playlist_log_id_snapshot", "occurred_at", "id"],
                         name="hour_refill_cause_log_order"),
            models.Index(fields=["log_date", "log_hour"], name="hour_refill_cause_hour"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(observed_shortening_seconds__gt=0),
                name="hour_refill_cause_positive_shortening",
            ),
            models.CheckConstraint(
                condition=models.Q(state="recorded"),
                name="hour_refill_cause_phase_a_state",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(cause_type="request_substitution")
                    | models.Q(
                        song_request_id_snapshot__isnull=False,
                        original_track_id_snapshot__isnull=False,
                        replacement_track_id_snapshot__isnull=False,
                        replacement_effective_airtime_seconds__isnull=False,
                    )
                ),
                name="hour_refill_cause_request_fields",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(cause_type="operator_eject")
                    | (
                        models.Q(deck_generation__isnull=False, eject_position_seconds__isnull=False)
                        & ~models.Q(engine_instance="")
                        & ~models.Q(deck_slot="")
                    )
                ),
                name="hour_refill_cause_eject_fields",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(cause_type="start_next")
                    | (
                        models.Q(
                            deck_generation__isnull=False,
                            start_next_position_seconds__isnull=False,
                            original_track_id_snapshot__isnull=False,
                        )
                        & ~models.Q(engine_instance="")
                        & ~models.Q(deck_slot="")
                        & ~models.Q(start_next_request_id="")
                    )
                ),
                name="hour_refill_cause_start_next_fields",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(cause_type="automatic_skip")
                    | (
                        models.Q(original_track_id_snapshot__isnull=False, failure_phase="pre_air")
                        & ~models.Q(failure_reason="")
                    )
                ),
                name="hour_refill_cause_automatic_skip_fields",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(cause_type="media_failure")
                    | (
                        models.Q(original_track_id_snapshot__isnull=False, deck_generation__isnull=False,
                                 failure_phase__in=["pre_air", "post_air"])
                        & ~models.Q(engine_instance="")
                        & ~models.Q(deck_slot="")
                        & ~models.Q(failure_reason="")
                        & (~models.Q(failure_phase="post_air")
                           | models.Q(failure_position_seconds__isnull=False))
                    )
                ),
                name="hour_refill_cause_media_failure_fields",
            ),
            models.CheckConstraint(
                condition=models.Q(cause_type__in=["request_substitution", "operator_eject", "start_next",
                                                   "automatic_skip", "media_failure", "operator_swap",
                                                   "interrupted_playback_recovery"]),
                name="hour_refill_cause_known_type",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(cause_type="operator_swap")
                    | (
                        models.Q(
                            queue_swap_id__isnull=False,
                            original_track_id_snapshot__isnull=False,
                            replacement_track_id_snapshot__isnull=False,
                            replacement_effective_airtime_seconds__isnull=False,
                        )
                        & ~models.Q(queue_swap_id="")
                    )
                ),
                name="hour_refill_cause_operator_swap_fields",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(cause_type="interrupted_playback_recovery")
                    | (
                        models.Q(original_track_id_snapshot__isnull=False, failure_phase="post_air",
                                 failure_position_seconds__isnull=False)
                        & ~models.Q(failure_reason="")
                    )
                ),
                name="hour_refill_cause_interrupted_fields",
            ),
        ]

    def __str__(self):
        return f"{self.cause_type} li={self.log_item_id_snapshot} -{self.observed_shortening_seconds:.1f}s"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("HourRefillCause is append-only evidence; rows are never updated")
        super().save(*args, **kwargs)


class HourRefillInstall(models.Model):
    """Append-only ledger of committed roadmap 2.27 Phase C installs. Its
    unique install_key (log + canonical qualified cause set) is what stops
    a retry, a concurrent worker or a restart from installing the same
    refill twice. Like HourRefillCause it has no foreign keys. The LogItem
    rows remain the playback authority; a ledger row means committed, never
    aired. No listener data."""

    STATE_COMMITTED = "committed"
    STATE_CHOICES = [(STATE_COMMITTED, "Committed (rows written; not proof of air)")]
    PLACEMENT_TAIL_APPEND = "tail_append"
    PLACEMENT_INSERT_BEFORE = "insert_before"
    PLACEMENT_CHOICES = [
        (PLACEMENT_TAIL_APPEND, "Tail append after the final music row"),
        (PLACEMENT_INSERT_BEFORE, "Insert before the protected closing block"),
    ]

    install_key = models.CharField(max_length=128, unique=True)
    state = models.CharField(max_length=16, choices=STATE_CHOICES, default=STATE_COMMITTED)
    committed_at = models.DateTimeField(auto_now_add=True)
    playlist_log_id_snapshot = models.BigIntegerField()
    log_date = models.DateField()
    log_hour = models.PositiveSmallIntegerField()
    cause_ids = models.JSONField(default=list)
    placement_mode = models.CharField(max_length=16, choices=PLACEMENT_CHOICES)
    anchor_log_item_id = models.BigIntegerField(null=True, blank=True)
    installed_log_item_ids = models.JSONField(default=list)
    track_ids = models.JSONField(default=list)
    net_before_seconds = models.FloatField()
    residual_after_seconds = models.FloatField()
    safety_budget_seconds = models.FloatField()
    engine_instance = models.CharField(max_length=64, blank=True, default="")
    snapshot_digest = models.CharField(max_length=64)

    class Meta:
        ordering = ["committed_at", "id"]
        indexes = [models.Index(fields=["playlist_log_id_snapshot"], name="hour_refill_install_log")]
        constraints = [
            models.CheckConstraint(condition=models.Q(state="committed"), name="hour_refill_install_state"),
            models.CheckConstraint(
                condition=models.Q(placement_mode__in=["tail_append", "insert_before"]),
                name="hour_refill_install_placement",
            ),
            models.CheckConstraint(condition=models.Q(safety_budget_seconds__gt=0),
                                   name="hour_refill_install_positive_budget"),
        ]

    def __str__(self):
        return f"{self.install_key} ({self.placement_mode})"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("HourRefillInstall is an append-only ledger; rows are never updated")
        super().save(*args, **kwargs)


class UploadConfig(models.Model):
    """Singleton — limits for the drag-and-drop track upload page
    (library/import/). Default (100) matches the real-world limit that
    was already in effect before this field existed (nginx's
    client_max_body_size), so nothing silently changes for existing
    installs until someone deliberately raises it."""
    max_batch_size_mb = models.PositiveIntegerField(
        default=100,
        verbose_name="Max batch size (MB)",
        help_text="Maximum combined size of all files in one upload action "
                   "(all files dragged/selected together count as one "
                   "batch, not per individual track). Enforced by the app "
                   "itself on top of nginx's own hard ceiling "
                   "(client_max_body_size, set in "
                   "/etc/nginx/sites-available/isadoraair) -- raising this "
                   "above that nginx value has no effect, since nginx "
                   "rejects the request before Django ever sees it.",
    )
    hidden_track_detection = models.BooleanField(
        default=True,
        verbose_name="Detect hidden tracks in new imports",
        help_text="After a newly imported Track has been analyzed, look in its analysis for a long quiet gap followed by "
                  "more audio, and list it in Reports > Media Upload History. It is a note for the operator only: nothing "
                  "is held, rejected or changed. Applies to Tracks analyzed after saving.",
    )

    class Meta:
        verbose_name = "Upload Configuration"
        verbose_name_plural = "Upload Configuration"

    def __str__(self):
        return "Upload Configuration"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _created = cls.objects.get_or_create(pk=1, defaults={"max_batch_size_mb": 100})
        return obj


_HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_FUNC_COLOR = re.compile(
    r"^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*(?:,\s*(\d*\.?\d+)\s*)?\)$")


def validate_css_color(value):
    """The colour syntax the admin colour widget (RGBAColorWidget) can read back
    exactly: #rgb, #rgba, #rrggbb, #rrggbbaa, rgb(r, g, b) and rgba(r, g, b, a),
    with channels 0-255 and alpha 0-1. Deliberately not every CSS colour
    expression: whatever is accepted here must round-trip through the widget."""
    value = (value or "").strip()
    if _HEX_COLOR.match(value):
        return
    match = _FUNC_COLOR.match(value)
    if match:
        channels = [int(match.group(i)) for i in (1, 2, 3)]
        alpha = float(match.group(4)) if match.group(4) is not None else 1.0
        if all(0 <= c <= 255 for c in channels) and 0.0 <= alpha <= 1.0:
            return
    raise ValidationError(
        "Enter #rgb, #rgba, #rrggbb, #rrggbbaa, rgb(r, g, b) or rgba(r, g, b, a) "
        "(channels 0-255, alpha 0-1).")


class UITheme(models.Model):
    """Singleton — site-wide color palette and nav bar sizing, editable in admin."""
    bg_dark = models.CharField(max_length=50, default="#0f172a", help_text="Any CSS color value (hex, rgb, rgba).")
    bg_darker = models.CharField(max_length=50, default="#0b1120", help_text="Any CSS color value (hex, rgb, rgba).")
    panel_bg = models.CharField(max_length=50, default="rgba(15, 23, 42, 0.95)", help_text="Any CSS color value (hex, rgb, rgba).")
    accent = models.CharField(max_length=50, default="#22c55e", help_text="Any CSS color value (hex, rgb, rgba).")
    accent_soft = models.CharField(max_length=50, default="#4ade80", help_text="Any CSS color value (hex, rgb, rgba).")
    text_main = models.CharField(max_length=50, default="#f9fafb", help_text="Any CSS color value (hex, rgb, rgba).")
    text_muted = models.CharField(max_length=50, default="#9ca3af", help_text="Any CSS color value (hex, rgb, rgba).")
    danger = models.CharField(max_length=50, default="#f97373", help_text="Any CSS color value (hex, rgb, rgba).")
    border_subtle = models.CharField(max_length=50, default="rgba(148, 163, 184, 0.25)", help_text="Any CSS color value (hex, rgb, rgba).")

    nav_clock_font_size = models.CharField(max_length=20, default="1.25rem", help_text="Any CSS font-size value, e.g. 1.25rem.")
    nav_clock_font_weight = models.CharField(max_length=10, default="700", help_text="Any CSS font-weight value, e.g. 400, 600, 700.")
    nav_clock_color = models.CharField(max_length=50, default="rgba(249, 250, 251, 0.85)", help_text="Any CSS color value (hex, rgb, rgba).")

    logo = models.ImageField(
        upload_to="ui_theme/", blank=True, null=True,
        help_text="Product logo used in the Django Administration header. Leave "
                   "blank to use the bundled IsadoraAir logo.",
    )
    station_logo = models.ImageField(
        upload_to="ui_theme/", blank=True, null=True,
        help_text="Station-facing logo used on ordinary IsadoraAir pages and "
                   "login/welcome screens. Leave blank to use the bundled "
                   "IsadoraAir logo.",
    )

    # --- Deck overlay (text sitting on top of album art) ---
    deck_text_shadow_color = models.CharField(
        max_length=50, default="rgba(0, 0, 0, 0.6)",
        help_text="Drop shadow behind deck title/artist/pills/etc. so text stays readable over lighter album art.",
    )
    deck_startsat_color = models.CharField(
        max_length=50, default="#3b82f6", help_text="Any CSS color value (hex, rgb, rgba).",
    )
    deck_pill_text_color = models.CharField(
        max_length=50, default="#9ca3af", help_text="Any CSS color value (hex, rgb, rgba).",
    )

    default_album_art = models.ImageField(
        upload_to="ui_theme/", blank=True, null=True,
        help_text="Shown on a deck when no album art is found anywhere in the lookup chain "
                   "(embedded/station-hosted/Deezer/iTunes). Leave blank to show no art at all.",
    )
    hosted_album_art_base_url = models.URLField(
        blank=True,
        validators=[URLValidator(schemes=["http", "https"])],
        verbose_name="Hosted Album Art Base URL",
        help_text="Optional base URL for station-hosted album artwork (e.g. your own "
                   "mixshows/segments that public catalogs wouldn't have). IsadoraAir "
                   "looks for {artist-slug}.png at this location -- checked for every "
                   "track, music or not -- before Deezer/iTunes. Trailing slash optional; "
                   "a path prefix (e.g. https://example.org/isadora/art/) is preserved. "
                   "Leave blank to disable hosted-art lookup entirely. Changing this value "
                   "invalidates cached hosted-art results so the next lookup uses the new "
                   "URL; no restart required.",
    )

    # --- Deck transport buttons (eject/play/pause) ---
    deck_transport_disabled_opacity = models.FloatField(
        default=0.3,
        help_text="Opacity of the eject/play/pause buttons on a deck panel while "
                   "disabled (e.g. Deck B before it's live). 0 = invisible, 1 = "
                   "fully opaque, same as enabled. Icon color itself follows "
                   "text_main (and accent on hover) above, not this field.",
    )

    # --- Console / Remote DJ log display ---
    show_played_items = models.BooleanField(
        default=False,
        help_text="Off: the Coming Up table drops items as they air. On: the "
                   "Console and Remote DJ keep this hour's already-aired items "
                   "(darker) and outline the item on air, above the upcoming "
                   "items. Display only -- it never changes what plays or what "
                   "can be reordered. Takes effect when the page is reloaded.",
    )

    played_item_darkening = models.FloatField(
        default=0.55,
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
        help_text="How dark already-aired rows are when Show played items is on: a black "
                   "overlay of this opacity over each row's own category colour. 0% leaves "
                   "the category colour untouched, 100% makes the row black. Takes effect "
                   "when the page is reloaded.",
    )
    current_item_outline_color = models.CharField(
        max_length=50, default="rgba(255, 255, 255, 1.00)",
        validators=[validate_css_color],
        help_text="Outline drawn around the row(s) actually on air when Show played items "
                   "is on (default opaque white). Colour and opacity.",
    )

    class Meta:
        verbose_name = "UI Theme"
        verbose_name_plural = "UI Theme"

    def __str__(self):
        return "UI Theme"

    def save(self, *args, **kwargs):
        self.pk = 1
        # Cache invalidation for hosted album art: a Track's cached
        # art_url/art_source is only ever correct for the hosted
        # config that was active at resolution time. If an admin edit
        # is about to change (or clear) hosted_album_art_base_url,
        # every Track whose cached result depended on the OLD config
        # must be given a chance to re-resolve against whatever's
        # configured now -- see HOSTED_ART_INVALIDATION_SOURCES above
        # for exactly which art_source values that includes and why
        # "none" is deliberately part of that set, not just "oakgrove"/
        # "hosted" themselves. Reads the DB's current value first
        # (never `self`'s pre-save state, which could already reflect
        # an in-memory-only change from an earlier failed attempt) so
        # this only fires on an ACTUAL persisted change -- not on
        # ordinary `UITheme.load()` reads, which never reach this
        # method at all once the singleton row exists (see `load()`
        # below), and not on a save that leaves this field untouched
        # (e.g. an edit to an unrelated color field). get_or_create's
        # very first row creation has no "previous" row to compare
        # against, so it correctly never invalidates anything on
        # initial creation either.
        previous_hosted_url = (
            UITheme.objects.filter(pk=1)
            .values_list("hosted_album_art_base_url", flat=True)
            .first()
        )
        with transaction.atomic():
            super().save(*args, **kwargs)
            if previous_hosted_url is not None and previous_hosted_url != self.hosted_album_art_base_url:
                # Track is defined earlier in this same module -- a
                # plain module-level reference, no import needed.
                Track.objects.filter(art_source__in=HOSTED_ART_INVALIDATION_SOURCES).update(
                    art_url="", art_source="", art_checked_at=None,
                )

    @classmethod
    def load(cls):
        obj, _created = cls.objects.get_or_create(pk=1)
        return obj


def _timezone_choices():
    """All IANA timezones the running Python knows about, alphabetized.
    Called lazily (not at import time) so a system with a corrupted
    tzdata install still lets the migration path run to the point of
    a diagnostic error instead of failing at model definition.
    Wrapped defensively -- `available_timezones()` requires a working
    IANA database. On the vanishingly unlikely event that fails, we
    fall back to a small canonical shortlist that at least covers the
    US market this project targets by default."""
    try:
        from zoneinfo import available_timezones
        return sorted((tz, tz) for tz in available_timezones())
    except Exception:
        return [
            ("America/Chicago", "America/Chicago"),
            ("America/New_York", "America/New_York"),
            ("America/Denver", "America/Denver"),
            ("America/Los_Angeles", "America/Los_Angeles"),
            ("America/Anchorage", "America/Anchorage"),
            ("Pacific/Honolulu", "Pacific/Honolulu"),
            ("UTC", "UTC"),
        ]


class StationTimeConfig(models.Model):
    """Singleton -- the station's operating timezone, displayed in every
    UI surface regardless of the viewing device's local timezone. Live-
    caught 2026 on a Mountain Time vacation: the operator's phone-side
    time rendering (schedule current-hour highlight, dashboard clocks)
    disagreed with what was actually playing back at the studio.

    The commit that first fixed this read Django's settings.TIME_ZONE
    directly (compile-time; requires a code edit + gunicorn restart).
    Moving the source of truth to this admin-editable singleton means
    a fresh deploy in any timezone just picks it from the dropdown --
    no code touch, no restart.

    Implementation note: Django's settings.TIME_ZONE is baked at process
    startup and can't be swapped at runtime. What CAN be swapped is the
    ACTIVE timezone (django.utils.timezone.activate), the officially-
    supported per-request timezone control mechanism Django exposes.
    library.middleware.StationTimeActivateMiddleware activates this
    singleton's value at the start of every request; all
    django.utils.timezone calls, template date/time filters, and
    admin datetime renders respect that automatically. Stored
    timestamps stay UTC (USE_TZ=True default); only display shifts.

    If this row doesn't exist yet on a very fresh install (before the
    seed migration runs), load() falls back to settings.TIME_ZONE
    itself -- never a broken state."""
    timezone = models.CharField(
        max_length=64,
        choices=_timezone_choices,
        default="America/Chicago",
        verbose_name="Station timezone",
        help_text="The station's operating timezone. Every UI clock, "
                   "the /schedule/ current-hour highlight, Coming Up "
                   "queue ETAs, and event timestamps render in this "
                   "zone regardless of the viewing device's local "
                   "timezone. Applied at request time via "
                   "django.utils.timezone.activate; stored DB timestamps "
                   "stay UTC and are unchanged by edits here.",
    )

    class Meta:
        verbose_name = "Station Time"
        verbose_name_plural = "Station Time"

    def __str__(self):
        return f"Station Time ({self.timezone})"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        from django.conf import settings
        obj, _created = cls.objects.get_or_create(
            pk=1, defaults={"timezone": getattr(settings, "TIME_ZONE", "UTC")},
        )
        return obj


class GroupAccess(models.Model):
    """Per-group access rules for the site's URL surface. Middleware
    (library.middleware.GroupBasedAccessMiddleware) reads this table
    and unions the entries for every recognized group a user belongs
    to; any request path in the union is permitted. Staff/superuser
    bypass this table entirely.

    Designed to be admin-editable (inline on the standard auth.Group
    admin page) so a fresh deployment can wire up its own group
    scheme without touching code -- names, allowed paths, landing
    pages are all data. Default configurations for `remote_dj` and
    `Contributor` ship as a data migration.

    Three parallel path-list fields (one URL per line):
      allowed_prefixes -- request.path.startswith(one_of_these)
      allowed_exact    -- request.path == one_of_these literally
      allowed_regex    -- re.match(one_of_these, request.path)

    A group's total allowed set is the union across all three lists.
    Leave any field blank if not needed.
    """
    group = models.OneToOneField(
        "auth.Group", on_delete=models.CASCADE, related_name="access",
        help_text="The Django auth Group this access set applies to.",
    )
    allowed_prefixes = models.TextField(
        blank=True,
        help_text="One path prefix per line. A request whose path startswith any listed prefix is allowed. Example lines: /library/  /api/tracks/",
    )
    allowed_exact = models.TextField(
        blank=True,
        help_text="One exact path per line. The request path must equal the listed value literally (no startswith). Example lines: /api/tracks/  /api/engine/queue/insert/",
    )
    allowed_regex = models.TextField(
        blank=True,
        help_text="One Python regex per line, matched via re.match against the request path. For parameterized URLs a plain prefix or exact match can't cover. Example: ^/api/playlists/\\d+/play-now/$",
    )
    landing_url = models.CharField(
        max_length=200, blank=True,
        help_text="Where members of this group are redirected on '/' or on a denied page (page-shaped requests only; APIs still 403). Raw URL path, e.g. '/library/'. Blank = redirect to /welcome/.",
    )
    priority = models.IntegerField(
        default=100,
        help_text="Lower number wins when a user in multiple groups needs a landing page. Ties broken by group name (alphabetical).",
    )

    class Meta:
        verbose_name = "Group Access"
        verbose_name_plural = "Group Access"
        ordering = ["priority", "group__name"]

    def __str__(self):
        return f"Access for {self.group.name}"

    @staticmethod
    def _lines(text):
        return tuple(ln.strip() for ln in (text or "").splitlines() if ln.strip())

    def prefix_list(self):
        return self._lines(self.allowed_prefixes)

    def exact_set(self):
        return frozenset(self._lines(self.allowed_exact))

    def regex_list(self):
        import re
        return tuple(re.compile(p) for p in self._lines(self.allowed_regex))


class NavMenuItem(models.Model):
    """A row in the site nav bar (templates/base.html), admin-editable --
    not a singleton itself (there are many rows), but grouped into the
    admin's Config section same as the singletons above. Supports exactly
    one level of nesting (parent -> children, i.e. a single dropdown
    level) -- deeper nesting isn't worth the added template/CSS complexity
    for a site nav this size.

    Exactly one of url_name/custom_url should be set for a clickable item;
    both blank is valid too (a parent with children but no link of its
    own, rendered as a non-clickable dropdown label)."""
    label = models.CharField(max_length=100)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.CASCADE, related_name="children",
        limit_choices_to={"parent__isnull": True},
        help_text="Leave blank for a top-level item. Only one level of nesting is supported.",
    )
    url_name = models.CharField(
        max_length=100, blank=True,
        help_text="A Django URL name, e.g. 'library:schedule' or 'monitoring:dashboard' -- "
                   "resolved fresh on every render, so it stays correct even if the "
                   "underlying URL path changes. Leave blank if using Custom URL instead.",
    )
    custom_url = models.CharField(
        max_length=500, blank=True,
        help_text="A raw URL (internal path or external site) for links not backed by a "
                   "Django URL name. Leave blank if using URL Name instead.",
    )
    extra_active_view_names = models.CharField(
        max_length=500, blank=True,
        help_text="Comma-separated Django view names (e.g. "
                   "'library:library-import,library:track-detail') that should ALSO "
                   "highlight this item as active, beyond its own URL Name -- for a nav "
                   "item that's the entry point to a whole section with sub-pages of "
                   "their own.",
    )
    sort_order = models.PositiveIntegerField(default=0)
    enabled = models.BooleanField(default=True, help_text="Uncheck to hide without deleting.")
    open_in_new_tab = models.BooleanField(default=False)

    class Meta:
        ordering = ["sort_order"]
        verbose_name = "Nav Menu Item"
        verbose_name_plural = "Nav Menu"

    def __str__(self):
        return self.label

    def clean(self):
        if self.url_name and self.custom_url:
            raise ValidationError("Set either URL Name or Custom URL, not both.")
        if self.parent_id and self.parent.parent_id:
            raise ValidationError("Nav items support only one level of nesting -- "
                                   "this item's chosen parent is itself a child.")
        if self.url_name:
            from django.urls import NoReverseMatch, reverse
            try:
                reverse(self.url_name)
            except NoReverseMatch as exc:
                raise ValidationError({"url_name": f"Doesn't resolve: {exc}"})

    @property
    def resolved_url(self):
        if self.url_name:
            from django.urls import reverse
            return reverse(self.url_name)
        return self.custom_url or None


class RemoteDJConfig(models.Model):
    """Singleton -- master switch and WebRTC tunables for Remote DJ over
    WebRTC. Off by
    default -- "land the code, don't flip it live," same pattern as
    OGRemoteConfig.enabled. Landing this while disabled means engine.py's
    pipeline topology is byte-for-byte unchanged from today (no new tee,
    no new pads) until this is deliberately turned on."""
    enabled = models.BooleanField(
        default=False,
        help_text="Master switch. While off, the engine's pipeline is "
                   "completely unchanged (no remote-DJ tee or pads exist "
                   "at all) and the signaling server isn't started.",
    )
    stun_server = models.CharField(
        max_length=200, default="stun://stun.l.google.com:19302",
        help_text="Public STUN server for ICE. Sufficient unless both ends "
                   "are behind symmetric NAT -- a TURN relay (coturn) is "
                   "deliberately not set up ahead of a real need for one.",
    )
    ice_udp_min_port = models.PositiveIntegerField(
        default=40000,
        help_text="Pinned to a small explicit range (rather than the wide "
                   "ephemeral default) so router UDP forwarding has a known, "
                   "small target.",
    )
    ice_udp_max_port = models.PositiveIntegerField(default=40010)
    reconnect_grace_seconds = models.PositiveIntegerField(
        default=10,
        help_text="P1 1.5 Pass B1 -- how long an established Remote DJ "
                   "session may stay in a muted 'Reconnecting' state after "
                   "a recoverable transport loss (WebRTC PeerConnectionState "
                   "DISCONNECTED) before the engine finalizes it and "
                   "releases the slot, instead of waiting for GStreamer/"
                   "libnice's own much longer native ICE failure timeout "
                   "(observed ~49s in production field evidence). Read "
                   "fresh every time a transient disconnect starts a new "
                   "recovery-grace timer -- applies immediately, no engine "
                   "restart or new session required. Bounded to 3-30 "
                   "seconds.",
    )
    auto_reconnect_enabled = models.BooleanField(
        "Enable automatic Remote DJ reconnect",
        default=False,
        help_text="Roadmap 2.17 Package B -- separate from the temporary "
                   "same-session recovery above: when a connected Remote DJ "
                   "session has definitively ENDED through a connection loss "
                   "(not a Disconnect, Kick, revocation, engine shutdown or "
                   "Emergency Mute), the DJ's browser may start a brand-new "
                   "session on its own -- a new sign-in token, new connection "
                   "and new microphone setup, with the Remote Mic Off -- up to "
                   "3 attempts, with a Cancel button. Off: a lost session stays "
                   "disconnected until the DJ presses Connect (unchanged "
                   "behaviour). When disabled, prevents subsequent automatic "
                   "reconnect attempts at their next policy decision. It does "
                   "not necessarily cancel a connection attempt already "
                   "negotiating. Requires Remote DJ itself (Master switch) to "
                   "be on.",
    )

    class Meta:
        verbose_name = "Remote DJ Configuration"
        verbose_name_plural = "Remote DJ Configuration"

    def __str__(self):
        return "Remote DJ Configuration"

    def clean(self):
        if not 3 <= self.reconnect_grace_seconds <= 30:
            raise ValidationError(
                {"reconnect_grace_seconds": "Must be between 3 and 30 seconds."}
            )

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _created = cls.objects.get_or_create(pk=1)
        return obj


class EmailLog(models.Model):
    """One row per outgoing email, written by
    library.email_backend.LoggingSMTPBackend regardless of call site
    (password resets, monitoring alerts, anything using Django's normal
    mail API) -- there was previously no way to see what an email
    actually contained after it was sent, which directly caused a real
    incident: an admin-triggered password-reset invite went out with a
    broken link (built from the wrong Host header) and nobody could
    tell without re-deriving it by hand. Now every send is visible,
    read-only, in the admin."""
    to = models.CharField(max_length=500, help_text="Comma-separated if more than one recipient.")
    from_email = models.CharField(max_length=255, blank=True)
    subject = models.CharField(max_length=500, blank=True)
    body = models.TextField(blank=True)
    success = models.BooleanField(default=True)
    error = models.TextField(blank=True)
    # Indexed because both the default ordering below AND the retention
    # prune query filter on it -- as this table grows, the index keeps
    # both cheap without needing to revisit anything.
    sent_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-sent_at"]
        verbose_name = "Email Log"
        verbose_name_plural = "Email Log"

    def __str__(self):
        return f"{self.sent_at:%Y-%m-%d %H:%M} -> {self.to}: {self.subject}"


class CDRipJob(models.Model):
    """One CD-rip attempt. Only one is ever active at a time (there's
    one drive), but we keep completed rows around for at least a bit
    so the operator can see what came off recent discs. Progress is
    written by the detached `cd_rip_run` management command; the
    /api/cd/rip-status/ endpoint reads directly from this row."""
    STATE_CHOICES = [
        ("pending", "Pending"),
        ("running", "Running"),
        ("done", "Done"),
        ("error", "Error"),
        ("cancelled", "Cancelled"),
    ]
    state = models.CharField(max_length=12, choices=STATE_CHOICES, default="pending")
    disc_id = models.CharField(max_length=64, blank=True)
    mb_release_id = models.CharField(max_length=64, blank=True)
    device = models.CharField(max_length=64, default="/dev/sr0")
    category = models.ForeignKey(
        Category, on_delete=models.PROTECT, related_name="+",
        help_text="Category all ripped tracks land under.",
    )
    # Operator-edited album/track metadata frozen at rip-start; the
    # detached child reads this to tag each output FLAC and to build
    # per-track Artist/Album/etc rows. Shape matches the detect
    # endpoint's response.
    album_meta = models.JSONField(default=dict, blank=True)
    staging_dir = models.CharField(max_length=512, blank=True)
    whipper_pid = models.IntegerField(null=True, blank=True)
    progress_current_track = models.PositiveIntegerField(default=0)
    progress_total_tracks = models.PositiveIntegerField(default=0)
    status_message = models.CharField(max_length=500, blank=True)
    error_message = models.TextField(blank=True)
    # Track ids the rip landed successfully -- lets the UI link
    # straight to /track/<pk>/ pages for review.
    created_track_ids = models.JSONField(default=list, blank=True)
    accurate_rip_matches = models.JSONField(
        default=list, blank=True,
        help_text="Per-track AccurateRip check outcome, in track order: "
                  "'match', 'nomatch', 'notfound', or '' for tracks that "
                  "hadn't completed yet.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "CD Rip Job"
        verbose_name_plural = "CD Rip Jobs"

    def __str__(self):
        return f"CDRipJob #{self.id} ({self.state}) {self.disc_id[:12]}"


class CDRipConfig(models.Model):
    """Singleton -- CD drive characteristics and rip pipeline knobs.
    Runtime-editable in admin, so operators can dial in a new drive's
    offset without redeploying. Migration seeds it with the default
    for the current install (hp PLDS DVDRW DU8AESH, offset +6)."""
    device = models.CharField(
        max_length=64, default="/dev/sr0",
        help_text="Path to the CD drive device node (usually /dev/sr0).",
    )
    drive_read_offset = models.IntegerField(
        default=6,
        help_text="AccurateRip drive read offset in samples for THIS "
                  "drive model. Look up your drive at "
                  "accuraterip.com/driveoffsets.htm. Wrong offset means "
                  "the audio bytes are shifted vs community reference "
                  "rips, so every track gets 'AR nomatch' -- the audio "
                  "still plays fine, but the byte-identical verification "
                  "won't pass. Default (+6) is correct for the hp PLDS "
                  "DVDRW DU8AESH shipped with this box.",
    )
    require_accurate_rip = models.BooleanField(
        default=False,
        help_text="If checked, tracks that don't verify against "
                  "AccurateRip are rejected outright. If unchecked (the "
                  "default), non-verifying tracks are still imported "
                  "with a warning badge -- appropriate since many CD-Rs "
                  "and older pressings aren't in the AccurateRip "
                  "database and their rips are still perfectly usable.",
    )
    staging_root = models.CharField(
        max_length=512, default="/srv/isadoraair/rip_staging",
        help_text="Scratch directory for in-progress rips before the "
                  "post-processor moves them into the library. Must be "
                  "writable by the gunicorn service user.",
    )

    class Meta:
        verbose_name = "CD Rip Configuration"
        verbose_name_plural = "CD Rip Configuration"

    def __str__(self):
        return "CD Rip Configuration"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _created = cls.objects.get_or_create(pk=1)
        return obj


class PlayEvent(models.Model):
    """Append-only ledger of every track that actually hit the mixer.
    Written by the playback engine when a fresh LogItem's first real
    post-primer buffer crosses the deck output boundary (started_at +
    all snapshot fields set). Phase C child segments accumulate confirmed
    buffer duration across generation replacement and only terminal logical
    occurrence close sets ended_at. Distinct from LogItem.played_at
    because retention differs -- programming logs (PlaylistLog /
    LogItem) may be pruned to save space, but play evidence must be
    retained for statutory-license reporting audits (SoundExchange
    NCE etc), typically for the greater of the statute of
    limitations and the licensor's own retention requirement.

    Snapshot fields (track_title, track_artist, album_title,
    record_label, isrc, category_kind) are captured at write time and
    never mutated by application code -- so a later admin rename, a
    Track deletion, or a CategoryKind edit cannot corrupt historical
    rows. `track` FK is SET_NULL for audit-lookup convenience only;
    the snapshot fields are the load-bearing reporting data.

    Not admin-editable (see PlayEventAdmin has_add/change/delete_perm
    overrides) -- read-only from the outside.

    The 30-second SoundExchange threshold is applied at REPORT time
    (query filter on confirmed duration_played_seconds), not at write time --
    that way short-cut plays still exist as evidence for the
    operator's own bookkeeping and only get excluded from the PRO
    export."""

    SOURCE_CHOICES = [
        ("scheduled", "Scheduled"),
        ("insert", "Manual insert / remote-DJ"),
        ("playlist_play_now", "Playlist Play Now"),
    ]

    DURATION_EVIDENCE_CHOICES = [
        ("legacy", "Legacy / pre-segment semantics"),
        ("active", "Active, complete evidence so far"),
        ("complete", "Terminal, complete evidence"),
        ("interrupted", "Contains an uncertain interruption tail"),
    ]

    track = models.ForeignKey(
        Track, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="play_events",
    )
    # Immutable occurrence identity. Nullable so historical events remain
    # explicitly uncorrelated; unique so one logical LogItem can create at
    # most one royalty event even when callbacks race or repeat. This scalar
    # intentionally survives deletion of the source LogItem.
    log_item_id_snapshot = models.BigIntegerField(
        null=True, blank=True, unique=True,
    )

    # Snapshot fields -- immutable once written. Kept independent of
    # live Track / Artist / Album / Category so history stays intact
    # through any downstream rename or delete.
    track_title = models.CharField(max_length=255, blank=True, default="")
    track_artist = models.CharField(max_length=255, blank=True, default="")
    album_title = models.CharField(max_length=255, blank=True, default="")
    record_label = models.CharField(max_length=255, blank=True, default="")
    isrc = models.CharField(max_length=15, blank=True, default="")
    category_kind = models.CharField(max_length=64, blank=True, default="")

    source = models.CharField(
        max_length=32, choices=SOURCE_CHOICES, default="scheduled",
    )

    started_at = models.DateTimeField(db_index=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    duration_played_seconds = models.FloatField(null=True, blank=True)
    # Phase C aggregate evidence state. Historical rows deliberately keep the
    # explicit legacy default and receive no fabricated segment rows.
    duration_evidence_state = models.CharField(
        max_length=16,
        choices=DURATION_EVIDENCE_CHOICES,
        default="legacy",
    )

    class Meta:
        indexes = [
            models.Index(fields=["started_at", "category_kind"]),
        ]
        ordering = ["-started_at"]

    def __str__(self):
        return (
            f"{self.started_at:%Y-%m-%d %H:%M:%S} "
            f"[{self.category_kind or 'none'}] "
            f"{self.track_artist} -- {self.track_title}"
        )


class PlayEventSegment(models.Model):
    """Durable, evidence-backed program-audio interval for one PlayEvent.

    One logical occurrence can span multiple deck generations. Streaming-pad
    probes accumulate buffer durations only in memory; the engine checkpoints
    that absolute confirmed total at low frequency and closes it at the
    detach/pause boundary. An interrupted segment intentionally has no guessed
    ``ended_at`` and retains only its last durable confirmed total.
    """

    EVIDENCE_STATE_CHOICES = [
        ("active", "Active"),
        ("complete", "Complete"),
        ("interrupted", "Interrupted / uncertain tail"),
    ]

    play_event = models.ForeignKey(
        PlayEvent,
        on_delete=models.CASCADE,
        related_name="duration_segments",
    )
    # Process-global occurrence-generation identity. The engine's integer deck
    # generation restarts at zero per process, so it is diagnostic only and
    # this UUID is the durable idempotency key.
    generation_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    log_item_id_snapshot = models.BigIntegerField(null=True, blank=True, db_index=True)
    deck_slot = models.CharField(max_length=1, blank=True, default="")
    deck_generation = models.PositiveBigIntegerField(default=0)
    start_reason = models.CharField(max_length=48, blank=True, default="")
    started_at = models.DateTimeField()
    last_confirmed_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    confirmed_duration_seconds = models.FloatField(default=0.0)
    termination_reason = models.CharField(max_length=64, blank=True, default="")
    evidence_state = models.CharField(
        max_length=16,
        choices=EVIDENCE_STATE_CHOICES,
        default="active",
        db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["started_at", "id"]
        indexes = [
            models.Index(fields=["play_event", "evidence_state"]),
        ]

    def __str__(self):
        return (
            f"PlayEvent {self.play_event_id} segment {self.generation_id} "
            f"[{self.evidence_state}] {self.confirmed_duration_seconds:.3f}s"
        )


class FXCart(models.Model):
    """One-shot audio cart -- a labeled button on the dashboard + remote-DJ
    console that fires a short audio file (drops, stingers, jingles,
    sound effects) into the on-air mix. Plays through a persistent FX
    sub-mixer parallel to the main deck output, so cart audio never
    interrupts music playback.

    Retrigger modes:
      restart -- clicking again while a fire is in progress cancels
                 the current fire and starts fresh from zero (radio
                 convention; muscle memory expects this)
      ignore  -- second click during playback is silently dropped
      stop    -- second click halts the currently-playing fire and
                 leaves the button idle. Useful for longer beds/spots
                 where the operator wants to end them early.

    Colors are stored as rgba() strings via RGBAColorWidget (same
    admin widget UITheme uses) so the operator can pick from any color
    they want plus tune opacity for softer looks. idle_color is the
    button's resting fill; playing_color is what the elapsed portion
    of the button fills with as the fire progresses (button IS the
    progress bar). Both fall back to sensible defaults if left blank.

    Keyboard shortcut is a single character (1-9 or A-Z) captured on
    the dashboard when the browser tab has focus; validated unique
    across all carts so two buttons can't share a key. Blank = no
    shortcut for this cart, click-only."""

    RETRIGGER_CHOICES = [
        ("restart", "Restart (cancel and re-fire)"),
        ("ignore", "Ignore (drop second click)"),
        ("stop",   "Stop (halt current fire)"),
    ]

    name = models.CharField(
        max_length=40,
        help_text="Button label shown on the dashboard + remote-DJ. Keep it short (~15 chars renders cleanly).",
    )
    filepath = models.CharField(
        max_length=512,
        help_text="Absolute path to the audio file (e.g. /srv/isadoraair/carts/laugh.wav). Any format the "
                    "engine can decode (mp3/flac/wav/m4a/ogg/aiff).",
    )
    gain_db = models.FloatField(
        default=0.0,
        help_text="Per-cart trim, dB. Applied on top of the global FX Bus volume. "
                    "Range roughly -12 to +6 -- go bigger only if you know why.",
    )
    idle_color = models.CharField(
        max_length=50, default="rgba(55, 65, 81, 1.00)",
        help_text="Button color when idle (RGBA). Any CSS color works.",
    )
    playing_color = models.CharField(
        max_length=50, default="rgba(59, 130, 246, 1.00)",
        help_text="Fill color that sweeps left->right across the button as the cart plays.",
    )
    retrigger_mode = models.CharField(
        max_length=10, choices=RETRIGGER_CHOICES, default="restart",
    )
    keyboard_shortcut = models.CharField(
        max_length=1, blank=True, default="",
        help_text="Optional single character (1-9 or A-Z) that fires this cart when the browser tab has focus. "
                    "Blank = click-only. Unique across all carts.",
    )
    sort_order = models.PositiveIntegerField(default=0)
    enabled = models.BooleanField(default=True)
    # Auto-populated from mutagen at save time when filepath points at a
    # readable audio file. Drives the client-side progress-bar animation
    # duration on the dashboard/remote-DJ cart buttons -- JS transitions
    # the fill from left to right over exactly this many seconds. Null =
    # unknown (missing/unreadable file), UI falls back to a fixed 2s
    # animation.
    duration_seconds = models.FloatField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ["sort_order", "name"]
        verbose_name = "FX Cart"
        verbose_name_plural = "FX Carts"

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if self.filepath:
            from pathlib import Path
            if Path(self.filepath).is_file():
                try:
                    from mutagen import File as MutagenFile
                    audio = MutagenFile(self.filepath)
                    if audio is not None and audio.info is not None:
                        self.duration_seconds = float(audio.info.length)
                except Exception:
                    self.duration_seconds = None
        super().save(*args, **kwargs)

    def clean(self):
        # Keyboard shortcut uniqueness -- guard at model level so any
        # save path (admin, shell, management command) enforces it.
        if self.keyboard_shortcut:
            key = self.keyboard_shortcut.upper()
            if not (key.isdigit() or key.isalpha()) or len(key) != 1:
                raise ValidationError({"keyboard_shortcut": "Must be a single digit (0-9) or letter (A-Z)."})
            clash = FXCart.objects.filter(
                keyboard_shortcut__iexact=key,
            ).exclude(pk=self.pk)
            if clash.exists():
                raise ValidationError({
                    "keyboard_shortcut": f"Already in use by '{clash.first().name}'."
                })
            self.keyboard_shortcut = key

    @property
    def file_exists(self):
        """Best-effort check for admin display + UI badge -- cheap enough
        to call on every list render (a stat() call per cart, and cart
        counts are small)."""
        from pathlib import Path
        return bool(self.filepath and Path(self.filepath).is_file())


class FXBusConfig(models.Model):
    """Global config for the FX sub-mixer. Singleton -- there's exactly
    one FX bus on the engine. Volume changes take effect on the next
    engine tick without a restart (engine polls this via the same
    command-file mechanism used elsewhere).

    volume_db is a straight linear gain on the FX sub-mixer's output
    into the main mixer. 0.0 = unity (typical). Negative for softer,
    positive for hotter. Deliberate limit: [-24, +6] since going
    beyond +6 into the shared master mixer starts to compete with
    program audio.

    polyphony_cap is read from this singleton for every new FX Cart
    admission decision. It does not size the sub-mixer or stop voices
    that are already active."""

    volume_db = models.FloatField(
        default=0.0,
        help_text="FX bus output volume in dB. Applied to the sub-mixer output before it joins the main mixer. "
                    "0.0 = unity, negative for softer, positive for hotter. Range -24 to +6.",
    )
    polyphony_cap = models.PositiveSmallIntegerField(
        default=4,
        help_text="Maximum simultaneous fires. A 5th click while 4 fires are still in flight is dropped. "
                    "Range 1-8; higher values just increase potential CPU on the engine.",
    )

    class Meta:
        verbose_name = "FX Bus"
        verbose_name_plural = "FX Bus"

    def __str__(self):
        return f"FX Bus (volume {self.volume_db:+.1f} dB, cap {self.polyphony_cap})"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


_MEDIA_COLUMNS = frozenset({"media", "media_id"})
_MEDIA_UNLOADED = object()          # VoiceTrack.media_id never loaded (deferred) on this instance


class VoiceTrackQuerySet(models.QuerySet):
    """2.22B: no queryset path may write the ProductionMedia binding, and a
    VoiceTrack is never deleted through a queryset outside the removal service
    -- see library.voicetrack_guard. This is ALSO the base manager's queryset
    (see after the VoiceTrack class), so Django's own instance saves, related
    managers and ``_base_manager`` go through these checks too. Everything
    else behaves exactly as before."""

    def update(self, **kwargs):
        from library import voicetrack_guard
        if (_MEDIA_COLUMNS & set(kwargs)) and not voicetrack_guard.binding_allowed():
            voicetrack_guard.refuse("QuerySet.update()")
        return super().update(**kwargs)

    update.alters_data = True

    def _update(self, values):
        # The field-object update Django uses for instance saves (and for anyone
        # reaching for it directly). An instance save outside the binding scope
        # never arrives here with the media column: VoiceTrack._do_update drops it.
        from library import voicetrack_guard
        if any(field.attname == "media_id" for field, _model, _value in values) \
                and not voicetrack_guard.binding_allowed():
            voicetrack_guard.refuse("QuerySet._update()")
        return super()._update(values)

    _update.alters_data = True
    _update.queryset_only = False

    def bulk_update(self, objs, fields, batch_size=None):
        from library import voicetrack_guard
        if (_MEDIA_COLUMNS & set(fields)) and not voicetrack_guard.binding_allowed():
            voicetrack_guard.refuse("bulk_update()")
        return super().bulk_update(objs, fields, batch_size=batch_size)

    bulk_update.alters_data = True

    def _insert(self, objs, fields, *args, **kwargs):
        # Every INSERT: instance save, create(), bulk_create() -- including
        # bulk_create(update_conflicts=True, update_fields=[...]).
        from library import voicetrack_guard
        if not voicetrack_guard.binding_allowed():
            if any(getattr(obj, "media_id", None) is not None for obj in objs):
                voicetrack_guard.refuse("INSERT with a media binding")
            update_fields = kwargs.get("update_fields") or (args[5] if len(args) > 5 else None) or ()
            if any(getattr(field, "attname", field) in _MEDIA_COLUMNS for field in update_fields):
                voicetrack_guard.refuse("bulk_create(update_conflicts)")
        return super()._insert(objs, fields, *args, **kwargs)

    _insert.alters_data = True
    _insert.queryset_only = False

    def delete(self):
        from library import voicetrack_guard
        if not voicetrack_guard.removal_allowed():
            voicetrack_guard.refuse_removal("QuerySet.delete()")
        return super().delete()

    delete.alters_data = True
    delete.queryset_only = True


class VoiceTrackAudio:
    """What the on-air engine needs to play one evergreen VoiceTrack."""

    ORIGIN_PRODUCTION_MEDIA = "production_media"
    ORIGIN_LEGACY = "legacy"

    __slots__ = ("path", "duration_seconds", "origin")

    def __init__(self, path, duration_seconds, origin):
        self.path = path
        self.duration_seconds = duration_seconds
        self.origin = origin

    def __repr__(self):
        return f"VoiceTrackAudio({self.origin}, {self.path!r}, {self.duration_seconds})"


class VoiceTrack(models.Model):
    """A DJ voice-over associated with a specific Track's intro or outro.
    At scheduled play time, the engine fires the outgoing track's
    outro-VT at outro_starts_seconds, then the incoming track's
    intro-VT so it ends by intro_until_seconds -- delaying the incoming
    deck's start when needed so the VT never overshoots the incoming's
    vocal entry (see engine VT transition logic).

    Track-bound (not LogItem-bound), unique per (track, position). "That
    was Dolly's 1978 hit..." is metadata about the song, true every time
    the song airs -- so one recording per song per position is enough,
    and every future rotation of that song plays the same VT
    automatically. If the operator records after the current hour's log
    is already built, the change picks up on the next play with no
    log-regeneration required (association is by track, not LogItem).

    2.22B (iPortal Phase B): the audio is an immutable ProductionMedia take
    bound through ``media``. A re-record or an edit never overwrites
    anything: it is ingested as a NEW validated ProductionMedia (an edit
    records ``derived_from`` provenance) and the row's binding is repointed
    atomically by library.services.voicetrack_media -- the ONLY code allowed
    to change ``media`` (see library.voicetrack_guard). The row -- and so the
    evergreen identity ``(track, position)`` -- stays the same; it is never
    one row per take. Rows recorded before Phase B keep their legacy
    ``filepath`` and stay airable exactly as before: ``playable_audio()``
    prefers a valid bound ProductionMedia and otherwise falls back to the
    legacy file. The engine only ever sees ``playable_audio()``."""

    POSITION_CHOICES = [
        ("outro", "Outro (plays after outgoing track's outro_starts)"),
        ("intro", "Intro (plays before incoming track's intro_until)"),
    ]
    SOURCE_CHOICES = [
        ("browser", "Browser recording (MediaRecorder + upload)"),
        ("studio", "Studio input recording (Phase 2)"),
        ("import", "Imported / manually placed file"),
    ]

    track = models.ForeignKey(
        Track, on_delete=models.CASCADE, related_name="voicetracks",
    )
    position = models.CharField(max_length=5, choices=POSITION_CHOICES)

    filepath = models.CharField(
        max_length=512,
        help_text="Absolute path to the audio file (typically under /srv/isadoraair/voicetracks/).",
    )   # 2.22B: LEGACY path -- empty for an iPortal-recorded VoiceTrack (see class docstring)
    media = models.ForeignKey(
        "production.ProductionMedia", on_delete=models.PROTECT, null=True, blank=True,
        related_name="evergreen_voicetracks",
        help_text="The immutable ProductionMedia take this VoiceTrack airs (2.22B). Changed only "
                    "through the locked binding service; NULL for a legacy-file VoiceTrack.",
    )
    duration_seconds = models.FloatField(
        null=True, blank=True, editable=False,
        help_text="Auto-populated from mutagen at save. Drives the engine's underlap-delay "
                    "math for the intro-VT fit calculation.",
    )
    gain_db = models.FloatField(
        default=0.0,
        help_text="Per-VT gain trim, dB. Applied at fire time on top of the FX bus volume. "
                    "Range roughly -12 to +6 -- for a specific VT that's noticeably quieter "
                    "or louder than typical; adjust program_duck_db in VoiceTrackConfig if "
                    "the music-under-VT balance is systemically off across all VTs.",
    )

    recorded_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="voicetracks_recorded",
    )
    recorded_at = models.DateTimeField(auto_now_add=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    source = models.CharField(
        max_length=10, choices=SOURCE_CHOICES, default="browser",
    )

    objects = VoiceTrackQuerySet.as_manager()

    class Meta:
        unique_together = [("track", "position")]
        ordering = ["track", "position"]
        verbose_name = "Voice Track"
        verbose_name_plural = "Voice Tracks"

    def __str__(self):
        return f"{self.track.title} [{self.position}] by {self.recorded_by or 'unknown'}"

    # -- 2.22B binding / removal enforcement (library.voicetrack_guard) --------

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._loaded_media_id = instance.__dict__.get("media_id", _MEDIA_UNLOADED)
        return instance

    def refresh_from_db(self, using=None, fields=None, from_queryset=None):
        super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)
        if fields is None or _MEDIA_COLUMNS & set(fields):
            self._loaded_media_id = self.__dict__.get("media_id", _MEDIA_UNLOADED)

    def _media_change_attempted(self):
        current = self.__dict__.get("media_id", _MEDIA_UNLOADED)
        if current is _MEDIA_UNLOADED:
            return False                    # neither loaded nor assigned: never written
        loaded = getattr(self, "_loaded_media_id", None)    # a new instance starts unbound
        return loaded is _MEDIA_UNLOADED or current != loaded

    def _save_table(self, *args, **kwargs):
        # EVERY instance save arrives here: save(), save_base(),
        # Model.save_base(self), create(), get_or_create(), update_or_create(),
        # related add(bulk=False), ModelForm and admin.
        from library import voicetrack_guard
        allowed = voicetrack_guard.binding_allowed()
        if not allowed and self._media_change_attempted():
            voicetrack_guard.refuse("VoiceTrack save")
        updated = super()._save_table(*args, **kwargs)
        if allowed and "media_id" in self.__dict__:
            self._loaded_media_id = self.media_id
        return updated

    def _do_update(self, base_qs, using, pk_val, values, update_fields, forced_update):
        # Outside the binding service an instance save never WRITES the media
        # column at all, so a stale instance cannot put an old binding back.
        from library import voicetrack_guard
        if not voicetrack_guard.binding_allowed():
            values = [entry for entry in values if entry[0].attname != "media_id"]
        return super()._do_update(base_qs, using, pk_val, values, update_fields, forced_update)

    def delete(self, *args, **kwargs):
        from library import voicetrack_guard
        if not voicetrack_guard.removal_allowed():
            voicetrack_guard.refuse_removal("VoiceTrack.delete()")
        return super().delete(*args, **kwargs)

    delete.alters_data = True

    def save(self, *args, **kwargs):
        if self.media_id is None and self.filepath:
            # Legacy file only: same mutagen auto-populate as FXCart --
            # non-fatal if the file is missing or unreadable. A
            # ProductionMedia-backed row takes its duration from the
            # validated decode (set by the binding service).
            from pathlib import Path
            if Path(self.filepath).is_file():
                try:
                    from mutagen import File as MutagenFile
                    audio = MutagenFile(self.filepath)
                    if audio is not None and audio.info is not None:
                        self.duration_seconds = float(audio.info.length)
                except Exception:
                    self.duration_seconds = None
        super().save(*args, **kwargs)

    @property
    def file_exists(self):
        """Whether the row has audio the engine can play (bound media or legacy file)."""
        return self.playable_audio() is not None

    @property
    def legacy_file_exists(self):
        from pathlib import Path
        return bool(self.filepath and Path(self.filepath).is_file())

    @property
    def is_production_media_backed(self):
        return self.media_id is not None

    @property
    def preview_take(self):
        """Which audio this row's browser preview stands for (r0108): the bound
        ProductionMedia's id, or ``legacy``. It is part of every preview URL,
        so repointing the row to a new take changes the URL the browser
        fetches -- no page or browser media cache can replay an earlier take
        under it -- while an unchanged binding keeps a stable URL."""
        return str(self.media_id) if self.media_id is not None else "legacy"

    @property
    def preview_url(self):
        from django.urls import reverse
        return f"{reverse('library:api-voicetrack-audio', args=[self.pk])}?take={self.preview_take}"

    def playable_audio(self):
        """THE media resolver for the on-air engine (2.22B B11/B12):

        1. a bound ProductionMedia that is present, valid and whose bytes are
           on disk -> its immutable file and validated decoded duration;
        2. otherwise the legacy file, exactly as before Phase B;
        3. otherwise None (nothing to air -- the engine skips this VT, as it
           always did for a missing file).

        Never raises: a misconfigured or unreadable media store degrades to
        the legacy path / None for this VoiceTrack only."""
        from pathlib import Path
        if self.media_id is not None:
            try:
                from production.services import layout
                media = self.media
                if media.is_present and media.is_valid:
                    path = layout.resolve_storage_path(media.storage_key)
                    if path.is_file():
                        duration = media.decoded_duration_seconds
                        return VoiceTrackAudio(str(path), float(duration) if duration is not None else None,
                                               VoiceTrackAudio.ORIGIN_PRODUCTION_MEDIA)
            except Exception:  # noqa: BLE001 -- the engine path must never crash on a lookup
                pass
        if self.filepath and Path(self.filepath).is_file():
            return VoiceTrackAudio(self.filepath, self.duration_seconds, VoiceTrackAudio.ORIGIN_LEGACY)
        return None


# 2.22B: Django's base manager -- used for every instance save, related-object
# access and related-manager write -- must be the guarded one too, or
# ``VoiceTrack._base_manager.update(media=...)`` would bypass the binding
# service. Set on _meta (it survives apps.clear_cache()) rather than in Meta so
# it is not migration state: managers are not migrated, and historical models
# in migrations keep Django's plain base manager.
VoiceTrack._meta.base_manager_name = "objects"
VoiceTrack._meta.__dict__.pop("base_manager", None)


class VoiceTrackConfig(models.Model):
    """Global config for the voice-track playback path. Singleton
    (Config > Voice Tracks). Volume / ramp changes take effect on the
    next engine tick via the reload_voicetrack_config command; ducking
    depth is applied per-fire so a live change reflects immediately on
    the next VT."""

    program_duck_db = models.FloatField(
        default=-6.0,
        help_text="dB to duck the deck bus (music) while a VT is playing. "
                    "Negative attenuates; 0 = no duck. Applied to a dedicated "
                    "vt_duck_gain element in the pipeline, distinct from the "
                    "mic/remote-DJ duck_gain so VT ducking and mic ducking "
                    "can be tuned independently.",
    )
    duck_ramp_ms = models.PositiveIntegerField(
        default=300,
        help_text="Ramp duration for the duck attack (VT fires) and release "
                    "(VT ends). 300ms is a comfortable radio-transition ramp.",
    )
    min_gap_ms = models.PositiveIntegerField(
        default=200,
        help_text="Silence between outro-VT ending and intro-VT starting, so "
                    "the two VTs don't audibly bump into each other.",
    )

    class Meta:
        verbose_name = "Voice Track Config"
        verbose_name_plural = "Voice Track Config"

    def __str__(self):
        return f"VoiceTrackConfig (duck {self.program_duck_db:+.1f} dB, ramp {self.duck_ramp_ms}ms)"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


# Roadmap 2.23 (D1): Start Next fade bounds. The engine re-checks them on
# every command (library.services.engine.START_NEXT_FADE_MS_MIN/MAX).
START_NEXT_FADE_MS_DEFAULT = 2000
START_NEXT_FADE_MS_MIN = 250
START_NEXT_FADE_MS_MAX = 10000


class PlayoutTransportConfig(models.Model):
    """Console transport policy. Singleton (Config > Playout Transport).

    The transport endpoint snapshots this policy when it accepts a Start
    Next or Fade to Stop press. Running transitions and holds keep that
    snapshot."""

    start_next_fade_ms = models.PositiveIntegerField(
        default=START_NEXT_FADE_MS_DEFAULT,
        validators=[
            MinValueValidator(START_NEXT_FADE_MS_MIN),
            MaxValueValidator(START_NEXT_FADE_MS_MAX),
        ],
        verbose_name="Start Next fade (ms)",
        help_text=(
            f"How long Start Next fades the outgoing deck "
            f"({START_NEXT_FADE_MS_MIN}-{START_NEXT_FADE_MS_MAX} ms). The next item "
            "is started so its cue-in lands at the end of the fade."
        ),
    )
    start_next_releases_manual = models.BooleanField(
        default=False,
        verbose_name="Start Next switches Manual to Auto",
        help_text=(
            "When on, a completed Start Next returns the Console to Auto, but only "
            "if Manual was chosen by an operator: never while a Studio Mic or "
            "Remote Mic holds Manual, and never during a Remote DJ reconnect grace."
        ),
    )
    fade_stop_silence_enabled = models.BooleanField(
        default=fade_to_stop_policy.SilenceRecovery.enabled,
        verbose_name="Enable Fade to Stop silence recovery",
    )
    fade_stop_silence_timeout_s = models.PositiveSmallIntegerField(
        default=fade_to_stop_policy.SilenceRecovery.timeout_s,
        validators=[
            MinValueValidator(fade_to_stop_policy.TIMEOUT_MIN),
            MaxValueValidator(fade_to_stop_policy.TIMEOUT_MAX),
            StepValueValidator(fade_to_stop_policy.TIMEOUT_STEP),
        ],
        verbose_name="Continuous silence timeout",
    )
    fade_stop_silence_threshold_dbfs = models.SmallIntegerField(
        default=fade_to_stop_policy.SilenceRecovery.threshold_dbfs,
        validators=[
            MinValueValidator(fade_to_stop_policy.THRESHOLD_MIN),
            MaxValueValidator(fade_to_stop_policy.THRESHOLD_MAX),
        ],
        verbose_name="Silence threshold",
    )

    def fade_stop_silence_policy(self):
        return fade_to_stop_policy.SilenceRecovery(
            self.fade_stop_silence_enabled,
            self.fade_stop_silence_timeout_s,
            self.fade_stop_silence_threshold_dbfs,
        )

    class Meta:
        verbose_name = "Playout Transport Config"
        verbose_name_plural = "Playout Transport Config"

    def __str__(self):
        return f"PlayoutTransportConfig (Start Next fade {self.start_next_fade_ms} ms)"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class TuneInConfig(models.Model):
    """Credentials + state for the TuneIn AIR now-playing API. Editable
    admin singleton (Config > TuneIn AIR); pushed by
    isadoraair-tunein-push.timer every ~30s, but only when the current
    PlayEvent id differs from last_pushed_play_event_id -- one HTTP
    request per song change, matching TuneIn's explicit
    "submit only once at the start of the song" rule.

    Values arrive via a station-registration email from TuneIn:
      station_id     -- 's######' form (must include the 's' prefix)
      partner_id     -- opaque short token
      partner_key    -- opaque secret; treat as a password

    disabled=False allows a quick pause without deleting the row --
    e.g. during a syndicated show where different metadata is
    desired, or while diagnosing a rate-limit issue on TuneIn's
    side."""

    station_id = models.CharField(
        max_length=32, blank=True, default="",
        help_text="TuneIn Station ID, format 's123456' (must include the leading s).",
    )
    partner_id = models.CharField(max_length=64, blank=True, default="")
    partner_key = models.CharField(
        max_length=128, blank=True, default="",
        help_text="Sensitive -- treat as a password. Admin-only visibility "
                    "(this admin surface is superuser-gated by default).",
    )
    enabled = models.BooleanField(
        default=False,
        help_text="Uncheck to pause pushes without deleting the credentials.",
    )
    # NULL only so the column can be added without a database default (an ordinary, automatically
    # classified migration): a row written by a process that predates the column has NULL, which means the
    # secure default (effective_api_url). It is never a way to name some other endpoint, and an empty or
    # malformed value is refused, not defaulted.
    api_url = models.CharField(
        "API URL", max_length=200, null=True, default=tunein_endpoint.DEFAULT_URL,
        validators=[tunein_endpoint.validate],
        help_text="TuneIn AIR submission endpoint. HTTPS only, and only on a TuneIn host this release "
                  "supports; redirects are never followed.",
    )
    last_pushed_play_event_id = models.PositiveIntegerField(null=True, blank=True)
    last_pushed_at = models.DateTimeField(null=True, blank=True)
    last_push_status = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        verbose_name = "TuneIn AIR"
        verbose_name_plural = "TuneIn AIR"

    def __str__(self):
        return f"TuneIn AIR ({self.station_id or 'unset'}, {'enabled' if self.enabled else 'disabled'})"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @property
    def effective_api_url(self):
        """The endpoint a push uses: see tunein_endpoint.resolve. Still checked before any request."""
        return tunein_endpoint.resolve(self.api_url)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class StationInfo(models.Model):
    """Station-identifying strings used by outbound licensor-facing
    outputs -- primarily the SoundExchange NCE Report of Use header
    row. Not read by the audio path; feel free to leave blank on a
    dev/test install.

    Singleton (pk=1), same pattern as StationTimeConfig / UITheme /
    RemoteDJConfig. Editable via Django admin at Config > Station Info;
    changes take effect on the next report generation with no restart.

    Moved here (Phase 4b) from the previous env-var location
    (STATION_LEGAL_NAME etc in settings.py) so the operator can edit
    without a .env edit + gunicorn restart. The seed migration copies
    existing settings values into the row on first apply so pre-existing
    installs don't lose their identity."""

    legal_name = models.CharField(
        max_length=200, blank=True, default="",
        help_text="Station legal / organizational name for regulatory paperwork "
                    "(e.g. 'Oak Grove Radio'). Appears in the SoundExchange NCE "
                    "report as Service Provider.",
    )
    call_letters = models.CharField(
        max_length=20, blank=True, default="",
        help_text="FCC call sign (e.g. 'KOGR-LP'). Appears in the SoundExchange NCE "
                    "report as Call Letters.",
    )
    stream_name = models.CharField(
        max_length=200, blank=True, default="",
        help_text="Public-facing stream name (e.g. 'KOGR-LP Stream'). Appears in "
                    "the SoundExchange NCE report as Channel / Program Name.",
    )

    class Meta:
        verbose_name = "Station Info"
        verbose_name_plural = "Station Info"

    def __str__(self):
        return f"Station Info ({self.call_letters or 'unset'})"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class IcecastSample(models.Model):
    """One point-in-time sample of Icecast listener counts, for
    Aggregate Tuning Hours computation on royalty reports.

    Written every minute by the sample_icecast_listeners management
    command via isadoraair-sample-icecast.timer. One row per sample
    (not per-mount) -- `listeners_by_mount` is a JSONField so a whole
    server's mount table lands in a single row rather than N rows
    every minute; per-mount rollups happen at report time.

    `listeners_total` is the RAW server-wide count -- every stream the
    sampled Icecast/Shoutcast server reports, including another
    station's, if this station shares a physical server with one (see
    library/services/royalty_reports.py's module-level notes). It's
    kept as observation/debugging data (e.g. the /reports/ sampler-
    health line) but is NOT what ATH or Listener Stats use for "this
    station's listeners" -- that's always `listeners_by_mount` filtered
    to currently-enabled Encoder rows (_encoder_label_map /
    _owned_listener_total), so a foreign stream sharing the server
    never counts toward this station's SoundExchange reporting.

    ATH computation (library/services/royalty_reports.py compute_ath)
    integrates owned-listeners * dt across the reporting period,
    treating each sample as instantaneous and its owned total as
    representative until the next sample. Handles irregular sampling
    gracefully by using the actual dt between consecutive samples,
    capped at 1h to prevent a single sample from dominating after a
    sampler outage. Missing samples for the full period returns 0.

    Not admin-editable (would corrupt the ATH baseline).
    Auto-pruned after 18 months by isadoraair-prune-icecast.timer --
    same rationale as the EmailLog retention window; SoundExchange
    audit lookback is typically 3 years but we snapshot the derived
    ATH into each RoyaltyReport row at generation time, so the
    underlying samples become disposable once a report is generated
    for the period. Keep the timer disabled until we're comfortable
    with the derived report accuracy."""

    sampled_at = models.DateTimeField(auto_now_add=True, db_index=True)
    listeners_total = models.PositiveIntegerField(default=0)
    listeners_by_mount = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-sampled_at"]
        verbose_name = "Icecast Listener Sample"
        verbose_name_plural = "Icecast Listener Samples"

    def __str__(self):
        return f"{self.sampled_at:%Y-%m-%d %H:%M:%S} total={self.listeners_total}"


class RoyaltyReport(models.Model):
    """Metadata + persisted output file for one generated royalty
    report. Written both by the management command (when invoked with
    --persist) and the /reports/ web UI. Kept out of the PlayEvent
    ledger deliberately -- PlayEvents are the raw evidence, this is a
    derivative snapshot from that evidence at a specific moment. If
    PlayEvents change (they shouldn't, but the schema doesn't forbid
    an admin from bulk-deleting old rows) the report file stays
    accurate to what was submitted to the licensor.

    Files land in REPORTS_ROOT (default /var/lib/isadoraair/reports/,
    overridable via .env). Filename is <period_start>-<format>.<ext>,
    e.g. 2026-07-01-soundexchange_nce.csv. Access-gated (view side
    only allows staff/superuser to see or generate); the underlying
    file is served through the view, not directly by nginx, so an
    accidentally-leaked URL doesn't bypass the auth check."""

    FORMAT_CHOICES = [
        ("soundexchange_nce", "SoundExchange NCE (Report of Use)"),
        ("summary", "Summary (human-readable stats)"),
        ("raw_csv", "Raw CSV (every PlayEvent, all snapshot fields)"),
    ]

    period_start = models.DateField(
        help_text="First day of the reporting period (typically the 1st of the month).",
    )
    period_end = models.DateField(
        help_text="Last day of the reporting period (last day of the month).",
    )
    format = models.CharField(max_length=32, choices=FORMAT_CHOICES)

    generated_at = models.DateTimeField(auto_now_add=True)
    generated_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="royalty_reports_generated",
    )

    # Snapshotted stats -- lets the /reports/ list page render without
    # a full PlayEvent re-scan per row. Same rationale as the snapshot
    # fields on PlayEvent itself.
    total_plays = models.PositiveIntegerField(default=0)
    unique_tracks = models.PositiveIntegerField(default=0)
    unique_artists = models.PositiveIntegerField(default=0)
    plays_with_isrc = models.PositiveIntegerField(default=0)

    # Aggregate Tuning Hours embedded in the NCE report header. Either
    # computed from IcecastSample rows in the period (ath_computed),
    # or manually overridden by the operator on the /reports/ form
    # (ath_override). If both present, override wins and ath_used
    # reflects that. Kept as separate fields (not just one "ath")
    # so an operator later checking a submitted report can see WHAT
    # value went out and WHY -- was it computed or overridden?
    ath_computed = models.FloatField(null=True, blank=True)
    ath_override = models.FloatField(null=True, blank=True)
    ath_used = models.FloatField(null=True, blank=True)

    file = models.FileField(
        storage=royalty_report_storage,
        upload_to="",
        blank=True,
        null=True,
    )

    class Meta:
        ordering = ["-period_start", "-generated_at"]
        verbose_name = "Royalty Report"
        verbose_name_plural = "Royalty Reports"

    def __str__(self):
        return (
            f"{self.period_start:%Y-%m} {self.get_format_display()} "
            f"({self.total_plays} plays, generated {self.generated_at:%Y-%m-%d})"
        )

    @property
    def isrc_percent(self):
        if not self.total_plays:
            return 0.0
        return 100.0 * self.plays_with_isrc / self.total_plays


class TrackAnalysisJob(models.Model):
    """The current or most recent background analysis of one Track (docs/ANALYSIS_JOBS.md). Written only by
    ``library.services.analysis_jobs``; the history of failures and recoveries is in Monitoring's Recent Events.

    The Track reference has no database constraint: a service that an update has not restarted deletes Tracks
    without knowing this table, and must still be able to. The analysis worker removes rows it left behind."""

    class State(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        RETRY = "retry", "Retry scheduled"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    class Origin(models.TextChoices):
        OPERATOR = "operator", "Operator"
        IMPORT = "import", "New Track"
        REQUEST = "request", "Analysis request"
        CHANGE = "change", "File or settings changed"

    track = models.OneToOneField(Track, on_delete=models.CASCADE, db_constraint=False, related_name="analysis_job")
    state = models.CharField(max_length=10, choices=State.choices, default=State.PENDING)

    # The request: a newer one raises request_serial, also while an attempt is running.
    priority = models.PositiveSmallIntegerField(default=20)
    origin = models.CharField(max_length=10, choices=Origin.choices)
    requested_at = models.DateTimeField()
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="+")
    request_serial = models.PositiveIntegerField(default=1)
    override = models.JSONField(default=list, blank=True)
    override_revision = models.PositiveIntegerField(null=True, blank=True)
    refresh_only = models.BooleanField(default=False, db_default=False, help_text="Refresh Waveform: no cue point is calculated.")
    # What outlasts the present request (library.services.analysis_jobs): "full", a complete analysis that failed and is still
    # owed while a refresh runs; "other_audio", that the file holds other audio than the Track had, for Media Review.
    outstanding = models.JSONField(null=True, blank=True)

    # The attempt: only the holder of attempt_token may finish it.
    attempts = models.PositiveIntegerField(default=0)
    failures = models.JSONField(default=dict, blank=True)
    attempt_token = models.UUIDField(null=True, blank=True)
    attempt_serial = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    stage = models.CharField(max_length=12, blank=True)
    backend = models.CharField(max_length=8, blank=True)

    # What the last attempt was bound to, and its outcome.
    source = models.JSONField(null=True, blank=True)
    configuration = models.JSONField(default=dict, blank=True)
    result = models.JSONField(default=dict, blank=True)
    error_class = models.CharField(max_length=12, blank=True)
    error_code = models.CharField(max_length=24, blank=True)
    reason = models.CharField(max_length=300, blank=True)
    reported_episode = models.CharField(max_length=64, blank=True)

    class Meta:
        indexes = [models.Index(fields=["state", "priority", "requested_at"], name="analysis_job_queue")]

    def __str__(self):
        return f"Track {self.track_id}: {self.state}"


class TrackIntegrityCheck(models.Model):
    """The current or most recent media integrity check of one Track (docs/MEDIA_INTEGRITY.md). Written only by
    ``library.services.integrity_checks``. A report about the file as it was then; nothing decides by it.

    No database constraint on the Track, for the reason given in ``TrackAnalysisJob``."""

    class State(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        DONE = "done", "Done"

    track = models.OneToOneField(Track, on_delete=models.CASCADE, db_constraint=False, related_name="integrity_check")
    state = models.CharField(max_length=10, choices=State.choices, default=State.PENDING)
    priority = models.PositiveSmallIntegerField(default=30)
    automatic = models.BooleanField(default=False, help_text="Asked for by a failed analysis, not by an operator.")
    requested_at = models.DateTimeField()
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="+")
    attempts = models.PositiveSmallIntegerField(default=0)
    attempt_token = models.UUIDField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    source = models.JSONField(null=True, blank=True)
    report = models.JSONField(default=dict, blank=True)

    def __str__(self):
        return f"Track {self.track_id}: {self.state}"


class DeletedTrackFile(models.Model):
    """An audio file that an operator or a program asked to be deleted, usually together with its Track. Written in the transaction
    that deletes the Track, so that a file which could not be removed at once is not forgotten (``library.services.track_deletion``,
    docs/TRACK_DELETION.md). ``witness`` names exactly the file that was meant: no other file at the same place is ever removed."""

    class State(models.TextChoices):
        PENDING = "pending", "Cleanup pending"
        ATTENTION = "attention", "File kept: needs a decision"
        DONE = "done", "Settled"

    class Origin(models.TextChoices):
        TRACK = "track", "Track deleted"
        FILE = "file", "Unregistered file deleted"

    state = models.CharField(max_length=10, choices=State.choices, default=State.PENDING, db_index=True)
    origin = models.CharField(max_length=8, choices=Origin.choices, default=Origin.TRACK)
    deleted_track_id = models.BigIntegerField(null=True, blank=True, db_index=True, help_text="The number the Track had.")
    title = models.CharField(max_length=500, blank=True)
    artist = models.CharField(max_length=500, blank=True)
    filepath = models.CharField(max_length=1024, db_index=True)
    witness = models.JSONField(null=True, blank=True, help_text="The file when its deletion was asked for.")
    grace = models.BooleanField(default=True, help_text="Not within a minute of the file's last change.")
    owner = models.CharField(max_length=64, blank=True, help_text="The part of the system the file belonged to then.")
    waveform = models.BooleanField(default=False, help_text="The Track's waveform is still to be removed.")
    requested_by_name = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(max_length=24, blank=True)
    error = models.CharField(max_length=64, blank=True)
    settled_at = models.DateTimeField(null=True, blank=True)
    settled_by_name = models.CharField(max_length=150, blank=True, help_text="Who decided to keep the file.")

    class Meta:
        verbose_name = "Deleted Track's file"

    def __str__(self):
        return f"{self.filepath}: {self.outcome or self.state}"


class IntegrityCensus(models.Model):
    """One run over many Tracks, asked for by an operator: integrity checks (docs/INTEGRITY_EVIDENCE.md) or waveform refreshes
    (docs/WAVEFORM_REFRESH.md). Written only by ``library.services.integrity_census``. It holds where the run is and what it may
    use; every answer is kept in ``TrackIntegrityCheck`` or the waveform file, as for a single Track."""

    class State(models.TextChoices):
        RUNNING = "running", "Running"
        PAUSED = "paused", "Paused"
        DONE = "done", "Finished"
        CANCELLED = "cancelled", "Cancelled"

    class Kind(models.TextChoices):
        CHECK = "check", "Integrity census"
        REFRESH = "refresh", "Waveform refresh"

    slot = models.PositiveSmallIntegerField(null=True, unique=True, default=1, help_text="1 while it is open: there is only one.")
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.CHECK, db_default="check")
    state = models.CharField(max_length=10, choices=State.choices, default=State.RUNNING)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="+")
    requested_by_name = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)
    scope = models.JSONField(default=dict, help_text="The filters it was asked for with, to be shown.")
    track_ids = ArrayField(models.BigIntegerField(), default=list)
    total = models.PositiveIntegerField(default=0)
    position = models.PositiveIntegerField(default=0)
    attempts = models.PositiveSmallIntegerField(default=0, help_text="Of the Track at this position.")
    max_files = models.PositiveIntegerField(default=200)
    max_minutes = models.PositiveIntegerField(default=60)
    pause_reason = models.CharField(max_length=200, blank=True, help_text="Why it paused by itself, other than its allowance.")
    files_used = models.PositiveIntegerField(default=0, help_text="Since it was started or resumed.")
    seconds_used = models.FloatField(default=0, help_text="Since it was started or resumed.")
    counts = models.JSONField(default=dict)
    unanswered = models.JSONField(default=list, help_text="The first Tracks without an answer, and why.")

    class Meta:
        verbose_name_plural = "integrity censuses"

    def __str__(self):
        return f"Integrity census {self.pk}: {self.state}"


class TrackPlaybackCheck(models.Model):
    """The current or most recent GStreamer playback check of one Track, asked for by an operator who reviews it
    (docs/MEDIA_REVIEW.md). Written only by ``library.services.playback_checks``. It shows that the on-air decoder can
    play the file, not that the recording is complete.

    No database constraint on the Track, for the reason given in ``TrackAnalysisJob``."""

    class State(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        DONE = "done", "Done"

    class Outcome(models.TextChoices):
        PLAYED = "played", "Played to the end"
        REFUSED = "refused", "Refused by the decoder"
        INCONCLUSIVE = "inconclusive", "No answer"

    track = models.OneToOneField(Track, on_delete=models.CASCADE, db_constraint=False, related_name="playback_check")
    state = models.CharField(max_length=10, choices=State.choices, default=State.PENDING)
    outcome = models.CharField(max_length=12, choices=Outcome.choices, blank=True)
    detail = models.CharField(max_length=300, blank=True)
    requested_at = models.DateTimeField()
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="+")
    attempts = models.PositiveSmallIntegerField(default=0)
    attempt_token = models.UUIDField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    source = models.JSONField(null=True, blank=True)

    def __str__(self):
        return f"Track {self.track_id}: {self.outcome or self.state}"


class MediaReview(models.Model):
    """One operator decision about a Track's media (docs/MEDIA_REVIEW.md). Rows are added by
    ``library.services.media_review`` and never changed, except that ``current`` moves to the newest one and
    ``verified_source`` names the present file once its content was proven to be the accepted one.

    Only a decision is stored. That a Track needs review follows from the technical findings, which are kept elsewhere
    and are never altered by a decision; ``findings`` is a copy of what they said when it was made.

    No database constraint on the Track, for the reason given in ``TrackAnalysisJob``."""

    class Decision(models.TextChoices):
        ACCEPTED = "accepted", "Accepted as-is"
        HELD = "held", "Held: needs repair or replacement"
        RESOLVED = "resolved", "Resolved"

    class Need(models.TextChoices):
        REPAIR = "repair", "Repair"
        REPLACE = "replace", "Replacement"

    track = models.ForeignKey(Track, on_delete=models.CASCADE, db_constraint=False, related_name="media_reviews")
    current = models.BooleanField(default=True)
    decision = models.CharField(max_length=10, choices=Decision.choices)
    need = models.CharField(max_length=10, choices=Need.choices, blank=True)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="+")
    reviewer_name = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField()
    reason = models.CharField(max_length=500, blank=True)
    findings = models.JSONField(default=list, blank=True)
    # The media this decision is about.
    source = models.JSONField(null=True, blank=True)
    verified_source = models.JSONField(null=True, blank=True)
    file_sha256 = models.CharField(max_length=64, blank=True)
    audio_revision = models.CharField(max_length=80, blank=True)
    ready_before = models.BooleanField()
    ready_after = models.BooleanField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["track"], condition=models.Q(current=True),
                                               name="media_review_one_current")]
        indexes = [models.Index(fields=["decision"], condition=models.Q(current=True), name="media_review_current")]

    def __str__(self):
        return f"Track {self.track_id}: {self.decision}"


class MediaAdmissionConfig(models.Model):
    """Singleton: what an operator's approval of a Track with adverse findings needs (docs/MEDIA_REVIEW.md). Read by
    ``library.services.media_review`` when a decision is made. No row means the defaults. There is deliberately no setting
    that holds a Track or withdraws Ready to Air because of a finding."""

    class Approval(models.TextChoices):
        REPORT = "report", "Report only: warn, and allow it"
        REVIEW = "review", "Require review: accept the file in Media review first"

    class Deliveries(models.TextChoices):
        PLAYABLE = "playable", "Prefer playable fresh audio: publish minor findings, with a warning"
        STRICT = "strict", "Require strict verification: refuse every finding, and keep the previous audio"

    approval = models.CharField(
        max_length=10, choices=Approval.choices, default=Approval.REPORT, verbose_name="Approving media with adverse findings",
        help_text="Applies when an operator switches Ready to Air on. Tracks that are already Ready to Air are never asked, "
                  "held or withdrawn. An unfinished analysis or a check without an answer only warns.")
    deliveries = models.CharField(
        max_length=10, choices=Deliveries.choices, default=Deliveries.PLAYABLE, null=True, verbose_name="Recurring deliveries",
        help_text="Applies to recurring programs after a fresh copy had a finding, too. Damaged audio and audio that the on-air "
                  "decoder refuses is never published. Tracks in the Library are not affected.")
    keep_days = models.PositiveSmallIntegerField(
        default=14, null=True, verbose_name="Keep refused deliveries (days)", help_text="0 keeps none.")
    keep_megabytes = models.PositiveIntegerField(
        default=2000, null=True, verbose_name="Keep refused deliveries (MB in all)",
        help_text="The oldest are deleted first. A larger delivery is not kept.")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Media Review and Admission"
        verbose_name_plural = "Media Review and Admission"

    def __str__(self):
        return "Media Review and Admission"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def requires_review(cls) -> bool:
        return cls.objects.filter(pk=1, approval=cls.Approval.REVIEW).exists()

    @classmethod
    def load_or_default(cls):
        """The saved settings, or the defaults. An empty value is one that an earlier release saved."""
        config = cls.objects.filter(pk=1).first() or cls()
        for name in ("deliveries", "keep_days", "keep_megabytes"):
            if getattr(config, name) is None:
                setattr(config, name, cls._meta.get_field(name).default)
        return config

    @classmethod
    def current_deliveries(cls) -> str:
        return cls.load_or_default().deliveries


class RecurringDelivery(models.Model):
    """One recurring delivery whose audio had an integrity finding (docs/DELIVERY_ADMISSION.md). A clean delivery leaves none.
    Written only by ``library.services.deliveries``. It names files, not Tracks: nothing here can be scheduled or played."""

    class State(models.TextChoices):
        FETCHING = "fetching", "A fresh copy is being fetched"
        CHECKED = "checked", "Checked, not published yet"
        RECOVERED = "recovered", "Published: the fresh copy was clean"
        ACCEPTED = "accepted", "Published with findings"
        REFUSED = "refused", "Refused"

    OPEN = ("fetching", "checked")

    folder = models.CharField(max_length=32, unique=True)
    program = models.CharField(max_length=300)
    paths = ArrayField(models.CharField(max_length=1000))
    state = models.CharField(max_length=10, choices=State.choices)
    code = models.CharField(max_length=20, blank=True)
    reason = models.CharField(max_length=1000, blank=True)
    evidence = models.JSONField(default=dict, help_text="Findings of the first and the second attempt, by segment.")
    second_outcome = models.CharField(max_length=10, blank=True, help_text="Of the fresh copy: clean, findings or failed.")
    created_at = models.DateTimeField(db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    superseded_at = models.DateTimeField(null=True, blank=True, help_text="When a later delivery was published.")
    files = models.JSONField(default=list, blank=True)
    kept_bytes = models.PositiveBigIntegerField(default=0)
    keep_until = models.DateTimeField(null=True, blank=True)
    not_kept = models.CharField(max_length=200, blank=True)

    class Meta:
        verbose_name_plural = "recurring deliveries"

    def __str__(self):
        return f"{self.program}: {self.get_state_display()}"

    def first_text(self) -> str:
        return " ".join(dict.fromkeys(entry["text"] for entry in self.evidence.get("1", [])))

    def last_findings(self) -> list:
        return self.evidence.get("2") or self.evidence.get("1", [])

    def published_paths(self) -> list:
        return self.evidence.get("published", [])

    def settle(self, *, published=(), refused=None) -> None:
        """What became of each file of the delivery. A checked source can be the source of several that go out one by one."""
        done = [*self.published_paths(), *published]
        missing = {**self.evidence.get("refused", {}), **(refused or {})}
        self.evidence = {**self.evidence, "published": done, "refused": {p: why for p, why in missing.items() if p not in done}}

    def first_digest(self) -> str:
        return self.files[0]["sha256"] if self.files else ""


class MediaRemediation(models.Model):
    """One repair or replacement of a Track's audio file, from the candidate to the kept original (docs/MEDIA_REPAIR.md).
    Written only by ``library.services.media_remediation``. Rows are kept as the record of the operation, and outlive the
    Track: they name it by number, without a reference that a deletion would have to know about."""

    class Kind(models.TextChoices):
        REPAIR = "repair", "Repair"
        REPLACE = "replace", "Replacement"
        SPLIT = "split", "Split"

    class State(models.TextChoices):
        PENDING = "pending", "Preparing a candidate"
        PREPARING = "preparing", "Verifying"
        READY = "ready", "Awaiting operator approval"
        APPROVED = "approved", "Waiting to be applied"
        APPLYING = "applying", "Applying"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    OPEN = ("pending", "preparing", "ready", "approved", "applying")

    track_id = models.PositiveBigIntegerField(db_index=True)
    track_label = models.CharField(max_length=300, blank=True)
    kind = models.CharField(max_length=8, choices=Kind.choices)
    state = models.CharField(max_length=10, choices=State.choices, default=State.PENDING)
    folder = models.CharField(max_length=32, unique=True, help_text="Name of its private folder.")
    candidate = models.CharField(max_length=300, blank=True, help_text="The candidate's file name inside that folder.")
    candidate_size = models.PositiveBigIntegerField(default=0)
    upload_name = models.CharField(max_length=255, blank=True)
    from_original = models.PositiveBigIntegerField(null=True, blank=True, help_text="The operation whose kept original this is.")
    created_at = models.DateTimeField()
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    requested_by_name = models.CharField(max_length=150, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    detail = models.CharField(max_length=500, blank=True, help_text="Why it failed, or why it waits again.")
    # What was verified, and what an operator was shown.
    live = models.JSONField(null=True, blank=True, help_text="The Track's file when the candidate was verified.")
    report = models.JSONField(default=dict, blank=True)
    # The approval, bound to the review decision of that moment.
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    approved_by_name = models.CharField(max_length=150, blank=True)
    review_id = models.PositiveBigIntegerField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    result = models.JSONField(default=dict, blank=True)
    # The kept original.
    original_name = models.CharField(max_length=255, blank=True)
    original_path = models.CharField(max_length=1024, blank=True, help_text="Where the Track's file was, and is.")
    original_sha256 = models.CharField(max_length=64, blank=True)
    original_size = models.PositiveBigIntegerField(default=0)
    retain_until = models.DateTimeField(null=True, blank=True)
    original_deleted_at = models.DateTimeField(null=True, blank=True)
    original_deleted_by_name = models.CharField(max_length=150, blank=True)

    class Meta:
        verbose_name = "Media repair or replacement"
        verbose_name_plural = "Media repairs and replacements"
        ordering = ["-id"]
        constraints = [models.UniqueConstraint(
            fields=["track_id"], condition=models.Q(state__in=("pending", "preparing", "ready", "approved", "applying")),
            name="media_remediation_one_open")]
        indexes = [models.Index(fields=["state"], name="media_remediation_state")]

    def __str__(self):
        return f"{self.get_kind_display()} of Track {self.track_id}: {self.state}"


class UploadSession(models.Model):
    """One operator's import of new Library audio, however many requests it took (docs/MEDIA_UPLOAD_HISTORY.md). Written only
    by ``library.services.upload_history``. A record for people: nothing schedules, plays, holds or approves by it, and
    deleting it deletes no Track, file, play or decision."""

    class Source(models.TextChoices):
        BROWSER = "browser", "Browser upload"
        CD_RIP = "cd_rip", "CD rip"
        COMMAND = "command", "Command-line import"
        SPLIT = "split", "Track split"
        REGISTER = "register", "Library Reconciliation"

    key = models.UUIDField(unique=True, default=uuid.uuid4, editable=False,
                           help_text="Names the session to the page that uploads into it.")
    source = models.CharField(max_length=8, choices=Source.choices)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    uploaded_by_name = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField()
    last_activity_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True,
                                     help_text="When every file was accounted for, or the upload was given up.")
    note = models.CharField(max_length=500, blank=True, help_text="Why the upload stopped early.")
    selected_count = models.PositiveIntegerField(default=0)
    cd_rip_job_id = models.PositiveBigIntegerField(null=True, blank=True)

    class Meta:
        verbose_name = "Media upload session"
        indexes = [models.Index(fields=["-created_at"], name="upload_session_created"),
                   models.Index(fields=["cd_rip_job_id"], name="upload_session_cd_job")]

    def __str__(self):
        return f"Upload {self.pk} by {self.uploaded_by_name or 'unknown'}"


class UploadItem(models.Model):
    """One submitted file of an ``UploadSession``: what was submitted, what came of the import, and compact summaries of what
    is known about its Track, so that a report never reads audio or waveform files.

    ``original_*`` is written once, when the first qualification is complete, and never rewritten. ``condition``, ``codes``
    and ``hidden_*`` describe the Track's file as the background analyzer last saw it. Operator decisions, repairs, Ready
    to Air and deletion are not copied: a report reads them from where they are kept.

    The Track reference has no database constraint and no cascade: a deleted Track stays identifiable here."""

    class Result(models.TextChoices):
        PENDING = "pending", "Waiting for the file"
        IMPORTED = "imported", "Imported"
        REJECTED = "rejected", "Rejected"
        FAILED = "failed", "Failed"
        NOT_RECEIVED = "not_received", "Not uploaded"

    class Analysis(models.TextChoices):
        PENDING = "pending", "Pending"
        COMPLETE = "complete", "Complete"
        FAILED = "failed", "Failed"

    class Condition(models.TextChoices):
        EXCELLENT = "excellent", "Excellent"
        NEEDS_REVIEW = "needs_review", "Needs Review"
        DAMAGED = "damaged", "Damaged"
        UNKNOWN = "unknown", "Unknown"
        ANALYZING = "analyzing", "Analyzing"

    class Hidden(models.TextChoices):
        PENDING = "pending", "Pending"
        NONE = "none", "None found"
        FOUND = "found", "Hidden track found"
        DISABLED = "disabled", "Detection switched off"
        UNAVAILABLE = "unavailable", "Not available"
        FAILED = "failed", "Detection failed"

    session = models.ForeignKey(UploadSession, on_delete=models.CASCADE, related_name="items")
    position = models.PositiveIntegerField()
    created_at = models.DateTimeField()
    original_filename = models.CharField(max_length=500)
    size_bytes = models.PositiveBigIntegerField(null=True, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    result = models.CharField(max_length=12, choices=Result.choices, default=Result.PENDING)
    message = models.CharField(max_length=500, blank=True)
    imported_at = models.DateTimeField(null=True, blank=True)
    # A part of a Track split (track_split): "kept" is the Track that had the recording, "new" one that the split made.
    # Nullable, not defaulted: a process that does not know the column must still be able to add a row.
    split_role = models.CharField(max_length=4, blank=True, null=True)

    track = models.ForeignKey(Track, null=True, blank=True, on_delete=models.DO_NOTHING, db_constraint=False,
                              related_name="upload_items")
    # As imported.
    title = models.CharField(max_length=255, blank=True)
    artist_name = models.CharField(max_length=255, blank=True)
    album_title = models.CharField(max_length=255, blank=True)
    genre_name = models.CharField(max_length=255, blank=True)
    year = models.PositiveIntegerField(null=True, blank=True)
    category_code = models.CharField(max_length=100, blank=True)
    format = models.CharField(max_length=20, blank=True)
    duration_seconds = models.FloatField(null=True, blank=True)
    duplicate_of = models.PositiveBigIntegerField(
        null=True, blank=True, help_text="A Track that this very file content had been imported as when this file came in.")
    # Stat witnesses (audio_identity.stat_source): which file held which content, without reading it again.
    imported_source = models.JSONField(null=True, blank=True, help_text="This file as it was imported.")
    duplicate_source = models.JSONField(
        null=True, blank=True, help_text="The other Track's file, when it was confirmed to hold the same content.")

    # As the background analyzer last saw it.
    analysis = models.CharField(max_length=8, choices=Analysis.choices, blank=True)
    analysis_outcome = models.CharField(max_length=20, blank=True)
    condition = models.CharField(max_length=12, choices=Condition.choices, blank=True)
    codes = ArrayField(models.CharField(max_length=24), blank=True, default=list)
    summary = models.CharField(max_length=300, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True)
    qualify_attempts = models.PositiveSmallIntegerField(default=0, help_text="Failed tries at writing the result here.")
    retry_at = models.DateTimeField(null=True, blank=True, help_text="When a failed try is made again.")
    hidden_state = models.CharField(max_length=12, choices=Hidden.choices, blank=True)
    hidden = models.JSONField(default=dict, blank=True)

    # As the first complete qualification found it.
    qualified_at = models.DateTimeField(null=True, blank=True)
    original_condition = models.CharField(max_length=12, choices=Condition.choices, blank=True)
    original_codes = ArrayField(models.CharField(max_length=24), blank=True, default=list)
    original_summary = models.CharField(max_length=300, blank=True)
    original_hidden_state = models.CharField(max_length=12, choices=Hidden.choices, blank=True)

    class Meta:
        verbose_name = "Media upload file"
        constraints = [models.UniqueConstraint(fields=["session", "position"], name="upload_item_one_per_position")]
        indexes = [# The date a file is shown, filtered and sorted by (upload_report.DATED).
            models.Index(Coalesce("imported_at", "created_at"), "id", name="upload_item_dated"),
                   models.Index(fields=["condition"], name="upload_item_condition"),
                   models.Index(fields=["sha256"], name="upload_item_sha256")]

    def __str__(self):
        return f"{self.original_filename}: {self.result}"


# ---------------------------------------------------------------
# Rotation weights and new music (roadmap 2.8-A; docs/ROTATION_WEIGHTS.md)
# ---------------------------------------------------------------

def _multiplier(default, label, help_text=""):
    return models.FloatField(label, default=default, validators=[MinValueValidator(0.01), MaxValueValidator(100)],
                             help_text=help_text)


class RotationPolicy(models.Model):
    """Singleton: how strongly weights, rest and newness count when music is chosen. Read by ``rotation_policy.load`` at the start
    of every log build. No row means the defaults."""

    class Promotion(models.TextChoices):
        DISABLED = "disabled", "Off"
        WEIGHTED = "weighted", "Weighted preference: new music is more likely to be drawn"
        TARGETED = "targeted", "Targeted exposure: slots go to new music that still waits for its debut or its spins"
        HYBRID = "hybrid", "Hybrid: targeted exposure, followed by weighted preference"

    weight_0 = _multiplier(0.25, "Weight 0", "Seldom, but never excluded. Ready to Air is what takes a Track off the air.")
    weight_1 = _multiplier(0.5, "Weight 1")
    weight_2 = _multiplier(1.0, "Weight 2", "The neutral weight, and what a new Track gets.")
    weight_3 = _multiplier(1.5, "Weight 3")
    weight_4 = _multiplier(3.0, "Weight 4")
    weight_5 = _multiplier(6.0, "Weight 5")
    never_played_factor = _multiplier(3.0, "Never played", "For a Track that has never aired, until it has.")
    dormant_factor = _multiplier(2.0, "Long dormant", "For a Track that aired before, but not in the last 365 days.")
    new_music_factor = _multiplier(6.0, "New music", "For new music within its window, while promotion is on. It multiplies the "
                                                     "others: new and never played is 6 x 3 = 18 by default.")
    promotion = models.CharField("Promotion", max_length=10, choices=Promotion.choices, default=Promotion.DISABLED)
    window_days = models.PositiveSmallIntegerField(
        "New for (days)", default=30, validators=[MinValueValidator(1), MaxValueValidator(365)],
        help_text="From the first time a Track is Ready to Air.")
    debut_days = models.PositiveSmallIntegerField(
        "First play within (days)", default=7, validators=[MinValueValidator(1), MaxValueValidator(365)])
    target_spins = models.PositiveSmallIntegerField(
        "Target plays", default=3, validators=[MinValueValidator(1), MaxValueValidator(500)],
        help_text="Plays that aired. A Track that was only scheduled does not get closer to its target.")
    target_days = models.PositiveSmallIntegerField(
        "Target period (days)", default=30, validators=[MinValueValidator(1), MaxValueValidator(365)])
    max_share = models.PositiveSmallIntegerField(
        "Largest share for new music (%)", default=20, validators=[MinValueValidator(1), MaxValueValidator(100)],
        help_text="Of a category's slots over the last 7 days. Above it, new music is drawn like any other Track.")
    baseline_at = models.DateTimeField(
        null=True, editable=False, help_text="Tracks from before this moment are not new music, unless an operator enrolls them.")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Rotation Weights and New Music"
        verbose_name_plural = "Rotation Weights and New Music"

    def __str__(self):
        return "Rotation Weights and New Music"

    @property
    def multipliers(self) -> tuple:
        return tuple(getattr(self, f"weight_{level}") for level in range(6))

    def clean(self):
        errors = {}
        for name in [f"weight_{level}" for level in range(6)] + ["never_played_factor", "dormant_factor", "new_music_factor"]:
            value = getattr(self, name)
            if value is not None and not math.isfinite(value):
                errors[name] = "Enter a number."
        for level in range(1, 6):
            low, high = getattr(self, f"weight_{level - 1}"), getattr(self, f"weight_{level}")
            if None not in (low, high) and high < low and f"weight_{level}" not in errors:
                errors[f"weight_{level}"] = f"Must not be less than weight {level - 1}."
        for name in ("debut_days", "target_days"):
            value = getattr(self, name)
            if None not in (value, self.window_days) and value > self.window_days:
                errors[name] = "Must not be longer than a Track is new."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load_or_default(cls):
        return cls.objects.filter(pk=1).first() or cls()

    @classmethod
    def ensure(cls):
        """The row, made at the installation (library.apps): from then on, a Track that is added counts as new music."""
        return cls.objects.get_or_create(pk=1, defaults={"baseline_at": timezone.now()})[0]


class RotationPolicyCategory(models.Model):
    """An exception for one category."""
    policy = models.ForeignKey(RotationPolicy, on_delete=models.CASCADE, default=1, related_name="categories")
    category = models.OneToOneField(Category, on_delete=models.CASCADE, limit_choices_to={"kind__code": "music"})
    excluded = models.BooleanField("No promotion", default=False)
    target_spins = models.PositiveSmallIntegerField("Target plays", null=True, blank=True,
                                                    validators=[MinValueValidator(1), MaxValueValidator(500)])
    max_share = models.PositiveSmallIntegerField("Largest share (%)", null=True, blank=True,
                                                 validators=[MinValueValidator(1), MaxValueValidator(100)])

    class Meta:
        verbose_name = "category exception"

    def __str__(self):
        return str(self.category)


class NewMusicTrack(models.Model):
    """Since when a Track is new music; written once (library.services.new_music). Kept when the Track is deleted, so that
    importing the same recording again does not make it new again."""

    class Origin(models.TextChoices):
        APPROVED = "approved", "First approval"
        CONTINUED = "continued", "Continues or shares with another Track"
        ENROLLED = "enrolled", "Enrolled by an operator"
        KNOWN = "known", "Not new"

    track = models.OneToOneField(Track, null=True, on_delete=models.SET_NULL, related_name="new_music")
    entitlement = models.UUIDField(default=uuid.uuid4, db_index=True, help_text="The same for the copies and the parts of one recording: "
                                                                                "they have one window and one count of plays between them.")
    identities = ArrayField(models.CharField(max_length=64), default=list, help_text="The artist and title it became new with, and "
                                                                                     "those it had when it was deleted.")
    title = models.CharField(max_length=255)
    artist = models.CharField(max_length=255, blank=True)
    origin = models.CharField(max_length=10, choices=Origin.choices)
    started_at = models.DateTimeField(db_index=True)
    ended_at = models.DateTimeField(null=True)
    earlier_plays = ArrayField(models.DateTimeField(), default=list,
                               help_text="When it aired in its window, for plays that no longer belong to this Track.")
    changed_by_name = models.CharField(max_length=150, blank=True)

    class Meta:
        indexes = [GinIndex(fields=["identities"], name="newmusic_identities_gin")]

    def __str__(self):
        return f"{self.artist} - {self.title}"
