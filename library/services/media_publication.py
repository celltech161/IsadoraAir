"""Guarded replacement of a recurring delivered file (2.7 / 2.29 R6).

A recurring show keeps one path and one Track for life, so delivering an episode replaces audio that
approved logs already reference.  This module makes that replacement *prepare, then commit*:

1. **Prepare** (long, touches nothing live).  Every file is copied to a private staging folder on the Library
   filesystem and strictly decoded there with the configured analysis backend.  The staged inode is the one
   that is later renamed, so the validated bytes are the published bytes.  All segments of an episode are
   prepared before the first is published: one refusal publishes none of them.
2. **Commit** (short).  Under an exclusive publication lock and one database transaction: keep a hard link of
   the last-good file, write a durable journal, rename, register the Track and apply the prepared markers and
   waveform (the ordinary ``sync_track_file`` / ``analyze_one_track`` code, given the finished decode).

The filesystem and the database are **not** atomic together. The journal names a unique receipt written in
the same transaction as the Track changes. A matching receipt proves the commit. PostgreSQL's transaction
status can confirm an abort when there is no receipt. Unknown or inconsistent outcomes stay fenced.
Recovery runs in the failing process, at the next delivery, and from the analysis timer.

**Durability.**  Everything recovery needs (the last-good file's link, the copy of its waveform cache, the new
file) is fsynced, with its directory, before the journal that names it appears; the restored state is fsynced
before the journal goes.  The publishing transaction commits with ``synchronous_commit`` on, and a server with
``fsync`` off is refused. A transaction number may be reused after a crash, so its status alone never proves
publication. Recovery verifies material before use and leaves the file fenced if evidence is missing or wrong.

**Fence.**  While the lock is held or a journal exists the media and the Track may disagree.  ``authorize_open``
(the engine's deck-open check) then refuses the file, and ``blocked`` refuses every ordinary writer of it:
``source_paths.acquire`` (registration, import, relink, relocation, cleanup), the cue-marker authority, analysis
and the waveform cache.  They need no publication lock: the journal is written and removed only under the path
lock and the Track's row lock, and each of them holds one of these.  An explicit recall goes through
``recalling``.  Lock order: delivery lock, publication lock, then the order
``source_paths`` documents (path, Track row, waveform cache).  Nothing is held while audio is decoded except
the delivery lock, which only another delivery of the same file waits for.
"""
from __future__ import annotations

import contextlib
import contextvars
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from django.conf import settings
from django.db import DatabaseError, OperationalError, connections, router, transaction
from django.utils import timezone

from isadoraair import wx_alert_state
from library.services import audio_identity, source_paths

log = logging.getLogger(__name__)

CONTROL_DIRNAME = ".media-publication"
PUBLICATION_LOCK_TIMEOUT_SECONDS = 30.0
DELIVERY_LOCK_TIMEOUT_SECONDS = 900.0
ROW_LOCK_TIMEOUT_MS = 10_000
STAGING_ABANDONED_SECONDS = 3600
REPEAT_SAME_FAILURE_SECONDS = 24 * 3600
INCIDENT_LOCK_TIMEOUT_SECONDS = 60.0
PENDING_REPORT_SECONDS = 600                 # an interrupted delivery still undecided by then is reported
OUTCOME_RETRY_SECONDS = (0.0, 0.2, 0.5)      # how often a failed commit asks the server what became of it
RECEIPT_CLEANUP_LIMIT = 64

# What became of one interrupted publication.
COMPLETED, RESTORED, DISCARDED, PENDING, UNRESOLVED = "completed", "restored", "discarded", "pending", "unresolved"


class PublicationFailed(Exception):
    """The delivery was not confirmed.  ``published``: False (certainly not) or None (unknown: the commit may
    have been applied).  ``last_good``, for ``path``: ``retained`` (never touched), ``restored`` (put back and
    verified), ``none`` (there was no earlier file) or ``uncertain`` (not settled; the engine refuses the file
    until it is).  ``stage``: what was being done."""

    def __init__(self, code, reason, *, path=None, last_good="retained", fingerprint="", published=False):
        super().__init__(reason)
        self.code, self.path, self.last_good, self.fingerprint = code, path, last_good, fingerprint
        self.published, self.stage = published, ""


class Busy(str):
    """A deck-open refusal that is expected to clear by itself."""


@dataclass
class Prepared:
    """One staged, strictly decoded file.  ``analyze_one_track`` consumes it in place of a decode."""
    dest: Path
    staged: Path
    witness: dict
    started_ns: int
    backend: str
    parameters: tuple                    # the configured analysis sample rate, window seconds and waveform points
    times: list = field(repr=False)
    envelope_db: list = field(repr=False)
    samples_left: list = field(repr=False)
    samples_right: list = field(repr=False)
    identity: dict = field(repr=False)
    window_seconds: float | None = None  # the window used, when D4-P chose a shorter one for short audio
    tail: dict | None = None             # D4-P's table of the final silence (library.services.cue_out)
    native_flac: dict | None = None      # D4-P's findings about a FLAC's own checksum and length; report only
    prior: dict | None = None            # witness of the file it replaces, taken before preparation
    prior_track_id: int | None = None
    prior_digest: str | None = None
    program: str = ""
    swap: object = None                  # an operator's repair or replacement (``swap_audio``), else a delivery
    verification: dict | None = None     # of the audio range of a file refused as a whole (range_analysis)
    unanalyzed: bool = False             # playable, but not verified: no waveform and no calculated cue points
    finding: object = None               # library.services.deliveries.Finding
    promotion: object = None             # the waveform promotion, held until the transaction's outcome is known
    token: str = field(default_factory=lambda: secrets.token_hex(16))


# ------------------------------------------------------------------ control files

def _root() -> Path:
    return Path(settings.LIBRARY_ROOT).resolve()


def _control(name="") -> Path:
    """A folder of the control tree.  A new one is durable before anything is put into it."""
    path = _root() / CONTROL_DIRNAME / name
    if not path.is_dir():
        for folder in (_root() / CONTROL_DIRNAME, path):
            folder.mkdir(mode=0o755, exist_ok=True)
            _fsync_dir(folder.parent)
    return path


def control_folder(name) -> Path:
    """For a lock of the application's own that is not about one file (``analyzer_admission``)."""
    return _control(name)


def key(path) -> str:
    return hashlib.blake2b(os.fsencode(os.path.normpath(os.fspath(path))), digest_size=16).hexdigest()


def _file(path_or_key, suffix) -> Path:
    name = path_or_key if isinstance(path_or_key, str) else key(path_or_key)
    return _root() / CONTROL_DIRNAME / f"{name}.{suffix}"


def _fsync(path, flags=0):
    fd = os.open(path, os.O_RDONLY | flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path):
    _fsync(path, os.O_DIRECTORY)


def _write_json(path: Path, data: dict) -> None:
    _write_bytes(path, json.dumps(data).encode("utf-8"))


