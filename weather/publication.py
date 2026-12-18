"""Publish rendered Weather audio through the guarded Library publisher."""

from __future__ import annotations

import fcntl
import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from isadoraair import wx_alert_state
from library.models import Category, Track
from library.services import media_publication

from . import provenance as provenance_mod

PUBLISHABLE_SUFFIXES = (".flac", ".mp3")
log = logging.getLogger(__name__)


class PublicationError(RuntimeError):
    """A Weather publication was refused or its outcome could not be confirmed."""

    def __init__(self, message, *, published=False):
        super().__init__(message)
        self.published = published


@dataclass(frozen=True, slots=True)
class PublicationResult:
    track_id: int
    created: bool
    final_path: Path
    provenance_path: Path | None
    provenance_error: str | None
    audio: dict | None

    @property
    def track(self) -> Track:
        """Read the committed Track when requested, outside the success/CLI handshake."""
        return Track.objects.get(pk=self.track_id)


def destination_lock_path(dest_path: Path) -> Path:
    """The Weather sidecar also held shared by the engine's WxAlert authority."""
    return dest_path.parent / f".{dest_path.name}.publish.lock"


@contextmanager
def _destination_lock(dest_path: Path):
    # Weather publisher and deck-open take this before any generic publication lock.
    fd = os.open(destination_lock_path(dest_path), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _alert_mtime_floor(data_dir: Path) -> int:
    state, _error = wx_alert_state.read_state(wx_alert_state.state_path(data_dir))
    audio = state.get("audio") if state else None
    stamp = audio.get("mtime_ns") if isinstance(audio, dict) else None
    return stamp if type(stamp) is int else 0


def adopt_d4p_analysis(category_code: str) -> bool:
    """Weather media is analyzed with D4-P: give a Weather category with no analysis override the D4-P one.

    Only a blank override is filled in (an operator's explicit choice is kept), it applies to the category's
    next analysis of each track and re-analyzes nothing now.  Returns True when it changed the category."""
    from monitoring.services.config_audit import emit_config_change_event

    with transaction.atomic():
        category = Category.objects.select_for_update().filter(code=category_code).first()
        if category is None or category.analysis_backend is not None:
            return False
        category.analysis_backend = "d4p"
        category.save(update_fields=["analysis_backend"])
        emit_config_change_event(
            category="weather", title=f"Category {category_code}: analysis backend set to D4-P",
            action="update", object_type="library.category", object_id=category.pk, object_name=category_code,
            changed_fields=["analysis_backend"], changes={"analysis_backend": {"old": None, "new": "d4p"}},
            change_source="weather_publication", apply_modes={"analysis_backend": "next_analysis"},
        )
    return True


def publish_weather_asset(
    candidate_path,
    category_code: str,
    filename: str,
    *,
    producer: str = "",
    voice: str = "",
    source_kind: str = "",
    source_age_seconds: float | None = None,
    used_fallback: bool = False,
    alert_family: str | None = None,
) -> PublicationResult:
    """Publish one already-rendered FLAC or MP3, then record best-effort provenance.

    Keep the Weather sidecar across the generic publish and provenance write. The
    generic publisher owns rollback and recovery. The command propagates failures to
    Weather's existing reporting path without sending a second synchronous alert.
    """
    candidate = Path(candidate_path)
    if not candidate.is_file():
        raise PublicationError(f"candidate is not a file: {candidate}")
    suffix = candidate.suffix.lower()
    if suffix not in PUBLISHABLE_SUFFIXES:
        raise PublicationError(f"candidate must be FLAC or MP3 -- got {suffix!r}: {candidate}")
    if Path(filename).name != filename or filename.startswith(".") or Path(filename).suffix.lower() != suffix:
        raise PublicationError(f"destination filename {filename!r} must be a plain name with extension {suffix}")
    if Path(category_code).name != category_code or category_code.startswith(".") or not (
        Category.objects.filter(code=category_code).exists()
    ):
        raise PublicationError(f"no Category exists for {category_code!r}")

    library_root = Path(settings.LIBRARY_ROOT).resolve()
    dest_dir = library_root / category_code
    dest_path = dest_dir / filename
    data_dir = Path(getattr(settings, "WEATHER_DATA_DIR", "/var/lib/isadoraair/weather"))
    try:
        if not candidate.stat().st_size:
            raise PublicationError(f"candidate is empty: {candidate}")
        if dest_dir.resolve() != dest_dir:
            raise PublicationError(f"weather destination category is a symbolic link: {dest_dir}")
        dest_dir.mkdir(parents=True, exist_ok=True)
        adopt_d4p_analysis(category_code)
        with _destination_lock(dest_path):
            floor = _alert_mtime_floor(data_dir) if dest_path == wx_alert_state.audio_path(library_root) else None
            program = producer or f"Weather {category_code}"
            [published] = media_publication.publish([(candidate, dest_path)], program, mtime_after_ns=floor)
            # A confirmed commit can still have a journal. In that case recovery
            # closes the incident after verifying the receipt and waveform.
            try:
                if not media_publication.blocked(dest_path):
                    media_publication.report_success([dest_path], program)
            except Exception:
                log.warning("Weather publication committed but recovery reporting failed for %s",
                            dest_path, exc_info=True)
            provenance_path, provenance_error = None, None
            try:
                provenance_path = provenance_mod.write_provenance(
                    data_dir, category_code=category_code, filename=filename, final_path=dest_path,
                    producer=producer, generated_at=timezone.now().isoformat().replace("+00:00", "Z"),
                    voice=voice, source_kind=source_kind, source_age_seconds=source_age_seconds,
                    used_fallback=used_fallback, alert_family=alert_family,
                )
            except Exception as exc:
                provenance_error = str(exc)
            return PublicationResult(
                track_id=published["track_id"], created=published["created"], final_path=dest_path,
                provenance_path=provenance_path, provenance_error=provenance_error, audio=published.get("audio"),
            )
    except media_publication.PublicationFailed as exc:
        status = "publication not confirmed" if exc.published is None else "publication refused"
        raise PublicationError(f"{status} for {dest_path} ({exc.stage}): {exc}", published=exc.published) from exc
    except OSError as exc:
        raise PublicationError(f"could not access Weather publication files for {dest_path}: {exc}") from exc
