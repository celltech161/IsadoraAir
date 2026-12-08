"""Commit-safe cleanup for ordinary library Track deletion workflows.

The database row is the authority.  Waveform and source-media bytes are
removed only after its deletion commits, so PROTECT failures and transaction
rollbacks cannot destroy a still-live Track's files.

Active Messages publications are deliberately different: that domain owns
its immutable audio and waveform through its evidence-preserving quarantine
workflow.  Its durable Track-id snapshot tells the shared waveform receiver
to leave those bytes to Active Messages even after Django nulls the live FK.
"""
from __future__ import annotations

import logging
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, OperationalError, transaction
from django.db.models.signals import post_delete, pre_delete

from library.services import source_paths, waveform_cache

log = logging.getLogger(__name__)
_WITNESS_UNAVAILABLE = object()

#: Source audio changed this recently is kept, not unlinked.  An outside program (the syndicated ingest
#: scripts) exposes a delivered file at its final path seconds before ``sync_track_file`` registers its
#: Track; nothing in this application can coordinate with that interval, so a recently changed file is
#: treated as possibly mid-delivery and left for reconciliation.  An orphaned file is recoverable media
#: clutter; an unlinked delivery is not.  Callers that created the file themselves opt out.
SOURCE_FRESHNESS_GRACE_SECONDS = 60


def _now_ns() -> int:
    return time.time_ns()


def _log_cleanup(level, *, track_id, operation, outcome, name, error=None) -> None:
    """One actionable line per skipped or failed post-commit cleanup.

    The Track row is gone by now (``db_deleted=true`` always), so the line carries what an operator needs
    to find the file: the Track id, the operation, the base name (not the full path), the outcome
    (``failed`` or an intentional ``retained_*``) and the exception category.  Names are repr-quoted."""
    log.log(
        level,
        "track_cleanup track_id=%s operation=%s db_deleted=true outcome=%s file=%r error=%s",
        track_id, operation, outcome, name, error or "-",
    )


@dataclass
class SourceCleanup:
    """Observable result of one requested source-media removal."""

    path: Path | None
    status: str = "not_requested"
    error: str = ""


def _source_witness(path: Path) -> tuple[int, int, int, int, int, int] | None | object:
    """Identity of exactly this directory entry, without following symlinks."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return _WITNESS_UNAVAILABLE
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        stat.S_IFMT(info.st_mode),
    )


def _validated_source_identity(path: Path) -> Path | None:
    """Return the canonical source identity, or None for an unsafe alias.

    Track ingestion records resolved absolute paths.  Refusing relative paths,
    ``..`` spellings and symlink aliases keeps the indexed ownership query an
    exact identity check instead of an unbounded prefix/whole-library scan.
    """
    if not path.is_absolute():
        return None
    try:
        canonical = path.resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    return canonical if canonical == path else None


def _publication_model():
    try:
        return apps.get_model("active_messages", "ActiveBroadcastPublication")
    except LookupError:
        return None


def _publication_owns_source(track_id: int, using: str) -> bool:
    """A live publication owns its Track's immutable source audio."""
    publication = _publication_model()
    return bool(
        publication is not None
        and publication._base_manager.using(using).filter(track_id=track_id).exists()
    )


def _publication_owns_waveform(track_id: int, using: str) -> bool:
    """A publication snapshot owns waveform retirement after its FK is NULL."""
    publication = _publication_model()
    return bool(
        publication is not None
        and publication._base_manager.using(using).filter(track_id_snapshot=track_id).exists()
    )


def _canonical_waveform(track_id: int) -> Path:
    return waveform_cache.canonical_path(
        Path(getattr(settings, "WAVEFORMS_DIR", "/srv/isadoraair/waveforms")),
        track_id,
    )