def _write_bytes(path: Path, data: bytes) -> None:
    """Durable: the complete new content, or the previous file."""
    staged = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        with open(staged, "xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, path)
        _fsync_dir(path.parent)
    finally:
        staged.unlink(missing_ok=True)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _digest(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while block := handle.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


# ------------------------------------------------------------------ who may write a path

_OWNED = contextvars.ContextVar("media_publication_owned", default=frozenset())


@contextlib.contextmanager
def _owning(paths):
    """This publication, recovery or recall may write these paths while they are fenced for everyone else."""
    token = _OWNED.set(_OWNED.get() | {key(path) for path in paths})
    try:
        yield
    finally:
        _OWNED.reset(token)


def private(path) -> bool:
    """The path is, or leads through a symbolic link into, the control tree (staging and recovery files)."""
    control = os.fspath(_root() / CONTROL_DIRNAME)
    return any(name == control or name.startswith(control + os.sep)
               for name in (os.path.abspath(path), os.path.realpath(path)))


def blocked(path) -> str | None:
    """Why an ordinary writer must leave this path alone now, or None.

    Holding the path's registration lock or its Track's row lock, the answer stays true until that lock is
    released: a delivery writes and removes its journal only under both."""
    if not path:
        return None
    path = os.fspath(path)
    names = {key(path), key(os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path)))}
    if any(os.path.lexists(_file(name, "json")) for name in names - _OWNED.get()):
        return "an interrupted delivery of this file is not settled yet (normally within a minute)"
    if private(path):
        return "it is inside the private delivery staging folder"
    return None


def require_settled(path) -> None:
    """Raise ``source_paths.PathFenced`` if ``blocked``."""
    reason = blocked(path)
    if reason:
        raise source_paths.PathFenced(reason)


@contextlib.contextmanager
def editing(path):
    """Change a Library file in place (its tags, or a move outside media_relocation) while no delivery of it can
    start.  Raises PathFenced if one is running or unsettled."""
    with _shared(Path(path)) as held:
        if held is False:
            raise source_paths.PathFenced("its file is being replaced by a new delivery")
        require_settled(path)
        yield


# ------------------------------------------------------------------ locks

def _lock_path(path_or_key, kind="lock") -> Path:
    """One of 4096 fixed lock files, so the engine can always take one and their number stays bounded."""
    name = path_or_key if isinstance(path_or_key, str) else key(path_or_key)
    return _root() / CONTROL_DIRNAME / "locks" / f"{name[:3]}.{kind}"


@contextlib.contextmanager
def _exclusive(paths, kind, timeout):
    """Exclusive flocks for ``paths`` in sorted order; PublicationFailed("busy") after ``timeout`` seconds."""
    _control("locks")
    deadline, held = time.monotonic() + timeout, []
    try:
        for lock in sorted({_lock_path(path, kind) for path in paths}):
            fd = os.open(lock, os.O_RDONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o644)
            held.append(fd)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise PublicationFailed(
                            "busy", f"another publication of this file did not finish within {timeout:.0f}s") from None
                    time.sleep(0.02)
        yield
    finally:
        for fd in reversed(held):
            os.close(fd)


@contextlib.contextmanager
def _shared(path):
    """Shared, never waiting.  True (held), False (a publication holds it) or None (no lock available)."""
    lock = _lock_path(path)
    try:
        try:
            fd = os.open(lock, os.O_RDONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o644)
        except FileNotFoundError:
            _control("locks")
            fd = os.open(lock, os.O_RDONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o644)
    except OSError:
        yield None
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


# ------------------------------------------------------------------ the engine's deck-open check

def hold_open_fence(path, scope, *, require_lock=False, on_lock=None):
    """Hold the nonblocking publication lock through file open, or return a refusal.

    Ordinary tracks retain their availability policy on lock I/O failure. WxAlert
    requires the lock because its own authority cannot exclude asynchronous recovery.
    """
    held = scope.enter_context(_shared(path))
    if held is False:
        return Busy("its file is being replaced by a new delivery")
    if held is None and require_lock:
        return "the announcement's guarded publication lock is unavailable"
    if held and on_lock is not None:
        on_lock()
    if os.path.lexists(_file(path, "json")):
        return Busy("an interrupted delivery of its file has not been recovered yet")
    return None


def authorize_open(track, scope, *, on_lock=None):
    """``(track, None)`` when the Track's file may be opened, else ``(None, reason)``.

    ``scope`` (an ExitStack) keeps the shared publication lock until the deck has opened the file.  A path
    this module has published is re-read from the database under that lock: a queued copy of the Track can
    carry the previous episode's timing.  Any other Track costs two failed lookups and no query.  Only
    evidence refuses: if the lock folder cannot be used, ordinary music keeps playing."""
    from library.models import Track

    path = Path(track.filepath)
    refusal = hold_open_fence(path, scope, on_lock=on_lock)
    if refusal is not None:
        return None, refusal
    if not os.path.lexists(_file(path, "done")):
        return track, None
    try:
        fresh = (Track._base_manager.select_related("artist", "album", "genre", "category", "category__kind")
                 .filter(pk=track.pk).first())
    except DatabaseError as exc:
        return None, f"its current timing could not be read: {type(exc).__name__}"
    if fresh is None or fresh.filepath != track.filepath:
        return None, "its Track was removed or moved"
    return fresh, None


# ------------------------------------------------------------------ prepare

def _destination(dest, swap=None) -> Path:
    from library.management.commands.analyze_tracks import TRANSCODE_TO_FLAC_EXTS
    from library.models import Category

    dest, root = Path(dest), _root()
    dest = dest.parent.resolve() / dest.name
    try:
        parts = dest.relative_to(root).parts
    except ValueError:
        raise PublicationFailed("configuration", "the destination is outside the Library", path=dest) from None
    if getattr(swap, "beside", False) and not any(part.startswith(".") for part in parts):
        pass                                 # in the folder its Track's file is in already, whatever that is
    elif len(parts) < 2 or any(part.startswith(".") for part in parts):
        raise PublicationFailed("configuration", "the destination is not a file in a category folder", path=dest)
    elif not Category.objects.filter(code=parts[0]).exists():
        raise PublicationFailed("configuration", f"no Category exists for folder {parts[0]!r}", path=dest)
    if dest.suffix.lower() in TRANSCODE_TO_FLAC_EXTS:
        raise PublicationFailed(
            "configuration", "a recurring WAV/AIFF delivery would be renamed to FLAC after it was validated; "
                             "deliver it as FLAC", path=dest)
    if dest.is_symlink() or (dest.exists() and not dest.is_file()):
        raise PublicationFailed("configuration", "the destination is not a regular file", path=dest)
    return dest


def _track_at(path):
    from library.models import Track
    return Track.objects.filter(filepath=str(path)).values_list("pk", flat=True).first()


def _decode(staged: Path, dest: Path, parameters, backend, admission=None) -> Prepared:
    """The strict decode.  Any sample rate, bit depth or codec the decoder supports is accepted unchanged;
    audio that does not decode completely and without error is refused, on both backends."""
    from library.management.commands import analyze_tracks
    from library.services import stereo_analysis, waveform_cache

    rate, window, points = parameters
    tail = native_flac = None
    started_ns, witness = time.time_ns(), audio_identity.stat_source(staged)
    if backend == "d4p":
        try:
            result = stereo_analysis.analyze(staged, witness, rate, window, points)
        except stereo_analysis.AnalysisFailed as exc:
            if admission is not None and not admission.product:
                return admission.after_refusal(exc, staged, dest, parameters, backend, witness, started_ns)
            raise PublicationFailed("validation", f"the audio did not decode cleanly: {exc}") from exc
        times, levels, left, right = result.times, result.envelope_db, result.samples_left, result.samples_right
        identity, window = result.identity, getattr(result, "window_seconds", window)      # absent before r0174
        tail, native_flac = getattr(result, "tail", None), getattr(result, "native_flac", None)    # absent in an older one
    elif backend == "legacy":
        try:
            identity = audio_identity.compute(staged)
        except audio_identity.IdentityUnavailable as exc:
            if admission is not None and not admission.product and exc.code in stereo_analysis.CONTENT_CODES:
                return admission.after_refusal(exc, staged, dest, parameters, backend, witness, started_ns)
            raise PublicationFailed("validation", f"the audio did not decode cleanly: {exc}") from exc
        times, levels = analyze_tracks.compute_envelope(
            analyze_tracks.decode_audio_to_pcm(staged, rate) or b"", rate, window)
        left, right = analyze_tracks.compute_stereo_waveform(
            analyze_tracks.decode_audio_to_pcm_stereo(staged, rate) or b"", rate, window, points)
    else:
        raise PublicationFailed("configuration", f"unsupported TRACK_ANALYSIS_BACKEND {backend!r}")
    if not times or not left or not right or not waveform_cache.identity_consistent(identity, times[-1], window):
        raise PublicationFailed("validation", "the audio is too short or its decoded length is inconsistent")
    if not audio_identity.same_witness(witness, audio_identity.stat_source(staged)):
        raise PublicationFailed("validation", "the staged file changed while it was validated")
    return Prepared(dest, staged, witness, started_ns, backend, parameters, times, levels, left, right, identity,
                    window_seconds=window, tail=tail, native_flac=native_flac)


