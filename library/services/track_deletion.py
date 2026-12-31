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
from datetime import timedelta
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, DatabaseError, OperationalError, ProgrammingError, connections, transaction
from django.db.models.signals import post_delete, pre_delete
from django.utils import timezone

from library.services import source_paths, waveform_cache

log = logging.getLogger(__name__)
_WITNESS_UNAVAILABLE, _NOT_LOOKED_AT = object(), object()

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


# ------------------------------------------------------------------ what became of the file

#: Another try may help, a bounded number of times. Everything else is decided at once.
TEMPORARY = ("retained_recent", "retained_busy", "failed", "retained_unverified")
#: Seconds from one try to the next; after the last one an operator has to look.
RETRY_SECONDS = (60, 300, 900, 3600, 21600)
#: A request that ended between its commit and its cleanup is taken up after this long.
INTERRUPTED_SECONDS = 120
#: Settled notes are kept this long.
KEEP_SETTLED_DAYS = 90

DELETED, MISSING, PENDING, KEPT, FAILED = "deleted", "missing", "pending", "retained", "failed"
OUTCOMES = {"removed": DELETED, "missing": MISSING, "pending": PENDING, "failed": FAILED}
REASONS = {
    "retained_recent": "it was changed within the last minute and may be a delivery in progress",
    "retained_busy": "another operation is using the same path",
    "retained_unverified": "it could not be checked that it is the same file",
    "retained_replaced": "another file has taken its place since",
    "retained_live_owner": "another Track uses it",
    "retained_shared": "it has more than one name on the disk",
    "retained_in_use": "a sound effects cart plays it",
    "retained_invalid_path": "its stored path is not a plain path on this system",
    "managed": "another part of the system owns it and removes it itself",
    "not_requested": "removing it was not asked for",
}


@dataclass
class SourceCleanup:
    """Observable result of one requested source-media removal. ``retry``: it is tried again by the background analyzer."""

    path: Path | None
    status: str = "not_requested"
    error: str = ""
    retry: bool = False
    record_id: int | None = None
    track: bool = True                                   # False: the file had no Track

    @property
    def done(self) -> bool:
        return self.outcome in (DELETED, MISSING)

    @property
    def outcome(self) -> str:
        """``deleted``, ``missing``, ``pending``, ``retained`` or ``failed``: the same five on every page."""
        if self.path is None:
            return MISSING
        # A refused removal says so at once, although it is tried again, too.
        return PENDING if self.retry and self.status != "failed" else OUTCOMES.get(self.status, KEPT)

    @property
    def message(self) -> str:
        """What an operator is told, after the Track is gone."""
        outcome = self.outcome
        if outcome == DELETED:
            return "Track and audio file deleted." if self.track else "Audio file deleted."
        if outcome == MISSING:
            return "Track deleted. There was no audio file any more." if self.track else "The file was already gone."
        gone, name = ("Track deleted, but its audio file", "Track deleted. Its audio file") if self.track else ("The file",) * 2
        listed = " Library Reconciliation lists it." if self.record_id is not None else ""
        if outcome == PENDING:
            why = REASONS.get(self.status, "")
            return (f"{name} is still there{': ' + why if why else ''}. It is removed automatically within a few minutes, if nothing "
                    f"changes it.{' Library Reconciliation lists it until then.' if listed else ''}")
        if outcome == FAILED:
            again = " It is tried again a few times." if self.retry else ""
            return f"{gone} could not be removed ({self.error or 'unknown error'}).{again}{listed}"
        return f"{gone} was kept: {REASONS.get(self.status, self.status)}.{listed}"