def _remove_waveform_after_commit(
    track_id: int,
    target: Path,
    *,
    using: str,
    preserve_file=False,
    lock_timeout=None,
) -> None:
    try:
        waveform_cache.remove(
            track_id,
            path=target,
            track_deleted=True,
            preserve_file=preserve_file,
            using=using,
            **({} if lock_timeout is None else {"lock_timeout": lock_timeout}),
        )
    except Exception as exc:
        _log_cleanup(
            logging.ERROR, track_id=track_id, operation="waveform_remove", outcome="failed",
            name=target.name, error=type(exc).__name__,
        )


def capture_waveform_cleanup(sender, instance, using, **kwargs) -> None:
    """Capture a deferred waveform_path while the Track row still exists."""
    recorded = instance.__dict__.get("waveform_path")
    if "waveform_path" not in instance.__dict__:
        try:
            recorded = (
                sender._base_manager.using(using)
                .filter(pk=instance.pk)
                .values_list("waveform_path", flat=True)
                .first()
            )
        except Exception as exc:
            recorded = None
            log.error(
                "Track %s waveform cleanup metadata could not be captured (%s)",
                instance.pk,
                type(exc).__name__,
            )
    instance._deletion_waveform_path = recorded


def schedule_waveform_cleanup(sender, instance, using, **kwargs) -> None:
    """Track ``post_delete``: remove only its canonical cache after commit."""
    if _publication_owns_waveform(instance.pk, using):
        return

    track_id = instance.pk
    canonical = _canonical_waveform(track_id)
    recorded = getattr(instance, "_deletion_waveform_path", instance.__dict__.get("waveform_path"))
    if recorded is None:
        _log_cleanup(logging.ERROR, track_id=track_id, operation="waveform_remove",
                     outcome="retained_unverified", name=canonical.name, error="waveform_path_not_captured")
        preserve_file = True
    elif recorded and Path(recorded) != canonical:
        # Never follow an unexpected database pathname during deletion.  The
        # canonical cache is also retained: the inconsistency needs operator
        # review rather than a guess about which file belongs to this Track.
        _log_cleanup(logging.ERROR, track_id=track_id, operation="waveform_remove",
                     outcome="retained_unexpected_path", name=canonical.name, error="waveform_path_not_canonical")
        preserve_file = True
    else:
        preserve_file = False
    lock_timeout = getattr(instance, "_cleanup_lock_timeout", None)     # delete_track(cleanup_lock_timeout=)

    transaction.on_commit(
        lambda: _remove_waveform_after_commit(
            track_id,
            canonical,
            using=using,
            preserve_file=preserve_file,
            lock_timeout=lock_timeout,
        ),
        using=using,
        robust=True,
    )


def register_signals() -> None:
    from library.models import Track

    pre_delete.connect(
        capture_waveform_cleanup,
        sender=Track,
        dispatch_uid="library_track_waveform_cleanup_capture_before_delete",
        weak=False,
    )
    post_delete.connect(
        schedule_waveform_cleanup,
        sender=Track,
        dispatch_uid="library_track_waveform_cleanup_after_commit",
        weak=False,
    )


class _PathBusy(Exception):
    """The source path's registration lock was not obtained within the cleanup's bounded wait."""