def _prepare(source, dest: Path, folder: Path, *, mtime_after_ns=None, swap=None, admission=None) -> Prepared:
    from library.models import AnalysisConfig
    from library.services import analysis_backend

    prior, prior_track_id = audio_identity.stat_source(dest), _track_at(dest)
    if swap is None and private(source):
        raise PublicationFailed("configuration", "the delivered file is inside the private staging folder", path=dest)
    folder.mkdir()
    staged = folder / dest.name          # the real name: tag and container detection may use the extension
    fingerprint = ""
    try:
        shutil.copy2(source, staged)
        if mtime_after_ns is not None:
            # Alert state can still describe an earlier generation than the live file.
            # Make the new timestamp distinct from both, even for same-sized media.
            floor = max(mtime_after_ns, prior["mtime_ns"] if prior else 0)
            stamp = max(time.time_ns(), floor + 1_000_000_000)
            os.utime(staged, ns=(staged.stat().st_atime_ns, stamp))
            if staged.stat().st_mtime_ns <= floor:
                raise PublicationFailed("storage", "could not assign a distinct announcement timestamp")
        if swap is not None:
            swap.edit(staged)
        fingerprint = _digest(staged)
        _fsync(staged)
        _fsync_dir(folder)
        config = AnalysisConfig.load()
        prepared = _decode(staged, dest, getattr(swap, "parameters", None) or (
                               config.analysis_sample_rate, config.analysis_window_seconds, config.waveform_points),
                           getattr(swap, "backend", None)
                           or analysis_backend.for_category_code(dest.relative_to(_root()).parts[0]), admission)
    except PublicationFailed as exc:
        exc.path, exc.fingerprint = dest, fingerprint
        raise
    except OSError as exc:
        raise PublicationFailed("storage", f"the delivered file could not be staged: {exc.strerror or exc}",
                                path=dest, fingerprint=fingerprint) from exc
    prepared.prior, prepared.prior_track_id, prepared.swap = prior, prior_track_id, swap
    if prior is not None:
        try:
            prepared.prior_digest = _digest(dest)         # recovery proves the last-good bytes with it
        except OSError as exc:
            raise PublicationFailed("storage", f"the last-good file could not be read: {exc.strerror or exc}",
                                    path=dest, fingerprint=fingerprint) from exc
    return prepared


@contextlib.contextmanager
def _staging():
    """A private folder on the Library filesystem; the lock tells ``_sweep`` that its owner is alive."""
    folder = _control("staging") / secrets.token_hex(8)
    folder.mkdir(mode=0o700)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        os.close(fd)


def _sweep():
    """Remove staging folders whose process died."""
    for folder in (_root() / CONTROL_DIRNAME / "staging").glob("*"):
        with contextlib.suppress(OSError):
            if time.time() - folder.stat().st_mtime < STAGING_ABANDONED_SECONDS:
                continue
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(folder, ignore_errors=True)
            finally:
                os.close(fd)


# ------------------------------------------------------------------ commit

def swap_audio(source, dest, swap, program=""):
    """Give an existing Library Track other audio: an operator's repair or replacement (``media_remediation``). The same
    preparation, journal, fence and recovery as a delivery; only the registration differs. ``swap`` has

    * ``operation``: the number of the operation, which the journal names;
    * ``original``: where the replaced file is kept, as a second name of it, or None. Its folder exists;
    * ``edit(staged)``: may change the staged copy before it is validated;
    * ``authorize(prepared)``: under the locks, before anything is replaced; raises PublicationFailed to refuse;
    * ``register(prepared)``: in place of ``sync_track_file``; returns ``(track, created)``.

    A conversion (``flac_conversion``) gives an existing Track a file with another name. Its swap also has ``converts``: the
    ``track_id``, ``path`` and ``witness`` of the file the Track had, which is removed only when the publication is certain."""
    return publish([(source, dest)], program, swap=swap)


def publish(items, program="", *, mtime_after_ns=None, swap=None, admission=None):
    """Publish ``[(source, destination), ...]`` together: all of them, or none.

    Returns ``[{"path", "track_id", "created"}, ...]``; raises PublicationFailed.  Must not be called inside
    a transaction (its commit is what decides recovery).  ``program`` names the delivery in every report.

    Canonical WxAlert uses a single-file handoff with ``mtime_after_ns`` set to the timestamp of
    its last authorized generation (or zero). Its result also contains the staged file's
    ``audio`` identity (size and mtime_ns), captured before commit under the publication fences.

    ``admission`` (library.services.deliveries): the rules for recurring deliveries, also for audio that is not strictly
    verified. Without it there are none: such audio is refused.
    """
    stage = "checking the request"
    try:
        items = [(Path(source), _destination(dest, swap)) for source, dest in items]
        destinations = [dest for _source, dest in items]
        if not items or len(set(destinations)) != len(items):
            raise PublicationFailed("configuration", "no files, or the same destination twice")
        announcement = wx_alert_state.audio_path(_root())
        if announcement in destinations and (destinations != [announcement] or mtime_after_ns is None):
            raise PublicationFailed("configuration", "the canonical WxAlert asset requires publish_weather_asset")
        if mtime_after_ns is not None and destinations != [announcement]:
            raise PublicationFailed("configuration", "an alert timestamp applies only to the canonical WxAlert asset")
        if admission is not None:
            admission.bind(destinations)
        _require_durable_database()
        with _exclusive(destinations, "delivery", DELIVERY_LOCK_TIMEOUT_SECONDS), _staging() as folder:
            stage = "settling an earlier interrupted delivery"
            with _exclusive(destinations, "lock", PUBLICATION_LOCK_TIMEOUT_SECONDS):
                operations = {dest: _operation(key(dest)) for dest in destinations}
                earlier = {dest: _resolve(key(dest)) for dest in destinations}
            for dest, outcome in earlier.items():
                _report_recovery(key(dest), dest, outcome, program, operation=operations[dest])
                if outcome in (PENDING, UNRESOLVED):
                    raise PublicationFailed("recovery", "an earlier interrupted delivery could not be recovered",
                                            path=dest, last_good="uncertain")
            stage = "validating the new audio"
            # A split publishes two files with different registrations: its ``swap`` hands out one for each destination.
            batch = [_prepare(source, dest, folder / str(number), mtime_after_ns=mtime_after_ns,
                              swap=swap.part(dest) if hasattr(swap, "part") else swap, admission=admission)
                     for number, (source, dest) in enumerate(items)]
            for prepared in batch:
                prepared.program = program
            if admission is not None:
                admission.decide(batch)
            stage = "publishing the validated audio"
            with _exclusive(destinations, "lock", PUBLICATION_LOCK_TIMEOUT_SECONDS), _owning(destinations):
                results = _commit(batch, admission)
                if mtime_after_ns is not None:
                    results[0]["audio"] = {field: batch[0].witness[field] for field in ("size", "mtime_ns")}
                return results
    except PublicationFailed as failure:
        failure.stage = failure.stage or stage
        raise
    except (DatabaseError, OSError) as exc:      # outside _commit, which settles its own: nothing was replaced
        failure = PublicationFailed("storage" if isinstance(exc, OSError) else "database",
                                    f"{type(exc).__name__}: {exc}")
        failure.stage = stage
        raise failure from exc