def _remove(path: Path, witness, *, using: str, grace: bool, lock_timeout_ms: int | None, keep_shared: bool) -> tuple:
    """``(status, reason)``: remove exactly the file ``witness`` names, or say why it stays. Raises only what unlinking raises."""
    canonical = _validated_source_identity(path)
    if canonical is None:
        return "retained_invalid_path", "not_canonical_absolute"

    def decide_and_unlink() -> tuple:
        """Runs holding the path's registration lock: no Track registration of this path is in flight."""
        from library.models import FXCart, Track

        current_witness = _source_witness(path)
        if current_witness is _WITNESS_UNAVAILABLE:
            return "retained_unverified", "identity_unavailable"
        if current_witness is None:
            return "missing", ""
        # Under the path lock a registration either committed (visible here) or has not begun (it waits
        # for this transaction, then finds the file gone or decides for itself).
        if Track._base_manager.using(using).filter(filepath=str(canonical)).exists():
            return "retained_live_owner", "path_owned_by_track"
        if witness is _WITNESS_UNAVAILABLE:
            return "retained_unverified", "identity_unavailable"
        if witness is None or current_witness != witness:
            return "retained_replaced", "changed_since_delete"
        if grace and _now_ns() - current_witness[4] < SOURCE_FRESHNESS_GRACE_SECONDS * 1_000_000_000:
            return "retained_recent", "changed_within_grace"
        if FXCart._base_manager.using(using).filter(filepath=str(canonical)).exists():
            return "retained_in_use", "path_used_by_cart"
        if keep_shared and path.lstat().st_nlink != 1:
            return "retained_shared", "hard_linked"
        if _source_witness(path) != witness:
            return "retained_replaced", "changed_before_unlink"
        path.unlink()
        return "removed", ""

    try:
        with transaction.atomic(using=using):
            try:
                source_paths.acquire(canonical, using, timeout_ms=source_paths.CLEANUP_LOCK_TIMEOUT_MS
                                     if lock_timeout_ms is None else lock_timeout_ms)
            except OperationalError as exc:
                raise _PathBusy from exc
            return decide_and_unlink()
    except _PathBusy:
        return "retained_busy", "path_lock_timeout"
    except FileNotFoundError:
        return "missing", ""


# ------------------------------------------------------------------ the durable note of it

def _records(using):
    from library.models import DeletedTrackFile
    return DeletedTrackFile._base_manager.using(using)


def _note(rows, using) -> list:
    """Write ``rows`` (field values) in the caller's transaction. None for each if the table is not there yet: a command that
    runs while an update is between its code and its migration deletes as before."""
    from library.models import DeletedTrackFile
    now = timezone.now()
    made = [DeletedTrackFile(created_at=now, next_attempt_at=now + timedelta(seconds=INTERRUPTED_SECONDS), **row) for row in rows]
    try:
        with transaction.atomic(using=using):
            _records(using).bulk_create(made, batch_size=500)
    except ProgrammingError:
        log.warning("track_cleanup: no durable note of %s deletion(s) could be kept yet", len(made))
        return [None] * len(made)
    return [row.pk for row in made]


def _described(path, witness, track_id, *, title="", artist="", grace=True, waveform=False, by="", origin="track") -> dict:
    return {"origin": origin, "deleted_track_id": track_id, "title": (title or "")[:500], "artist": (artist or "")[:500],
            "filepath": str(path), "witness": list(witness) if isinstance(witness, tuple) else None, "grace": grace,
            "waveform": waveform, "requested_by_name": (by or "")[:150]}


def _settle(record_id, status, error, using, *, attempts=1) -> bool:
    """Write what one try gave. True if there will be another."""
    from library.models import DeletedTrackFile
    S, now, error = DeletedTrackFile.State, timezone.now(), (error or "")[:64]
    again = status in TEMPORARY and attempts <= len(RETRY_SECONDS)
    if again and status == "retained_unverified":
        again = _records(using).filter(pk=record_id, witness__isnull=False).exists()
    values = {"outcome": status, "error": error, "attempts": attempts}
    if again:
        # A recent file is tried again as soon as its minute is over: the waiting time is never less than that.
        values.update(state=S.PENDING, next_attempt_at=now + timedelta(seconds=RETRY_SECONDS[attempts - 1]))
    elif status in ("removed", "missing", "retained_live_owner"):
        values.update(state=S.DONE, next_attempt_at=None, settled_at=now)
    else:
        values.update(state=S.ATTENTION, next_attempt_at=None)
    _records(using).filter(pk=record_id).exclude(state=S.DONE).update(**values)
    return again


