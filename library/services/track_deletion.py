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
import os
import stat
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, DatabaseError, OperationalError, ProgrammingError, connections, transaction
from django.db.models import Q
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
#: Nothing can be said while the storage is away: no try is used up, and ``tidy`` goes on when it is back.
AWAY = "retained_storage"
#: The file needs nothing more.
FINISHED = ("removed", "missing", "retained_live_owner")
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
    "retained_managed": "another part of the system has it",
    AWAY: "it is not there, and it is not certain that its storage is",
    "kept": "an operator decided to keep it",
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
    waveform_left: bool = False                          # the file has been dealt with, the waveform could not be removed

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
        wave = " Its waveform could not be removed yet. It is tried again, and Library Reconciliation lists it." if self.waveform_left else ""
        if outcome == DELETED:
            return ("Track and audio file deleted." if self.track else "Audio file deleted.") + wave
        if outcome == MISSING:
            return ("Track deleted. There was no audio file any more." if self.track else "The file was already gone.") + wave
        gone, name = ("Track deleted, but its audio file", "Track deleted. Its audio file") if self.track else ("The file",) * 2
        listed = " Library Reconciliation lists it." if self.record_id is not None else ""
        if self.status == AWAY:
            return (f"{'Track deleted. Its audio' if self.track else 'The'} file is not there, and it is not certain that its storage is: a disk may "
                    f"not be mounted. Nothing more is done until the file is there again or an operator decides.{listed}")
        if outcome == PENDING:
            why = REASONS.get(self.status, "")
            return (f"{name} is still there{': ' + why if why else ''}. It is removed automatically when the background analyzer runs next after "
                    f"that, usually within half an hour, if nothing changes it.{' Library Reconciliation lists it until then.' if listed else ''}")
        if outcome == FAILED:
            again = " It is tried again a few times." if self.retry else ""
            return f"{gone} could not be removed ({self.error or 'unknown error'}).{again}{listed}"
        return f"{gone} was kept: {REASONS.get(self.status, self.status)}.{listed}"


def _confirmed_absent(path: Path, witness) -> bool:
    """Whether the file is gone, and not only out of reach. With its storage not mounted every file looks gone. The nearest folder
    that is there must be on the device the file was on (the first field of ``witness``; without one nothing is certain), and a
    Library folder without anything in it proves nothing."""
    from library.services.library_reconciliation import library_root
    if not isinstance(witness, (tuple, list)):
        return False
    try:
        folder = path.parent
        while True:
            try:
                info = os.stat(folder)
                break
            except (FileNotFoundError, NotADirectoryError):
                folder = folder.parent
        if info.st_dev != witness[0]:
            return False
        root = Path(os.path.realpath(library_root()))
        if not path.is_relative_to(root):
            return True
        with os.scandir(root) as entries:
            return next(entries, None) is not None
    except OSError:
        return False


def _already_missing(track_id, path, witness, using) -> bool:
    """Before its Track is deleted: the file is not there, and the device that every record of it names is. Without such a record
    (an older waveform, never checked) nobody can tell a file that is gone from a disk that is away."""
    if witness is not None:
        return False
    from library.models import TrackAnalysisJob, TrackIntegrityCheck, TrackPlaybackCheck
    records = [model._base_manager.using(using).filter(track_id=track_id).values_list("source", flat=True).first()
               for model in (TrackAnalysisJob, TrackIntegrityCheck, TrackPlaybackCheck)]
    records.append((waveform_cache.read(str(_canonical_waveform(track_id)))[0] or {}).get("source"))
    devices = {record.get("dev") for record in records if isinstance(record, dict) and record.get("path") == str(path)}
    return len(devices) == 1 and _confirmed_absent(path, tuple(devices))


def _may_be(witness, current) -> bool:
    """Whether the file that is there can be the one that was to be deleted: the very same, or one that cannot be told from it. A
    disk can come back under another device number, or as a copy; then only another size shows that it is another file."""
    if not witness or current is _WITNESS_UNAVAILABLE:
        return True
    return current is not None and (tuple(witness) == current or witness[0] != current[0] and witness[2] == current[2])