def _require_durable_database():
    from library.models import MediaPublicationReceipt, Track

    using = router.db_for_write(Track)
    with connections[using].cursor() as cursor:
        cursor.execute("SELECT current_setting('fsync')")
        # A disposable test cluster runs without it, for speed; a station database must not.
        if cursor.fetchone()[0] != "on" and not getattr(settings, "ISADORAAIR_TEST_ISOLATION", None):
            raise PublicationFailed("configuration", "PostgreSQL runs with fsync off, so an interrupted delivery "
                                                     "could not be recovered; nothing was replaced")
    # The checkout can advance before the managed migration has finished. Refuse before staging or renaming.
    MediaPublicationReceipt.objects.using(using).exists()


def _timing(track_id) -> dict | None:
    """What must belong to the audio: the Track's markers, their revision and its duration."""
    from library.services import cue_markers
    row = cue_markers.snapshot(track_id) if track_id is not None else None
    return row and {name: row[name] for name in (*cue_markers.MARKERS, "cue_marker_revision", "duration_seconds")}


def _keep_cache(prepared):
    """Keep a durable copy of the last-good waveform cache for recovery.  A trusted one is bound to its file by
    full witness, which the hard link and rename of a publication change; the file's digest lets recovery renew
    that binding by proving that the restored bytes are the same."""
    from library.management.commands.analyze_tracks import get_waveforms_dir
    from library.models import Track
    from library.services import waveform_cache

    copy = _file(prepared.dest, "cache")
    copy.unlink(missing_ok=True)
    converts = getattr(prepared.swap, "converts", None)
    owner = prepared.prior_track_id or converts and converts["track_id"]
    track = Track.objects.filter(pk=owner).first() if owner else None
    if track is None:
        return None
    try:
        data = waveform_cache.canonical_path(get_waveforms_dir(), track.pk).read_bytes()
    except FileNotFoundError:
        return None
    _write_bytes(copy, data)
    trusted = prepared.prior is not None and waveform_cache.validate(track).measurable
    return {"digest": prepared.prior_digest if trusted else None, "sha256": hashlib.sha256(data).hexdigest()}


def _commit(batch, admission=None):
    from library.management.commands.sync_track_file import sync_track_file
    from library.models import MediaPublicationReceipt, Track

    using = router.db_for_write(Track)
    batch = sorted(batch, key=lambda prepared: str(prepared.dest))
    xid, results, replaced = None, [], set()
    try:
        with transaction.atomic(using=using, durable=True):
            for prepared in batch:
                source_paths.acquire(prepared.dest, using, timeout_ms=source_paths.REGISTRATION_LOCK_TIMEOUT_MS)
            with connections[using].cursor() as cursor:
                cursor.execute("SELECT set_config('lock_timeout', %s, true)", [f"{ROW_LOCK_TIMEOUT_MS}ms"])
                cursor.execute("SELECT set_config('synchronous_commit', 'on', true) "
                               "WHERE current_setting('synchronous_commit') = 'off'")
                tracks = dict(Track.objects.select_for_update(of=("self",)).order_by("pk")
                              .filter(filepath__in=[str(prepared.dest) for prepared in batch])
                              .values_list("filepath", "pk"))
                for prepared in batch:
                    if (tracks.get(str(prepared.dest)) != prepared.prior_track_id
                            or not _unchanged(prepared.prior, audio_identity.stat_source(prepared.dest))
                            or not audio_identity.same_witness(
                                prepared.witness, audio_identity.stat_source(prepared.staged))):
                        raise PublicationFailed(
                            "changed", "the Library file or its Track changed while the delivery was validated",
                            path=prepared.dest)
                    if prepared.swap is not None:
                        prepared.swap.authorize(prepared)
                kept = {prepared.dest: _keep_cache(prepared) for prepared in batch}
                cursor.execute("SELECT pg_current_xact_id()::text")
                xid = cursor.fetchone()[0]
            for prepared in batch:
                try:
                    _journal(prepared, xid, kept[prepared.dest])
                except Exception:
                    _forget_links(prepared, kept[prepared.dest])
                    raise
            for prepared in batch:
                os.replace(prepared.staged, prepared.dest)
                replaced.add(prepared.dest)
                _fsync_dir(prepared.dest.parent)
                track, created = (sync_track_file(str(prepared.dest), prepared=prepared) if prepared.swap is None
                                  else prepared.swap.register(prepared))
                MediaPublicationReceipt.objects.using(using).update_or_create(
                    path_key=key(prepared.dest),
                    defaults={"token": prepared.token, "track_id": track.pk, "timing": _timing(track.pk)},
                )
                results.append({"path": str(prepared.dest), "track_id": track.pk, "created": created})
            if admission is not None:
                admission.commit(results)
    except BaseException as exc:
        for prepared in batch:
            _release(prepared, committed=False)
        if not isinstance(exc, Exception):
            raise
        outcomes = _recover_failed_commit(batch) if xid else []
        if outcomes and all(outcome == COMPLETED for outcome in outcomes) and len(results) == len(batch):
            return results               # only the reply was lost
        for prepared in batch:
            if not os.path.lexists(_file(prepared.dest, "json")):
                _file(prepared.dest, "cache").unlink(missing_ok=True)
        failed = batch[min(len(results), len(batch) - 1)].dest
        first = {prepared.dest for prepared in batch if prepared.prior is None}
        raise _failure(exc, failed, outcomes, replaced, first) from exc
    else:
        for prepared in batch:
            _release(prepared, committed=True)
            if converts := getattr(prepared.swap, "converts", None):
                try:
                    _drop_converted(converts)
                except (DatabaseError, OSError):
                    log.warning("Track %s was converted, but %s is still there", converts["track_id"], converts["path"], exc_info=True)
            try:
                _finish(key(prepared.dest))
            except OSError:
                # Commit is confirmed. Any remaining journal still fences the file,
                # and recovery can verify the receipt before releasing the fence.
                log.warning("Publication committed for %s but journal cleanup did not finish",
                            prepared.dest, exc_info=True)
    return results


def _recover_failed_commit(batch):
    """Keep resolved outcomes as retry passes revisit journals whose evidence is still unavailable."""
    outcomes = dict.fromkeys((key(item.dest) for item in batch), PENDING)
    for delay in OUTCOME_RETRY_SECONDS:
        time.sleep(delay)
        for name, outcome in outcomes.items():
            if outcome in (PENDING, UNRESOLVED):
                outcomes[name] = _resolve(name)
        if not any(outcome in (PENDING, UNRESOLVED) for outcome in outcomes.values()):
            break
    return list(outcomes.values())


def _unchanged(before, now) -> bool:
    return before is None and now is None or audio_identity.same_witness(before, now)