def _schedule_source_cleanup(
    path: Path | None,
    result: SourceCleanup,
    using: str,
    *,
    track_id: int,
    on_error=None,
    grace: bool = True,
    lock_timeout_ms: int | None = None,
) -> None:
    if path is None:
        return
    canonical = _validated_source_identity(path)
    scheduled_witness = _source_witness(path)
    result.status = "pending"

    name = path.name

    def retain(status: str, reason: str) -> None:
        result.status = status
        _log_cleanup(logging.WARNING, track_id=track_id, operation="source_unlink",
                     outcome=status, name=name, error=reason)

    def decide_and_unlink() -> None:
        """Runs holding the path's registration lock: no Track registration of this path is in flight."""
        current_witness = _source_witness(path)
        if current_witness is _WITNESS_UNAVAILABLE or scheduled_witness is _WITNESS_UNAVAILABLE:
            return retain("retained_unverified", "identity_unavailable")
        if current_witness is None:
            result.status = "missing"
            return
        if scheduled_witness is None or current_witness != scheduled_witness:
            return retain("retained_replaced", "changed_since_delete")
        if grace and _now_ns() - current_witness[4] < SOURCE_FRESHNESS_GRACE_SECONDS * 1_000_000_000:
            return retain("retained_recent", "changed_within_grace")
        from library.models import Track

        # Under the path lock a registration either committed (visible here) or has not begun (it waits
        # for this transaction, then finds the file gone or decides for itself).
        if Track._base_manager.using(using).filter(filepath=str(canonical)).exists():
            return retain("retained_live_owner", "path_owned_by_track")
        if _source_witness(path) != scheduled_witness:
            return retain("retained_replaced", "changed_before_unlink")
        path.unlink()
        result.status = "removed"

    def remove() -> None:
        try:
            if canonical is None:
                return retain("retained_invalid_path", "not_canonical_absolute")
            try:
                with transaction.atomic(using=using):
                    try:
                        source_paths.acquire(canonical, using, timeout_ms=source_paths.CLEANUP_LOCK_TIMEOUT_MS
                                             if lock_timeout_ms is None else lock_timeout_ms)
                    except OperationalError as exc:
                        raise _PathBusy from exc
                    decide_and_unlink()
            except _PathBusy:
                retain("retained_busy", "path_lock_timeout")
        except FileNotFoundError:
            result.status = "missing"
        except Exception as exc:
            result.status = "failed"
            result.error = type(exc).__name__
            _log_cleanup(logging.ERROR, track_id=track_id, operation="source_unlink", outcome="failed",
                         name=name, error=result.error)
            if on_error is not None:
                try:
                    on_error(path, exc)
                except Exception as reporter_exc:
                    _log_cleanup(logging.ERROR, track_id=track_id, operation="source_failure_report",
                                 outcome="failed", name=name, error=type(reporter_exc).__name__)

    transaction.on_commit(remove, using=using, robust=True)


def delete_track(track, *, remove_source: bool, on_source_error=None, source_grace: bool = True,
                 cleanup_lock_timeout: float | None = None) -> SourceCleanup:
    """Delete one Track and register intended source cleanup after commit.

    ``source_grace=False`` is for a caller that itself created the source file moments ago and owns its
    path (the dedication render's abandoned audio); everyone else keeps recently changed audio.
    ``cleanup_lock_timeout`` (seconds) shortens the after-commit waits for the source path's lock and the
    waveform cache's lock (otherwise ``source_paths.CLEANUP_LOCK_TIMEOUT_MS`` and the cache's own default), for
    a caller answering an HTTP request; a cleanup that gives up retains its file, as on any other timeout."""
    using = track._state.db or DEFAULT_DB_ALIAS
    track_id = track.pk
    source = Path(track.filepath) if remove_source and track.filepath else None
    externally_owned = _publication_owns_source(track_id, using)
    result = SourceCleanup(source)
    if cleanup_lock_timeout is not None:
        track._cleanup_lock_timeout = cleanup_lock_timeout          # read by the post_delete waveform handler
    with transaction.atomic(using=using):
        track.delete(using=using)
        if source is not None and not externally_owned:
            _schedule_source_cleanup(
                source,
                result,
                using,
                track_id=track_id,
                on_error=on_source_error,
                grace=source_grace,
                lock_timeout_ms=None if cleanup_lock_timeout is None else int(cleanup_lock_timeout * 1000),
            )
    return result


def delete_tracks(queryset, *, remove_sources: bool, on_source_error=None, source_grace: bool = True) -> list[SourceCleanup]:
    """Delete a queryset as one transaction, with per-row after-commit cleanup."""
    using = queryset.db
    rows = list(queryset.values_list("pk", "filepath"))
    owned = set()
    if rows:
        publication = _publication_model()
        if publication is not None:
            owned = set(
                publication._base_manager.using(using)
                .filter(track_id__in=[track_id for track_id, _filepath in rows])
                .values_list("track_id", flat=True)
            )
    results = [
        SourceCleanup(Path(filepath) if remove_sources and filepath else None)
        for _track_id, filepath in rows
    ]
    with transaction.atomic(using=using):
        queryset.delete()
        for (track_id, _filepath), result in zip(rows, results):
            if result.path is not None and track_id not in owned:
                _schedule_source_cleanup(
                    result.path,
                    result,
                    using,
                    track_id=track_id,
                    on_error=on_source_error,
                    grace=source_grace,
                )
    return results