def _schedule_source_cleanup(
    path: Path | None,
    result: SourceCleanup,
    using: str,
    *,
    track_id,
    on_error=None,
    on_done=None,
    grace: bool = True,
    lock_timeout_ms: int | None = None,
    witness=_NOT_LOOKED_AT,
    keep_shared: bool = False,
) -> None:
    """Remove ``path`` after the caller's transaction has committed. ``result.record_id``: the note of it, if there is one."""
    if path is None:
        return
    scheduled_witness = _source_witness(path) if witness is _NOT_LOOKED_AT else witness
    result.status = "pending"
    name = path.name

    def remove() -> None:
        failure = None
        try:
            result.status, reason = _remove(path, scheduled_witness, using=using, grace=grace,
                                            lock_timeout_ms=lock_timeout_ms, keep_shared=keep_shared)
        except Exception as exc:
            result.status, reason, failure = "failed", type(exc).__name__, exc
        result.error = reason if result.status == "failed" else ""
        if result.status not in ("removed", "missing"):
            _log_cleanup(logging.ERROR if failure else logging.WARNING, track_id=track_id, operation="source_unlink",
                         outcome=result.status, name=name, error=reason)
        if result.record_id is not None:
            try:
                result.retry = _settle(result.record_id, result.status, reason, using)
            except Exception as exc:                     # the note says pending, and the next look finds what is so
                result.retry = result.status not in ("removed", "missing")
                _log_cleanup(logging.ERROR, track_id=track_id, operation="cleanup_note", outcome="failed", name=name,
                             error=type(exc).__name__)
        for tell in ((lambda: on_error(path, failure)) if failure and on_error else None, on_done and (lambda: on_done(result))):
            if tell:
                try:
                    tell()
                except Exception as reporter_exc:
                    _log_cleanup(logging.ERROR, track_id=track_id, operation="source_failure_report",
                                 outcome="failed", name=name, error=type(reporter_exc).__name__)

    transaction.on_commit(remove, using=using, robust=True)


def delete_track(track, *, remove_source: bool, on_source_error=None, source_grace: bool = True,
                 cleanup_lock_timeout: float | None = None, requested_by: str = "", on_done=None) -> SourceCleanup:
    """Delete one Track and register intended source cleanup after commit.

    ``source_grace=False`` is for a caller that itself created the source file moments ago and owns its
    path (the dedication render's abandoned audio); everyone else keeps recently changed audio.
    ``cleanup_lock_timeout`` (seconds) shortens the after-commit waits for the source path's lock and the
    waveform cache's lock (otherwise ``source_paths.CLEANUP_LOCK_TIMEOUT_MS`` and the cache's own default), for
    a caller answering an HTTP request; a cleanup that gives up retains its file, as on any other timeout.

    What is to be removed is noted in the deleting transaction (``DeletedTrackFile``). If this process ends before the
    cleanup, or the file cannot be removed yet, ``run_due`` does it later. ``on_done(result)`` is told the final result."""
    using = track._state.db or DEFAULT_DB_ALIAS
    track_id = track.pk
    source = Path(track.filepath) if remove_source and track.filepath else None
    externally_owned = _publication_owns_source(track_id, using)
    result = SourceCleanup(source)
    if cleanup_lock_timeout is not None:
        track._cleanup_lock_timeout = cleanup_lock_timeout          # read by the post_delete waveform handler
    with transaction.atomic(using=using):
        facts = None
        if source is not None and not externally_owned:
            witness = _source_witness(source)
            facts = _described(source, witness, track_id, title=track.title, artist=track.artist.name if track.artist_id else "",
                               grace=source_grace, by=requested_by, waveform=_own_waveform(track_id, track.waveform_path))
        track.delete(using=using)
        if facts is not None:
            [result.record_id] = _note([facts], using)
            _schedule_source_cleanup(
                source,
                result,
                using,
                track_id=track_id,
                on_error=on_source_error,
                on_done=on_done,
                grace=source_grace,
                lock_timeout_ms=None if cleanup_lock_timeout is None else int(cleanup_lock_timeout * 1000),
                witness=witness,
            )
        elif source is not None:
            result.status = "managed"
        if facts is None and on_done is not None:
            transaction.on_commit(lambda: on_done(result), using=using, robust=True)
    return result


def _own_waveform(track_id, recorded) -> bool:
    """Whether the waveform the Track names is the one that belongs to it (``schedule_waveform_cleanup`` keeps any other)."""
    return recorded is not None and (not recorded or Path(recorded) == _canonical_waveform(track_id))