def _failure(exc, path, outcomes, replaced, first) -> PublicationFailed:
    aborted = all(outcome in (RESTORED, None) for outcome in outcomes)
    if isinstance(exc, PublicationFailed):
        failure = exc
    elif aborted:
        kind = "storage" if isinstance(exc, OSError) else "database" if isinstance(exc, DatabaseError) else "publication"
        failure = PublicationFailed(kind, f"publishing failed after validation: {type(exc).__name__}: {exc}", path=path)
    else:
        failure = PublicationFailed("unknown", "the database did not confirm whether the new audio was published "
                                               f"({type(exc).__name__})", path=path)
    if not aborted:
        failure.published, failure.last_good = None, "uncertain"
    else:
        failure.last_good = ("none" if failure.path in first else
                             "restored" if failure.path in replaced else "retained")
    return failure


def _release(prepared, *, committed):
    """Keep the canonical waveform until the receipt-based decision can safely restore or keep it."""
    promotion, prepared.promotion = prepared.promotion, None
    if promotion is not None:
        with contextlib.suppress(Exception):
            if committed:
                promotion.discard()
            else:
                promotion.abandon()


def _journal(prepared, xid, kept):
    """Durable evidence of what is about to be replaced, written before the first rename.

    The order is the guarantee: the new file was synced when it was staged; here the last-good file, its second
    name and the cache copy are made durable, and only then does the journal that relies on them appear."""
    control, previous = _control(), _file(prepared.dest, "prev")
    previous.unlink(missing_ok=True)
    if prepared.prior is not None:
        _fsync(prepared.dest)
        os.link(prepared.dest, previous)
        original = getattr(prepared.swap, "original", None)
        if original is not None:
            os.link(prepared.dest, original)     # stays when the publication is complete; recovery drops it otherwise
            _fsync_dir(original.parent)
            _fsync_dir(original.parent.parent)   # its folder is new as well
    for folder in (prepared.dest.parent, *prepared.dest.parent.parents):
        if folder == _root().parent:
            break
        _fsync_dir(folder)                       # a category folder its delivery script has only just made
    _fsync_dir(control)
    _write_json(_file(prepared.dest, "json"), {
        "path": str(prepared.dest), "xid": xid, "track_id": prepared.prior_track_id, "prior": prepared.prior,
        "prior_digest": prepared.prior_digest, "staged": prepared.witness, "cache": kept,
        "timing": _timing(prepared.prior_track_id), "publication": prepared.token,
        "program": prepared.program, "started": time.time(),
        **({"unanalyzed": True} if prepared.unanalyzed else {}),
        **({"converts": prepared.swap.converts} if getattr(prepared.swap, "converts", None) else {}),
        **({} if prepared.swap is None else {
            "operation": prepared.swap.operation,
            "original": str(prepared.swap.original) if prepared.swap.original and prepared.prior is not None else ""})})


def _forget_links(prepared, kept):
    """The journal could not be written, so nothing is replaced and there is nothing to recover. Take back the second names
    of the last-good file. They changed its change time, so its waveform is bound to it again, once its bytes are proven."""
    name = key(prepared.dest)
    if os.path.lexists(_file(name, "json")):
        return                                   # it is there after all: recovery decides
    with contextlib.suppress(Exception):         # at worst the waveform needs a new analysis
        _file(name, "prev").unlink(missing_ok=True)
        if getattr(prepared.swap, "original", None) is not None:
            prepared.swap.original.unlink(missing_ok=True)
        if prepared.prior_track_id is not None and kept is not None:
            _restore_cache(name, prepared.dest, prepared.prior_track_id, kept, _kept_cache(name, prepared.prior_track_id, kept))
        _file(name, "renewed").unlink(missing_ok=True)


# ------------------------------------------------------------------ recovery

class _Restored(str):
    """``RESTORED``, and whether this pass had to put the file back (else it was already in place)."""
    replaced = False


class _Damaged(Exception):
    """Evidence or recovery material that is missing or does not verify: the file stays fenced."""


def _transaction_state(xid, using) -> str | None:
    """PostgreSQL's own record: committed, aborted, "in progress", or None when it can no longer say."""
    connection = connections[using]
    try:
        connection.close_if_unusable_or_obsolete()
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_xact_status(%s::text::xid8)", [str(xid)])
            return cursor.fetchone()[0]
    except DatabaseError:
        return None


def _finish(name):
    """End the fence (one durable rename), then drop what recovery would have used."""
    with contextlib.suppress(FileNotFoundError):
        os.replace(_file(name, "json"), _file(name, "done"))
    _fsync_dir(_root() / CONTROL_DIRNAME)
    for suffix in ("prev", "cache", "renewed"):
        _file(name, suffix).unlink(missing_ok=True)


def _operation(name):
    """The operator's repair or replacement an unsettled journal belongs to, or None."""
    return (_read_json(_file(name, "json")) or {}).get("operation")


def _drop_original(journal):
    """The second name of a last-good file that was not replaced after all."""
    original = journal.get("original")
    if original and private(original) and os.path.lexists(original):
        Path(original).unlink()
        _fsync_dir(Path(original).parent)


def _keep_original(name, journal):
    """The publication is complete, so the replaced file stays under its second name. If that name was lost, make it again
    from the one recovery has. If that is gone or damaged, too, the new file is still good and stays on air: say that no
    original is kept (``media_remediation`` looks at the file, never at its record alone)."""
    original, prior = journal.get("original"), journal["prior"]
    if not original or not private(original):
        return
    original, previous = Path(original), _file(name, "prev")
    if not audio_identity.same_content_witness(audio_identity.stat_source(original), prior):
        if not audio_identity.same_content_witness(audio_identity.stat_source(previous), prior) \
                or _digest(previous) != journal["prior_digest"]:
            from library.services import library_audit
            print(f"  Interrupted delivery {name}: the replaced original is missing and cannot be kept")
            library_audit.record("media_remediation.original_lost", user=None, outcome="failed", level="warning",
                                 title=f"The original replaced by operation {journal.get('operation')} is missing",
                                 detail={"track_id": journal["track_id"], "operation": journal.get("operation")})
            return
        original.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        original.unlink(missing_ok=True)
        os.link(previous, original)
    _fsync_dir(original.parent)
    _fsync_dir(original.parent.parent)


def _drop_converted(converts):
    """Its Track has the converted file for certain. The original goes only if it is still the file that was converted and no
    Track names it."""
    from library.models import Track

    path, using = Path(converts["path"]), router.db_for_write(Track)
    with transaction.atomic(using=using):
        source_paths.acquire(path, using, timeout_ms=source_paths.CLEANUP_LOCK_TIMEOUT_MS)
        if Track.objects.filter(filepath=str(path)).exists() \
                or not audio_identity.same_witness(converts["witness"], audio_identity.stat_source(path)):
            return
        path.unlink()
        _fsync_dir(path.parent)


def _restore_converted(name, journal):
    """The conversion did not happen: its Track still has the original, which nothing touched, and gets its waveform back."""
    from library.models import Track
    from library.services import waveform_cache

    converts = journal["converts"]
    track = Track.objects.filter(pk=converts["track_id"], filepath=converts["path"]).first()
    if track is not None and not waveform_cache.validate(track).measurable:
        _restore_cache(name, Path(converts["path"]), track.pk, journal["cache"], _kept_cache(name, track.pk, journal["cache"]))


def _receipt(name, token, using):
    from library.models import MediaPublicationReceipt

    return MediaPublicationReceipt.objects.using(using).filter(path_key=name, token=token).first()