def remove_unregistered_source(path, *, using: str = DEFAULT_DB_ALIAS, source_grace: bool = True) -> SourceCleanup:
    """Remove a media file that no Track owns, with exactly the safeguards of Track deletion.

    2.1-B Release D (D5): an unregistered Aircheck recording file is deleted
    through this, never by a bare unlink. The removal runs after the caller's
    transaction commits, under the path's registration lock: a Track that
    registered the path meanwhile keeps it (``retained_live_owner``), a file
    replaced or changed since this call is kept (``retained_replaced``), a
    recently changed one is kept (``retained_recent``), and a non-canonical or
    symlinked path is refused (``retained_invalid_path``). The returned
    result's ``status`` is final once the transaction has committed.
    """
    source = Path(path)
    result = SourceCleanup(source)
    _schedule_source_cleanup(source, result, using, track_id="-", grace=source_grace)
    return result


def source_witness(path) -> tuple | None:
    """The identity ``locked_source_removal`` compares (device, inode, size, mtime, ctime, file type), or None.

    Raises OSError when the entry cannot be examined; never follows a final symlink."""
    witness = _source_witness(Path(path))
    if witness is _WITNESS_UNAVAILABLE:
        raise OSError("source identity unavailable")
    return witness


def locked_source_removal(path, expected, *, using: str = DEFAULT_DB_ALIAS, grace: bool = True,
                          perform: bool = True) -> str:
    """Decide -- and with ``perform`` carry out -- the removal of one source bound to an expected identity.

    2.1-B Release D corrections (D5.2/D5.3): the caller already holds the path's registration lock
    (``source_paths.acquire``) in its open transaction, so no Track registration of the path is in flight, and
    records the returned decision in that same transaction. ``expected`` is the witness (``source_witness``)
    of the exact file the caller verified earlier; a file that is not exactly that entry is never removed. The
    safeguards are this module's: a recently changed file and a path a Track now owns are kept, a non-canonical
    path is refused. In addition a file with more than one name (a hard link: shared physical media) is kept.

    Returns ``removed``; ``eligible`` (``perform=False`` and every check passed); ``missing`` (no entry at the
    path); ``failed`` (the unlink itself raised); or a ``retained_*`` refusal: ``invalid_path``,
    ``unverified``, ``replaced``, ``recent``, ``live_owner``, ``shared``."""
    from library.models import Track

    source = Path(path)
    canonical = _validated_source_identity(source)
    if canonical is None:
        return "retained_invalid_path"
    expected = tuple(expected) if isinstance(expected, (list, tuple)) else None
    current = _source_witness(source)
    if current is _WITNESS_UNAVAILABLE or expected is None or len(expected) != 6:
        return "retained_unverified"
    if current is None:
        return "missing"
    if current != expected:
        return "retained_replaced"
    if grace and _now_ns() - current[4] < SOURCE_FRESHNESS_GRACE_SECONDS * 1_000_000_000:
        return "retained_recent"
    if Track._base_manager.using(using).filter(filepath=str(canonical)).exists():
        return "retained_live_owner"
    try:
        if source.lstat().st_nlink != 1:
            return "retained_shared"
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "retained_unverified"
    if not perform:
        return "eligible"
    if _source_witness(source) != expected:
        return "retained_replaced"
    try:
        source.unlink()
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        _log_cleanup(logging.ERROR, track_id="-", operation="source_unlink", outcome="failed", name=source.name,
                     error=type(exc).__name__)
        return "failed"
    return "removed"