def _remove(path: Path, witness, *, using: str, grace: bool, lock_timeout_ms: int | None, keep_shared: bool, owner: str = "") -> tuple:
    """``(status, reason)``: remove exactly the file ``witness`` names, or say why it stays. Raises only what unlinking raises.
    ``owner``: what ``_owner`` said of it when its deletion was asked for."""
    canonical = _validated_source_identity(path)
    if canonical is None:
        return "retained_invalid_path", "not_canonical_absolute"

    def absent() -> tuple:
        return ("missing", "") if _confirmed_absent(path, witness) else (AWAY, "storage_unavailable")

    def decide_and_unlink() -> tuple:
        """Runs holding the path's registration lock: no Track registration of this path is in flight."""
        from library.models import FXCart, Track

        current_witness = _source_witness(path)
        if current_witness is _WITNESS_UNAVAILABLE:
            return "retained_unverified", "identity_unavailable"
        if current_witness is None:
            return absent()
        # Under the path lock a registration either committed (visible here) or has not begun (it waits
        # for this transaction, then finds the file gone or decides for itself).
        if Track._base_manager.using(using).filter(filepath=str(canonical)).exists():
            return "retained_live_owner", "path_owned_by_track"
        if witness is _WITNESS_UNAVAILABLE:
            return "retained_unverified", "identity_unavailable"
        if witness is not None and current_witness != witness and _may_be(witness, current_witness):
            return "retained_unverified", "device_changed"
        if witness is None or current_witness != witness:
            return "retained_replaced", "changed_since_delete"
        if grace and _now_ns() - current_witness[4] < SOURCE_FRESHNESS_GRACE_SECONDS * 1_000_000_000:
            return "retained_recent", "changed_within_grace"
        if FXCart._base_manager.using(using).filter(filepath=str(canonical)).exists():
            return "retained_in_use", "path_used_by_cart"
        from library.services.library_reconciliation import SPOKEN_OWNER
        if (now := _owner(canonical)) and not now == owner == SPOKEN_OWNER:
            return "retained_managed", now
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
        return absent()


def _owner(path) -> str:
    """The part of the system that has this path, other than a Track."""
    from library.services.library_reconciliation import path_owner_now
    return path_owner_now(path) or ""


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


def _described(path, witness, track_id, *, title="", artist="", grace=True, waveform=False, by="", origin="track",
               missing=False) -> dict:
    owner = _owner(canonical) if origin == "track" and (canonical := _validated_source_identity(Path(path))) else ""
    return {"origin": origin, "deleted_track_id": track_id, "title": (title or "")[:500], "artist": (artist or "")[:500],
            "filepath": str(path), "witness": list(witness) if isinstance(witness, tuple) else None, "grace": grace,
            "owner": owner[:64], "waveform": waveform, "requested_by_name": (by or "")[:150], "outcome": "missing" if missing else ""}


def _settle(record_id, status, error, using, *, attempts=1, waveform_left=False) -> bool:
    """Write what one try gave. True if there will be another."""
    from library.models import DeletedTrackFile
    S, now, error = DeletedTrackFile.State, timezone.now(), (error or "")[:64]
    values = {"outcome": status, "error": error, "attempts": attempts, "waveform": waveform_left}
    again = (status in TEMPORARY or status in FINISHED and waveform_left) and attempts <= len(RETRY_SECONDS)
    if again and status == "retained_unverified":
        again = _records(using).filter(pk=record_id, witness__isnull=False).exists()
    if status == AWAY:
        again = True
        values.update(state=S.PENDING, next_attempt_at=None, attempts=max(0, attempts - 1))
    elif again:
        # A recent file is tried again as soon as its minute is over: the waiting time is never less than that.
        values.update(state=S.PENDING, next_attempt_at=now + timedelta(seconds=RETRY_SECONDS[attempts - 1]))
    elif status in FINISHED and not waveform_left:
        values.update(state=S.DONE, next_attempt_at=None, settled_at=now)
    else:
        values.update(state=S.ATTENTION, next_attempt_at=None)
    _records(using).filter(pk=record_id).exclude(state=S.DONE).update(**values)
    return again