def _resolve(name) -> str | None:
    """Finish one journaled publication; the caller holds its exclusive lock.  Repeatable at any point.

    It decides and repairs under the path lock and the Track's row lock, as the publication itself did."""
    from library.models import Track

    journal = _read_json(_file(name, "json"))
    if journal is None:
        return None
    using, outcome = router.db_for_write(Track), None
    try:
        path, token = Path(journal["path"]), journal["publication"]
        if key(path) != name or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
            raise _Damaged("the publication journal has no valid identity")
        state = _transaction_state(journal["xid"], using)
        if state == "in progress":
            return PENDING                   # its database session has not ended yet
        with _owning([path]), transaction.atomic(using=using):
            source_paths.acquire(path, using, timeout_ms=source_paths.REGISTRATION_LOCK_TIMEOUT_MS)
            with connections[using].cursor() as cursor:
                cursor.execute("SELECT set_config('lock_timeout', %s, true)", [f"{ROW_LOCK_TIMEOUT_MS}ms"])
            owner = (Track.objects.select_for_update(of=("self",)).filter(filepath=str(path))
                     .values_list("pk", flat=True).first())
            receipt = _receipt(name, token, using)
            decided = _settle(name, journal, path, state, owner, receipt)
            _finish(name)
            outcome = decided
        return outcome
    except OperationalError as exc:
        if outcome is not None:
            return outcome                   # settled; this transaction itself had nothing it had to write
        print(f"  Interrupted delivery {name} not settled yet: {type(exc).__name__}: {exc}")
        return PENDING                       # a lock or the server: the next pass decides
    except (_Damaged, KeyError, TypeError, OSError) as exc:
        print(f"  Interrupted delivery {name} stays fenced: {type(exc).__name__}: {exc}")
        return UNRESOLVED


def _settle(name, journal, path, state, owner, receipt) -> str:
    """Make the file, its Track and its waveform agree, on the one decision of the publishing transaction."""
    track_id, staged, prior = journal["track_id"], journal["staged"], journal["prior"]
    same, live = audio_identity.same_content_witness, audio_identity.stat_source(path)
    recalled = owner is None and journal.get("recalled")

    if receipt is not None and state == "aborted" and not recalled:
        raise _Damaged("the publishing receipt disagrees with the transaction status")
    if owner is None and (recalled or receipt is not None or
                          (track_id is not None and state == "aborted")):
        # Recalled, deleted or moved since: never bring old audio back, and leave neither recalled audio nor a
        # file that was never published. A published one whose Track alone was deleted stays, as after any delete.
        if recalled and (same(live, staged) or same(live, prior)) \
                or receipt is None and same(live, staged):
            path.unlink()
            _fsync_dir(path.parent)
        if receipt is None:
            _drop_original(journal)
        return DISCARDED
    if owner is not None and track_id is not None and owner != track_id:
        raise _Damaged("another Track now names this file")
    if live is not None and not same(live, staged) and not same(live, prior):
        raise _Damaged("something else replaced the file since")

    timing = _timing(owner)
    if receipt is not None:
        if owner != receipt.track_id or timing != receipt.timing:
            raise _Damaged("the publishing receipt disagrees with Track timing or ownership")
        if not same(live, staged):
            raise _Damaged("the published file is missing")
        _complete(owner, unanalyzed=journal.get("unanalyzed") is True)
        _keep_original(name, journal)
        if journal.get("converts"):
            _drop_converted(journal["converts"])
        return COMPLETED
    if state == "committed":
        raise _Damaged("the transaction number reports committed but has no matching publication receipt")
    if state is None and not same(live, prior):
        raise _Damaged("the server has no record of the transaction")
    untouched = owner is None if track_id is None else timing == journal["timing"]
    if not untouched:
        raise _Damaged("the Track's timing changed although the delivery was not committed")
    outcome = _Restored(RESTORED)
    outcome.replaced = _restore(name, journal, path, live, owner)
    if journal.get("converts"):
        _restore_converted(name, journal)
    return outcome


def apply_unanalyzed(track, prepared):
    """New audio that plays but is not verified (``deliveries``): no waveform, and no cue point that was calculated for
    other audio. It starts at its beginning and plays to its end."""
    from library.models import Track
    from library.services import cue_markers

    duration = track.duration_seconds
    outcome = cue_markers.apply_calculation(
        track.pk, {"cue_in_seconds": 0.0, "next_start_seconds": None, cue_markers.CUE_OUT: None},
        basis_revision=cue_markers.snapshot(track.pk)["cue_marker_revision"], media_replaced=True, duration=duration)
    if not outcome.ok:
        raise PublicationFailed("analysis", f"its cue points could not be reset: {outcome.error or outcome.conflict}", path=prepared.dest)
    Track.objects.filter(pk=track.pk).update(waveform_path="", updated_at=timezone.now())
    prepared.promotion = _NoWaveform(track.pk)


class _NoWaveform:
    """The waveform of the audio before goes once the publication is certain. Until then it is only no longer valid."""

    def __init__(self, track_id):
        self.track_id = track_id

    def discard(self):
        from library.management.commands.analyze_tracks import get_waveforms_dir
        from library.services import waveform_cache
        waveform_cache.remove(self.track_id, get_waveforms_dir())

    def abandon(self):
        pass


def _complete(track_id, *, unanalyzed=False):
    """The committed waveform must still verify before recovery admits the file, unless it was published without one."""
    from library.models import Track
    from library.services import waveform_cache

    track = Track.objects.get(pk=track_id)
    if unanalyzed:
        from library.management.commands.analyze_tracks import get_waveforms_dir
        if not waveform_cache.validate(track).measurable:
            waveform_cache.remove(track_id, get_waveforms_dir())
        return
    verdict = waveform_cache.validate(track)
    if not verdict.measurable:               # verified as a file, or as the audio range inside one
        raise _Damaged(f"the committed waveform does not verify ({verdict.status})")


def _restore(name, journal, path, live, track_id):
    """Put the last-good file and waveform back; True if the file had been replaced.  Every piece is verified
    before anything is."""
    prior, previous, kept = journal["prior"], _file(name, "prev"), journal["cache"]
    cache = _kept_cache(name, track_id, kept)
    replaced = not audio_identity.same_content_witness(live, prior)
    if replaced:
        if prior is None:
            path.unlink(missing_ok=True)
        else:
            if not audio_identity.same_content_witness(audio_identity.stat_source(previous), prior) \
                    or _digest(previous) != journal["prior_digest"]:
                raise _Damaged("the kept last-good file is missing or damaged")
            os.replace(previous, path)
        _fsync_dir(path.parent)
    previous.unlink(missing_ok=True)         # before the witness is renewed: dropping a link changes ctime
    _drop_original(journal)
    if track_id is not None:
        _restore_cache(name, path, track_id, kept, cache)
    return replaced


def _kept_cache(name, track_id, kept) -> bytes | None:
    """The verified last-good waveform cache (None: there was none).  The canonical one serves if it still is it."""
    from library.management.commands.analyze_tracks import get_waveforms_dir
    from library.services import waveform_cache

    if track_id is None or kept is None:
        return None
    for source in (_file(name, "cache"), waveform_cache.canonical_path(get_waveforms_dir(), track_id)):
        with contextlib.suppress(OSError):
            data = source.read_bytes()
            if hashlib.sha256(data).hexdigest() == kept["sha256"]:
                return data
    raise _Damaged("the kept last-good waveform is missing or damaged")