def delete_tracks(queryset, *, remove_sources: bool, on_source_error=None, source_grace: bool = True,
                  requested_by: str = "") -> list[SourceCleanup]:
    """Delete a queryset as one transaction, with per-row after-commit cleanup."""
    using = queryset.db
    rows = list(queryset.values_list("pk", "filepath", "title", "artist__name", "waveform_path"))
    owned = set()
    if rows:
        publication = _publication_model()
        if publication is not None:
            owned = set(
                publication._base_manager.using(using)
                .filter(track_id__in=[row[0] for row in rows])
                .values_list("track_id", flat=True)
            )
    results = [SourceCleanup(Path(row[1]) if remove_sources and row[1] else None) for row in rows]
    with transaction.atomic(using=using):
        wanted = [(row, result, _source_witness(result.path)) for row, result in zip(rows, results)
                  if result.path is not None and row[0] not in owned]
        queryset.delete()
        noted = _note([_described(result.path, witness, row[0], title=row[2], artist=row[3], grace=source_grace, by=requested_by,
                                  waveform=_own_waveform(row[0], row[4])) for row, result, witness in wanted], using)
        for (row, result, witness), record_id in zip(wanted, noted):
            result.record_id = record_id
            _schedule_source_cleanup(result.path, result, using, track_id=row[0], on_error=on_source_error,
                                     grace=source_grace, witness=witness)
        for row, result in zip(rows, results):
            if result.path is not None and row[0] in owned:
                result.status = "managed"
    return results


# ------------------------------------------------------------------ what is still to be done

def run_due(limit: int = 25, *, using: str = DEFAULT_DB_ALIAS) -> int:
    """Try again what is due (the background analyzer calls this). Each file in its own transaction; never raises for one."""
    from library.models import DeletedTrackFile
    S, done = DeletedTrackFile.State, 0
    due = list(_records(using).filter(state=S.PENDING, next_attempt_at__lte=timezone.now()).order_by("next_attempt_at")
               .values_list("pk", flat=True)[:limit])
    for pk in due:
        try:
            done += _retry(pk, using)
        except Exception as exc:
            if not connections[using].is_usable():
                raise
            _log_cleanup(logging.ERROR, track_id="-", operation="cleanup_retry", outcome="failed", name=f"note {pk}",
                         error=type(exc).__name__)
    return done


def _retry(pk, using) -> int:
    from library.models import DeletedTrackFile, Track
    from library.services import library_audit
    with transaction.atomic(using=using):
        row = (_records(using).select_for_update(skip_locked=True)
               .filter(pk=pk, state=DeletedTrackFile.State.PENDING, next_attempt_at__lte=timezone.now()).first())
        if row is None:
            return 0
        path, attempts = Path(row.filepath), row.attempts + 1
        witness = tuple(row.witness) if row.witness else _WITNESS_UNAVAILABLE
        if row.origin == DeletedTrackFile.Origin.TRACK and row.waveform \
                and not Track._base_manager.using(using).filter(pk=row.deleted_track_id).exists():
            # The process that deleted the Track may have ended before this, too. Usually it is long gone.
            _remove_waveform_after_commit(row.deleted_track_id, _canonical_waveform(row.deleted_track_id), using=using, lock_timeout=1.0)
        try:
            status, reason = _remove(path, witness, using=using, grace=row.grace, lock_timeout_ms=1000,
                                     keep_shared=row.origin == DeletedTrackFile.Origin.FILE)
        except Exception as exc:
            if isinstance(exc, DatabaseError):
                raise
            status, reason = "failed", type(exc).__name__
        again = _settle(pk, status, reason, using, attempts=attempts)
        removed = status in ("removed", "missing")
        _log_cleanup(logging.INFO if removed else logging.WARNING, track_id=row.deleted_track_id or "-", operation="source_retry",
                     outcome=status, name=path.name, error=reason)
        if not again and not removed and status != "retained_live_owner":
            library_audit.record("track_cleanup.kept", user=None, outcome=status, level="warning",
                                 title=f"The audio file of deleted Track {row.deleted_track_id or ''} was kept: {path.name}"[:200],
                                 detail={"file": library_audit.library_relative(path), "track_id": row.deleted_track_id,
                                         "reason": REASONS.get(status, reason), "attempts": attempts})
    return 1


def _same_file(witness, current) -> bool:
    return isinstance(current, tuple) and bool(witness) and tuple(witness) == current