def _waveform_remains(track_id, using) -> bool:
    """The waveform of the deleted Track is there, or its folder cannot be looked into."""
    from library.models import Track
    target = _canonical_waveform(track_id)
    return ((os.path.lexists(target) or not target.parent.is_dir()) and not _publication_owns_waveform(track_id, using)
            and not Track._base_manager.using(using).filter(pk=track_id).exists())


@dataclass
class _Try:
    status: str
    reason: str = ""
    failure: Exception | None = None
    again: bool = False
    waveform_left: bool = False
    row: object = None                                   # None: this try did nothing, the note was settled or is being dealt with


def _work(record_id, using, *, lock_timeout_ms, due=False) -> _Try:
    """One try at one note, by the request that deleted the Track or by ``run_due``. The note's row is locked until the result is
    written, and ``decide`` locks it, too: once an operator's Keep has committed, no try that was under way or planned removes
    the file. Order of locks: the note, then the path."""
    from library.models import DeletedTrackFile
    S = DeletedTrackFile.State
    with transaction.atomic(using=using):
        wanted = _records(using).filter(pk=record_id, state=S.PENDING)
        if due:
            wanted = wanted.filter(next_attempt_at__lte=timezone.now())
        row = wanted.select_for_update(skip_locked=True).first()
        if row is None:
            now = _records(using).filter(pk=record_id).values("state", "outcome", "error").first()
            if now and now["state"] == S.DONE:
                return _Try(now["outcome"], now["error"])
            return _Try("retained_busy", "note_in_use", again=True)
        path, attempts, tried = Path(row.filepath), row.attempts + 1, _Try(row.outcome, row=row)
        if due and row.waveform and _waveform_remains(row.deleted_track_id, using):
            # The process that deleted the Track may have ended before this, too.
            _remove_waveform_after_commit(row.deleted_track_id, _canonical_waveform(row.deleted_track_id), using=using, lock_timeout=1.0)
        if row.outcome not in FINISHED:                  # otherwise only the waveform was left
            try:
                tried.status, tried.reason = _remove(path, tuple(row.witness) if row.witness else _WITNESS_UNAVAILABLE, using=using,
                                                     grace=row.grace, lock_timeout_ms=lock_timeout_ms, keep_shared=row.grace, owner=row.owner)
            except Exception as exc:
                if isinstance(exc, DatabaseError):
                    raise
                tried.status, tried.reason, tried.failure = "failed", type(exc).__name__, exc
        tried.waveform_left = row.waveform and _waveform_remains(row.deleted_track_id, using)
        row.attempts = attempts
        try:
            with transaction.atomic(using=using):
                tried.again = _settle(record_id, tried.status, tried.reason, using, attempts=attempts, waveform_left=tried.waveform_left)
        except Exception as exc:                         # the note says pending, and the next look finds what is so
            tried.again = tried.status not in FINISHED
            _log_cleanup(logging.ERROR, track_id=row.deleted_track_id or "-", operation="cleanup_note", outcome="failed", name=path.name,
                         error=type(exc).__name__)
    return tried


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
) -> None:
    """Remove ``path`` after the caller's transaction has committed. ``result.record_id``: the note of it, if there is one.
    ``grace``: False if the caller made the file or owns it, and then a second name of it does not matter either."""
    if path is None:
        return
    scheduled_witness = _source_witness(path) if witness is _NOT_LOOKED_AT else witness
    result.status = "pending"
    name = path.name

    def remove() -> None:
        try:
            if result.record_id is not None:
                tried = _work(result.record_id, using, lock_timeout_ms=lock_timeout_ms)
            else:                                        # the table of the notes is not there yet
                tried = _Try(*_remove(path, scheduled_witness, using=using, grace=grace, lock_timeout_ms=lock_timeout_ms,
                                      keep_shared=grace))
        except Exception as exc:
            tried = _Try("failed", type(exc).__name__, failure=exc, again=result.record_id is not None)
        result.status, result.waveform_left = tried.status, tried.waveform_left
        result.retry = tried.again and tried.status not in FINISHED
        result.error = tried.reason if result.status == "failed" else ""
        if result.status not in ("removed", "missing"):
            _log_cleanup(logging.ERROR if tried.failure else logging.WARNING, track_id=track_id, operation="source_unlink",
                         outcome=result.status, name=name, error=tried.reason)
        for tell in ((lambda: on_error(path, tried.failure)) if tried.failure and on_error else None,
                     on_done and (lambda: on_done(result))):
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
                               grace=source_grace, by=requested_by, waveform=_own_waveform(track_id, track.waveform_path),
                               missing=_already_missing(track_id, source, witness, using))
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
    """Whether there is a waveform to remove, and it is the one that belongs to the Track (``schedule_waveform_cleanup`` keeps any
    other)."""
    target = _canonical_waveform(track_id)
    return recorded is not None and (Path(recorded) == target if recorded else os.path.lexists(target))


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
        missing = {row[0] for row, result, witness in wanted if _already_missing(row[0], result.path, witness, using)}
        queryset.delete()
        noted = _note([_described(result.path, witness, row[0], title=row[2], artist=row[3], grace=source_grace, by=requested_by,
                                  waveform=_own_waveform(row[0], row[4]), missing=row[0] in missing) for row, result, witness in wanted], using)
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
    from library.services import library_audit
    tried = _work(pk, using, lock_timeout_ms=1000, due=True)
    row = tried.row
    if row is None:
        return 0
    name, track_id = Path(row.filepath).name, row.deleted_track_id
    finished = tried.status in FINISHED and not tried.waveform_left
    _log_cleanup(logging.INFO if finished else logging.WARNING, track_id=track_id or "-", operation="source_retry",
                 outcome=tried.status, name=name, error="waveform_left" if tried.waveform_left else tried.reason)
    if not tried.again and not finished:
        what = "waveform" if tried.status in FINISHED else "audio file"
        library_audit.record("track_cleanup.kept", user=None, outcome=tried.status, level="warning",
                             title=f"The {what} of deleted Track {track_id or ''} was kept: {name}"[:200],
                             detail={"file": library_audit.library_relative(row.filepath), "track_id": track_id, "what": what,
                                     "reason": REASONS.get(tried.status, tried.reason), "attempts": row.attempts})
    return 1