def _restore_cache(name, path, track_id, kept, data):
    """Put the last-good waveform cache back.  If it was trusted, renew its file witness -- only after the
    restored file's bytes are proved identical to the ones it was made from -- and require that it is again."""
    from library.management.commands.analyze_tracks import get_waveforms_dir
    from library.models import Track
    from library.services import waveform_cache

    try:
        if data is None:
            waveform_cache.remove(track_id, get_waveforms_dir())
            return
        before = audio_identity.stat_source(path)
        if kept["digest"]:
            if _digest(path) != kept["digest"] or not audio_identity.same_witness(
                    before, audio_identity.stat_source(path)):
                raise _Damaged("the last-good file does not verify")
            data = json.dumps({**json.loads(data), "source": before}).encode("utf-8")
        renewed = _file(name, "renewed")     # the kept copy itself stays as it is, in case this is repeated
        _write_bytes(renewed, data)
        waveform_cache.restore_file(track_id, renewed, get_waveforms_dir())
    except (waveform_cache.PromotionRefused, waveform_cache.WaveformBusy, ValueError) as exc:
        raise _Damaged(f"the last-good waveform was not restored: {exc}") from exc
    if kept["digest"] and not waveform_cache.validate(Track.objects.get(pk=track_id)).measurable:
        raise _Damaged("the restored waveform does not verify")


@contextlib.contextmanager
def recalling(path):
    """An explicit recall of ``path``: the one ordinary write an unsettled delivery does not refuse.

    It waits for a running publication, then removes the Track and the file (the caller does).  The journal, if
    any, is marked first: a recovery that finds no Track then removes the file as well, whatever it was, and
    never restores one."""
    path = Path(path)
    if private(path):
        raise PublicationFailed("configuration", "it is inside the private delivery staging folder")
    if not (_root() / CONTROL_DIRNAME).is_dir():
        yield
        return
    with _exclusive([path], "lock", PUBLICATION_LOCK_TIMEOUT_SECONDS), _owning([path]):
        name = key(path)
        journal = _read_json(_file(name, "json"))
        if journal:
            _write_json(_file(name, "json"), {**journal, "recalled": True})
        yield
        from library.models import Track
        if journal is None or connections[router.db_for_write(Track)].in_atomic_block:
            return                           # inside a caller's transaction the next recovery settles it
        if _resolve(name) == UNRESOLVED and _track_at(path) is None and not os.path.lexists(path):
            _finish(name)                    # unreadable evidence about a file and Track that are both gone


def _prune_receipts(journal_names):
    """One receipt per destination, with bounded cleanup of settled and interrupted cleanup attempts."""
    from library.models import MediaPublicationReceipt

    receipts = MediaPublicationReceipt.objects.exclude(path_key__in=journal_names).order_by("path_key")
    try:
        for name in list(receipts.values_list("path_key", flat=True)[:RECEIPT_CLEANUP_LIMIT]):
            try:
                with _exclusive([name], "lock", 0):
                    if not os.path.lexists(_file(name, "json")):
                        _fsync_dir(_root() / CONTROL_DIRNAME)
                        receipts.filter(path_key=name).delete()
            except PublicationFailed:
                continue
    except (DatabaseError, OSError) as exc:
        print(f"  Settled publication receipts could not be pruned: {type(exc).__name__}: {exc}")


def recover_all(*, prune=True):
    """Finish every interrupted publication that nobody is working on (analysis timer, or an operator)."""
    outcomes = {}
    if not (_root() / CONTROL_DIRNAME).is_dir():
        return outcomes
    journals = sorted((_root() / CONTROL_DIRNAME).glob("*.json"))
    for journal in journals:
        record = _read_json(journal) or {}
        path = record.get("path")
        started = record.get("started")
        overdue = isinstance(started, (int, float)) and time.time() - started >= PENDING_REPORT_SECONDS
        try:
            with _exclusive([journal.stem], "lock", 0):
                outcome = _resolve(journal.stem)
        except PublicationFailed:
            if not overdue or not os.path.lexists(journal):
                continue
            outcome = PENDING            # report without taking over the still-held publication
        except Exception as exc:  # noqa: BLE001 -- one damaged entry must not stop the timer
            print(f"  Interrupted delivery {journal.stem} not recovered: {type(exc).__name__}: {exc}")
            outcome = UNRESOLVED
        if outcome:
            overdue_pending = outcome == PENDING and overdue
            _report_recovery(journal.stem, Path(path) if path else None,
                             UNRESOLVED if overdue_pending else outcome, record.get("program", ""),
                             overdue_pending=overdue_pending, operation=record.get("operation"))
            outcomes[journal.stem] = outcome
    if prune:
        _prune_receipts([journal.stem for journal in journals])
    _sweep()
    return outcomes


# ------------------------------------------------------------------ reporting

def _brief(text) -> str:
    """One short line for a text message, without server paths or the decoder's memory addresses (which would
    make every repeat of one failure look new)."""
    text = re.sub(r" @ 0x[0-9a-f]+", "", str(text))
    text = " ".join(str(text).replace(str(_root()), "").replace(f"/{CONTROL_DIRNAME}/", "").split())
    return text if len(text) <= 220 else text[:217] + "..."


def _program(path: Path, program="") -> str:
    """The name its delivery script gave; a category can be shared by several programs, so it only stands in."""
    return _brief(program) if program else _category(path)


def _category(path: Path) -> str:
    from library.models import Category
    with contextlib.suppress(DatabaseError):
        name = Category.objects.filter(code=path.parent.name).values_list("name", flat=True).first()
        if name:
            return name
    return path.parent.name


def _last_good(path: Path, state) -> tuple[str, str]:
    """``(state, sentence)`` about the audio at ``path``, from what is there now -- never a claim that it airs."""
    from library.models import Track

    if state == "uncertain":
        return state, "Not confirmed; the engine will not play this file until it is settled"
    if audio_identity.stat_source(path) is None:
        return "none", "There is no previous audio for this segment, so nothing can play in its place"
    kept = {"restored": "Yes, the previous audio was put back and verified",
            "in place": "Yes, the previous audio is in place and verified"}.get(
        state, "Yes, the previous audio was not touched")
    try:
        ready = Track.objects.filter(filepath=str(path)).values_list("ready2air", flat=True).first()
    except DatabaseError:
        return state, f"{kept}; its Ready to Air status could not be read"
    return state, kept + ("; but the Library has no Track for it" if ready is None else
                          "; it is still marked Ready to Air" if ready else "; but it is not marked Ready to Air")


def failure_facts(failure: PublicationFailed, paths, program="") -> dict:
    """What an operator needs to know.  ``published`` is False, or None when it is not known."""
    failed = Path(failure.path or paths[0])
    # An attempt that never got as far as settling an earlier interrupted delivery cannot vouch for the file.
    fenced = os.path.lexists(_file(failed, "json"))
    state, last_good = _last_good(failed, "uncertain" if fenced else failure.last_good)
    if failure.published is None:
        action = ("Yes: IsadoraAir settles this by itself, normally within a minute, and reports the result; if it "
                  "does not, check the server")
    elif state == "uncertain":
        action = "Yes, if this does not recover within a few minutes"
    elif failure.code in ("validation", "integrity", "playback", "strict_policy"):
        action = "Yes: check the source and deliver this episode again"
    elif failure.code == "retrieval":
        action = "Yes: check the source and the network, then run the delivery again"
    else:
        action = "Yes: run the delivery again; if it repeats, check the server"
    return {"program": _program(failed, program), "category": _category(failed),
            "segment": failed.name if failure.path else ", ".join(Path(path).name for path in paths),
            "segments": [Path(path).name for path in paths], "stage": failure.stage, "reason": _brief(failure),
            "published": failure.published, "last_good_state": state, "last_good": last_good,
            "operator_action": action, "code": failure.code, "in_service": _in_service(failed),
            **{name: getattr(failure, name) for name in ("delivery", "items") if hasattr(failure, name)}}