def tidy(*, using: str = DEFAULT_DB_ALIAS) -> None:
    """Forget what was settled long ago, and settle what settled itself: the file is gone, or a Track has it again. Never raises
    for the caller's work."""
    from library.models import DeletedTrackFile, Track
    S, now = DeletedTrackFile.State, timezone.now()
    try:
        _records(using).filter(state=S.DONE, settled_at__lt=now - timedelta(days=KEEP_SETTLED_DAYS)).delete()
        for pk, filepath in _records(using).filter(state=S.ATTENTION).values_list("pk", "filepath")[:500]:
            outcome = ""
            if Track._base_manager.using(using).filter(filepath=filepath).exists():
                outcome = "retained_live_owner"
            elif _source_witness(Path(filepath)) is None:
                outcome = "missing"
            if outcome:
                _records(using).filter(pk=pk, state=S.ATTENTION).update(state=S.DONE, outcome=outcome, settled_at=now)
    except (DatabaseError, OSError) as exc:
        if not connections[using].is_usable():
            raise
        log.warning("track_cleanup: old notes could not be tidied (%s)", type(exc).__name__)


def open_notes(*, using: str = DEFAULT_DB_ALIAS) -> list:
    """The files of deleted Tracks that are still there, newest first: ``(row, exact)``. ``exact``: it is the very file that was
    to be deleted. Files a Track has again are left out."""
    from library.models import DeletedTrackFile, Track
    rows = list(_records(using).exclude(state=DeletedTrackFile.State.DONE).order_by("-created_at")[:500])
    taken = set(Track._base_manager.using(using).filter(filepath__in=[row.filepath for row in rows]).values_list("filepath", flat=True))
    found = []
    for row in rows:
        current = _source_witness(Path(row.filepath))
        if row.filepath not in taken and current is not None:
            found.append((row, _same_file(row.witness, current)))
    return found


def left_behind(path, *, using: str = DEFAULT_DB_ALIAS):
    """The open note about exactly this file, if it is what is left of a deleted Track."""
    from library.models import DeletedTrackFile
    current = _source_witness(Path(path))
    try:
        with transaction.atomic(using=using):
            rows = list(_records(using).filter(filepath=str(path)).exclude(state=DeletedTrackFile.State.DONE).order_by("-created_at"))
    except ProgrammingError:                             # an update is between its code and its migration
        return None
    return next((row for row in rows if _same_file(row.witness, current)), None)


def decide(pk, *, keep: bool, by: str, using: str = DEFAULT_DB_ALIAS) -> bool:
    """An operator's answer about one of ``open_notes``: keep the file for good, or try again now. False if it is settled."""
    from library.models import DeletedTrackFile
    from library.services import analysis_jobs
    S, now = DeletedTrackFile.State, timezone.now()
    with transaction.atomic(using=using):
        row = _records(using).select_for_update().filter(pk=pk).exclude(state=S.DONE).first()
        if row is None:
            return False
        if keep:
            values = {"state": S.DONE, "outcome": "kept", "settled_at": now, "settled_by_name": by[:150], "next_attempt_at": None}
        else:
            values = {"state": S.PENDING, "attempts": 0, "next_attempt_at": now}
            analysis_jobs.wake()
        _records(using).filter(pk=pk).update(**values)
    return True


def remove_unregistered_source(path, *, using: str = DEFAULT_DB_ALIAS, source_grace: bool = True, expected=None,
                               requested_by: str = "", on_done=None) -> SourceCleanup:
    """Remove a media file that no Track owns, with exactly the safeguards of Track deletion.

    The removal runs after the caller's transaction commits, under the path's registration lock: a Track that
    registered the path meanwhile keeps it (``retained_live_owner``), a file
    replaced or changed since this call is kept (``retained_replaced``), a
    recently changed one is kept (``retained_recent``), a file with more than one name is kept
    (``retained_shared``), and a non-canonical or symlinked path is refused (``retained_invalid_path``). It is
    noted and tried again like the file of a deleted Track. ``expected``: the witness (``source_witness``) of the
    file that is meant, if the caller took one. The returned result's ``status`` is final once the transaction
    has committed.
    """
    source = Path(path)
    result = SourceCleanup(source, track=False)
    witness = _source_witness(source) if expected is None else tuple(expected)
    with transaction.atomic(using=using):
        [result.record_id] = _note([_described(source, witness, None, grace=source_grace, by=requested_by, origin="file")], using)
        _schedule_source_cleanup(source, result, using, track_id="-", grace=source_grace, witness=witness, keep_shared=True,
                                 on_done=on_done)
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