def _same_file(witness, current) -> bool:
    return isinstance(current, tuple) and bool(witness) and tuple(witness) == current


def _with_a_track(paths, using) -> set:
    from library.models import Track
    paths, found = list(paths), set()
    for start in range(0, len(paths), 5000):
        found.update(Track._base_manager.using(using).filter(filepath__in=paths[start:start + 5000]).values_list("filepath", flat=True))
    return found


def tidy(*, using: str = DEFAULT_DB_ALIAS) -> None:
    """Forget what was settled long ago, settle what settled itself (the file is gone, or a Track has it again), and go on with what
    waited for its storage. Never raises for the caller's work."""
    from library.models import DeletedTrackFile
    S, now = DeletedTrackFile.State, timezone.now()
    try:
        _records(using).filter(state=S.DONE, settled_at__lt=now - timedelta(days=KEEP_SETTLED_DAYS)).delete()
        rows = list(_records(using).filter(Q(state=S.ATTENTION) | Q(state=S.PENDING, next_attempt_at=None)))
        taken = _with_a_track((row.filepath for row in rows), using)
        for row in rows:
            outcome, path = row.outcome if row.outcome in FINISHED else "", Path(row.filepath)
            there = _source_witness(path)
            if not outcome and row.filepath in taken:
                outcome = "retained_live_owner"
            elif not outcome and there is None and _confirmed_absent(path, row.witness):
                outcome = "missing"
            same = _records(using).filter(pk=row.pk, state=row.state, next_attempt_at=None)
            if outcome and not (row.waveform and _waveform_remains(row.deleted_track_id, using)):
                same.update(state=S.DONE, outcome=outcome, settled_at=now, waveform=False)
            elif row.state == S.PENDING and (outcome or isinstance(there, tuple)):
                same.update(next_attempt_at=now)
    except (DatabaseError, OSError) as exc:
        if not connections[using].is_usable():
            raise
        log.warning("track_cleanup: old notes could not be tidied (%s)", type(exc).__name__)