def _in_service(path: Path) -> str:
    """Which audio stays, and since when if that is known: from the journal of the publication that brought exactly this
    file. A file's own dates, its analysis and its tags say nothing about it."""
    from library.models import Track

    with contextlib.suppress(DatabaseError, OSError, ValueError, TypeError, KeyError):
        track = Track.objects.filter(filepath=str(path)).values("pk", "title").first()
        if track is None:
            return ""
        said, done = f"Track {track['pk']}, {_brief(track['title'])}", _read_json(_file(path, "done")) or {}
        if done.get("path") == str(path) and audio_identity.same_content_witness(done["staged"], audio_identity.stat_source(path)):
            hours = (time.time() - float(done["started"])) / 3600
            when = timezone.localtime(datetime.fromtimestamp(done["started"], tz=UTC)).strftime("%Y-%m-%d %H:%M")
            said += f"; delivered {when}, {f'{hours / 24:.0f} days' if hours >= 48 else f'{hours:.0f} hours'} ago"
        return said
    return ""


def _published_line(published) -> str:
    return "New audio published: " + {True: "Yes", False: "No"}.get(published, "Not known yet")


def report_failure(failure: PublicationFailed, facts: dict, paths) -> str:
    """One critical event and one alert to the station's notification recipients (email and SMS gateways).

    An identical failure (same file, reason and audio) is repeated at most daily, and different failures of
    one file at most once per the configured cooldown, however often its script retries.  The definite end of a
    delivery that had been reported as unconfirmed is always sent.  Never raises."""
    name = key(failure.path or paths[0])
    title = f"{facts['program']} " + ("UPDATE NOT CONFIRMED" if failure.published is None else "NOT UPDATED")
    lines = [f"Segment: {facts['segment']} (Library category {facts['category']})",
             f"Failed while: {facts['stage']}", f"Reason: {facts['reason']}", _published_line(facts["published"])]
    if len(paths) > 1:
        lines.append(f"Segments of this delivery: {len(paths)}, published together or not at all")
    if facts.get("in_service") and facts["last_good_state"] != "uncertain":
        lines.append(f"Audio in service: {facts['in_service']}")
    return _alert(name, f"{failure.code}:{failure.fingerprint}", title, [
        *lines, f"Last-good audio kept: {facts['last_good']}", f"Action needed: {facts['operator_action']}"], facts,
        settled=failure.published is False and facts["last_good_state"] != "uncertain")


def report_success(paths, program="") -> None:
    """Close the incident of a delivery that had been reported as failing.  Never raises: it is published."""
    for path in paths:
        try:
            incident = _file(path, "incident")
            if not os.path.lexists(incident):
                continue
            with _exclusive([path], "incident-lock", INCIDENT_LOCK_TIMEOUT_SECONDS):
                if os.path.lexists(incident):
                    incident.unlink(missing_ok=True)
                    _send("info", f"{_program(path, program)} delivery recovered", [
                        f"Segment: {path.name}", _published_line(True), "Action needed: No"], {"path": path.name})
        except Exception as exc:  # noqa: BLE001
            print(f"  Delivery recovery not reported: {type(exc).__name__}: {exc}")


def _report_recovery(name, path, outcome, program="", *, overdue_pending=False, operation=None):
    if outcome in (None, PENDING):
        return
    if operation is not None and outcome != UNRESOLVED:
        # An operator's repair or replacement: its page says what became of it, and nobody has to deliver anything.
        _emit("info" if outcome == COMPLETED else "warning", {
            COMPLETED: "Interrupted repair or replacement had completed",
            RESTORED: "Interrupted repair or replacement undone; the Track's file is as it was",
        }.get(outcome, "Interrupted repair or replacement discarded; its Track was removed"),
            {"operation": operation, "segment": path.name if path else name})
        return
    label, segment = (_program(path, program), path.name) if path else ("A recurring file", name)
    if outcome == COMPLETED:
        _emit("info", f"{label}: interrupted delivery had completed", {"segment": segment})
        report_success([path], program)
    elif outcome == DISCARDED:
        _emit("warning", f"{label}: interrupted delivery discarded; its file was recalled or removed",
              {"segment": segment})
    else:
        restored = outcome == RESTORED
        state = "uncertain" if not restored else "restored" if getattr(outcome, "replaced", False) else "in place"
        last_good = _last_good(path, state)[1] if path else "Not confirmed"
        reason = ("publication remains unsettled after ten minutes" if overdue_pending else
                  "the delivery was interrupted while publishing")
        _alert(name, f"recovery:{outcome}", f"{label} NOT UPDATED" if restored else f"{label} UPDATE NOT CONFIRMED", [
            f"Segment: {segment}", "Failed while: publishing the validated audio",
            f"Reason: {reason}",
            _published_line(False if restored else None), f"Last-good audio kept: {last_good}",
            "Action needed: Yes: " + ("run the delivery again" if restored else
                                      "if this is not settled in a few minutes, " + (
                                          "check the server; the Track is not played until then" if operation is not None
                                          else "recall this file, then run the delivery again"))], {"segment": segment})


def _alert(name, fingerprint, title, lines, detail, *, settled=False) -> str:
    """Decide, send and record under the incident's own lock, so that concurrent reporters send one alert."""
    try:
        from monitoring.models import NotificationConfig

        with _exclusive([name], "incident-lock", INCIDENT_LOCK_TIMEOUT_SECONDS):
            incident, now = _read_json(_file(name, "incident")) or {}, time.time()
            age = now - float(incident.get("notified") or 0)
            cooldown = NotificationConfig.load().cooldown_minutes * 60
            earlier = str(incident.get("fingerprint") or "")
            # What became of an unconfirmed delivery was promised to the operator: the cooldown does not hide it.
            settles = (earlier.startswith(("unknown:", f"recovery:{UNRESOLVED}"))
                       and (settled or fingerprint == f"recovery:{RESTORED}"))
            if not settles and age < (REPEAT_SAME_FAILURE_SECONDS if earlier == fingerprint
                                      and incident.get("status") != "failed" else cooldown):
                return "suppressed"
            try:
                status = _send("critical", title, lines, detail)
            except Exception as exc:  # noqa: BLE001 -- recorded, so that every retry does not try again at once
                print(f"  Delivery alert not sent: {type(exc).__name__}: {exc}")
                status = "failed"
            _write_json(_file(name, "incident"), {"fingerprint": fingerprint, "notified": now, "status": status})
            return status
    except Exception as exc:  # noqa: BLE001 -- reporting never changes a publication's outcome
        print(f"  Delivery failure not reported: {type(exc).__name__}: {exc}")
        return "failed"


def _emit(level, title, detail, *, key=None):
    """``key``: events with the same one are shown as one repeated event; by default those with the same title."""
    from monitoring.models import emit_event
    emit_event(category="media_delivery", level=level, title=title[:200], detail=detail, dedupe_key=key)


def _send(level, title, lines, detail, *, key=None) -> str:
    from monitoring.services.notify import send_operational_email

    _emit(level, title, detail, key=key)
    prefix = {"critical": "[IsadoraAir] CRITICAL: ", "warning": "[IsadoraAir] WARNING: "}.get(level, "[IsadoraAir] ")
    return send_operational_email(prefix + title, "\n".join(lines))