def open_count(*, using: str = DEFAULT_DB_ALIAS) -> int:
    from library.models import DeletedTrackFile
    return _records(using).exclude(state=DeletedTrackFile.State.DONE).count()


def open_notes(*, using: str = DEFAULT_DB_ALIAS, limit: int | None = None, **only) -> list:
    """What is left of deleted Tracks, those that need a decision first, then the newest: ``(row, exact)``. ``exact``: the file that
    is there is the very one that was to be deleted. Left out: a file that a Track has again, and one that is gone with its
    waveform. ``only``: a filter of the notes."""
    from library.models import DeletedTrackFile
    rows = list(_records(using).exclude(state=DeletedTrackFile.State.DONE).filter(**only).order_by("state", "-created_at", "-pk"))
    taken, found = _with_a_track((row.filepath for row in rows), using), []
    for row in rows:
        if limit is not None and len(found) >= limit:
            break
        if row.outcome in FINISHED:
            if row.waveform:
                found.append((row, False))
            continue
        current = _source_witness(Path(row.filepath))
        if row.filepath not in taken and (current is not None or not _confirmed_absent(Path(row.filepath), row.witness)):
            found.append((row, _same_file(row.witness, current)))
    return found


def left_behind(path, *, using: str = DEFAULT_DB_ALIAS):
    """The open note about this file, if it is, or can be (``_may_be``), what is left of a deleted Track. If its storage was away when
    the Track was deleted, nobody knows which file it was, and whatever is there now waits for an operator."""
    from library.models import DeletedTrackFile
    current = _source_witness(Path(path))
    try:
        with transaction.atomic(using=using):
            rows = list(_records(using).filter(filepath=str(path)).exclude(state=DeletedTrackFile.State.DONE)
                        .exclude(outcome__in=FINISHED).order_by("-created_at"))
    except ProgrammingError:                             # an update is between its code and its migration
        return None
    return next((row for row in rows if _may_be(row.witness, current)), None)


def decide(pk, *, keep: bool, by: str, using: str = DEFAULT_DB_ALIAS) -> bool:
    """An operator's answer about one of ``open_notes``: keep the file for good, or try again now. False if it is settled.

    Keep is about the file, so it ends every open note of that path: a Track that was deleted, registered again and deleted again
    has two. It waits for a try that is under way, and no later one removes the file (``_work``)."""
    from library.models import DeletedTrackFile
    from library.services import analysis_jobs
    S, now = DeletedTrackFile.State, timezone.now()
    with transaction.atomic(using=using):
        asked = _records(using).filter(pk=pk).values_list("filepath", flat=True).first()
        rows = {row.pk: row for row in _records(using).select_for_update().filter(
            Q(pk=pk) | Q(filepath=asked) if keep else Q(pk=pk)).exclude(state=S.DONE).order_by("pk")}
        if pk not in rows:
            return False
        if keep:
            for row in rows.values():
                _records(using).filter(pk=row.pk).update(
                    state=S.DONE, outcome=row.outcome if row.outcome in FINISHED else "kept", settled_at=now, settled_by_name=by[:150],
                    next_attempt_at=None)
        else:
            _records(using).filter(pk=pk).update(state=S.PENDING, attempts=0, next_attempt_at=now)
            analysis_jobs.wake()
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
        _schedule_source_cleanup(source, result, using, track_id="-", grace=source_grace, witness=witness, on_done=on_done)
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
