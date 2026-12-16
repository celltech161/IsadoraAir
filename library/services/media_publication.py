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

The filesystem and the database are **not** atomic together.  The journal names the PostgreSQL transaction
that publishes the files, and ``pg_xact_status`` later says whether it committed: that one fact decides every
recovery.  Committed: the new media stays.  Aborted: the last-good file and its waveform cache go back.
Recovery runs when the failure is caught, at the next delivery of the path, and from the analysis timer.

While the lock is held or a journal exists the media and the Track may disagree, so ``authorize_open`` (the
engine's deck-open check) refuses the file.  Lock order: delivery lock, publication lock, then the order
``source_paths`` documents (path, Track row, waveform cache).  Nothing is held while audio is decoded except
the delivery lock, which only another delivery of the same file waits for.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings
from django.db import DatabaseError, connections, router, transaction

from library.services import audio_identity, source_paths

CONTROL_DIRNAME = ".media-publication"
PUBLICATION_LOCK_TIMEOUT_SECONDS = 30.0
DELIVERY_LOCK_TIMEOUT_SECONDS = 900.0
ROW_LOCK_TIMEOUT_MS = 10_000
STAGING_ABANDONED_SECONDS = 3600
REPEAT_SAME_FAILURE_SECONDS = 24 * 3600

# What became of one interrupted publication.
COMPLETED, RESTORED, DISCARDED, PENDING, UNRESOLVED = "completed", "restored", "discarded", "pending", "unresolved"


class PublicationFailed(Exception):
    """Nothing was published.  ``last_good``: ``retained``, ``none`` (there was no earlier file) or
    ``uncertain`` (recovery has not finished; the engine refuses the file until it has)."""

    def __init__(self, code, reason, *, path=None, last_good="retained", fingerprint=""):
        super().__init__(reason)
        self.code, self.path, self.last_good, self.fingerprint = code, path, last_good, fingerprint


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
    parameters: tuple                    # analysis sample rate, window seconds, waveform points
    times: list = field(repr=False)
    envelope_db: list = field(repr=False)
    samples_left: list = field(repr=False)
    samples_right: list = field(repr=False)
    identity: dict = field(repr=False)
    prior: dict | None = None            # witness of the file it replaces, taken before preparation
    prior_track_id: int | None = None
    promotion: object = None             # the waveform promotion, held until the transaction's outcome is known


# ------------------------------------------------------------------ control files

def _root() -> Path:
    return Path(settings.LIBRARY_ROOT).resolve()


def _control(name="") -> Path:
    path = _root() / CONTROL_DIRNAME / name
    path.mkdir(mode=0o755, parents=True, exist_ok=True)
    return path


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
    """Durable: the complete new content, or the previous file."""
    staged = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        with open(staged, "x", encoding="utf-8") as handle:
            json.dump(data, handle)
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

def authorize_open(track, scope):
    """``(track, None)`` when the Track's file may be opened, else ``(None, reason)``.

    ``scope`` (an ExitStack) keeps the shared publication lock until the deck has opened the file.  A path
    this module has published is re-read from the database under that lock: a queued copy of the Track can
    carry the previous episode's timing.  Any other Track costs two failed lookups and no query.  Only
    evidence refuses: if the lock folder cannot be used, ordinary music keeps playing."""
    from library.models import Track

    path = Path(track.filepath)
    if scope.enter_context(_shared(path)) is False:
        return None, Busy("its file is being replaced by a new delivery")
    if os.path.lexists(_file(path, "json")):
        return None, Busy("an interrupted delivery of its file has not been recovered yet")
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

def _destination(dest) -> Path:
    from library.management.commands.analyze_tracks import TRANSCODE_TO_FLAC_EXTS
    from library.models import Category

    dest, root = Path(dest), _root()
    dest = dest.parent.resolve() / dest.name
    try:
        parts = dest.relative_to(root).parts
    except ValueError:
        raise PublicationFailed("configuration", "the destination is outside the Library", path=dest) from None
    if len(parts) < 2 or any(part.startswith(".") for part in parts):
        raise PublicationFailed("configuration", "the destination is not a file in a category folder", path=dest)
    if not Category.objects.filter(code=parts[0]).exists():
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


def _decode(staged: Path, dest: Path, parameters, backend) -> Prepared:
    """The strict decode.  Any sample rate, bit depth or codec the decoder supports is accepted unchanged;
    audio that does not decode completely and without error is refused, on both backends."""
    from library.management.commands import analyze_tracks
    from library.services import stereo_analysis, waveform_cache

    rate, window, points = parameters
    started_ns, witness = time.time_ns(), audio_identity.stat_source(staged)
    if backend == "d4p":
        try:
            result = stereo_analysis.analyze(staged, witness, rate, window, points)
        except stereo_analysis.AnalysisFailed as exc:
            raise PublicationFailed("validation", f"the audio did not decode cleanly: {exc}") from exc
        times, levels, left, right = result.times, result.envelope_db, result.samples_left, result.samples_right
        identity = result.identity
    elif backend == "legacy":
        try:
            identity = audio_identity.compute(staged)
        except audio_identity.IdentityUnavailable as exc:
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
    return Prepared(dest, staged, witness, started_ns, backend, parameters, times, levels, left, right, identity)


def _prepare(source, dest: Path, folder: Path) -> Prepared:
    from library.models import AnalysisConfig

    prior, prior_track_id = audio_identity.stat_source(dest), _track_at(dest)
    folder.mkdir()
    staged = folder / dest.name          # the real name: tag and container detection may use the extension
    fingerprint = ""
    try:
        shutil.copy2(source, staged)
        fingerprint = _digest(staged)
        _fsync(staged)
        _fsync_dir(folder)
        config = AnalysisConfig.load()
        prepared = _decode(staged, dest, (config.analysis_sample_rate, config.analysis_window_seconds,
                                          config.waveform_points), settings.TRACK_ANALYSIS_BACKEND)
    except PublicationFailed as exc:
        exc.path, exc.fingerprint = dest, fingerprint
        raise
    except OSError as exc:
        raise PublicationFailed("storage", f"the delivered file could not be staged: {exc.strerror or exc}",
                                path=dest, fingerprint=fingerprint) from exc
    prepared.prior, prepared.prior_track_id = prior, prior_track_id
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

def publish(items):
    """Publish ``[(source, destination), ...]`` together: all of them, or none.

    Returns ``[{"path", "track_id", "created"}, ...]``; raises PublicationFailed.  Must not be called inside
    a transaction (its commit is what decides recovery)."""
    items = [(Path(source), _destination(dest)) for source, dest in items]
    destinations = [dest for _source, dest in items]
    if not items or len(set(destinations)) != len(items):
        raise PublicationFailed("configuration", "no files, or the same destination twice")
    with _exclusive(destinations, "delivery", DELIVERY_LOCK_TIMEOUT_SECONDS), _staging() as folder:
        with _exclusive(destinations, "lock", PUBLICATION_LOCK_TIMEOUT_SECONDS):
            earlier = {dest: _resolve(key(dest)) for dest in destinations}
        for dest, outcome in earlier.items():
            _report_recovery(key(dest), dest, outcome)
            if outcome in (PENDING, UNRESOLVED):
                raise PublicationFailed("recovery", "an earlier interrupted delivery could not be recovered",
                                        path=dest, last_good="uncertain")
        batch = [_prepare(source, dest, folder / str(number)) for number, (source, dest) in enumerate(items)]
        kept = {prepared.dest: _keep_cache(prepared) for prepared in batch}
        with _exclusive(destinations, "lock", PUBLICATION_LOCK_TIMEOUT_SECONDS):
            return _commit(batch, kept)


def _keep_cache(prepared):
    """Copy the last-good waveform cache for recovery.  A trusted one is bound to its file by full witness,
    which the hard link and rename of a publication change; the file's digest lets recovery renew that
    binding by proving that the restored bytes are the same."""
    from library.management.commands.analyze_tracks import get_waveforms_dir
    from library.models import Track
    from library.services import waveform_cache

    copy = _file(prepared.dest, "cache")
    copy.unlink(missing_ok=True)
    track = Track.objects.filter(pk=prepared.prior_track_id).first() if prepared.prior_track_id else None
    if track is None:
        return None
    try:
        shutil.copyfile(waveform_cache.canonical_path(get_waveforms_dir(), track.pk), copy)
    except FileNotFoundError:
        return None
    trusted = prepared.prior is not None and waveform_cache.validate(track).trusted
    return {"digest": _digest(prepared.dest) if trusted else None}


def _commit(batch, kept):
    from library.management.commands.sync_track_file import sync_track_file
    from library.models import Track

    using = router.db_for_write(Track)
    batch = sorted(batch, key=lambda prepared: str(prepared.dest))
    xid, results = None, []
    try:
        with transaction.atomic(using=using, durable=True):
            for prepared in batch:
                source_paths.acquire(prepared.dest, using, timeout_ms=source_paths.REGISTRATION_LOCK_TIMEOUT_MS)
            with connections[using].cursor() as cursor:
                cursor.execute("SELECT set_config('lock_timeout', %s, true)", [f"{ROW_LOCK_TIMEOUT_MS}ms"])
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
                cursor.execute("SELECT pg_current_xact_id()::text")
                xid = cursor.fetchone()[0]
            for prepared in batch:
                _journal(prepared, xid, kept[prepared.dest])
            for prepared in batch:
                os.replace(prepared.staged, prepared.dest)
                _fsync_dir(prepared.dest.parent)
                track, created = sync_track_file(str(prepared.dest), prepared=prepared)
                results.append({"path": str(prepared.dest), "track_id": track.pk, "created": created})
    except BaseException as exc:
        committed = xid is not None and _transaction_state(xid, using) == "committed"
        for prepared in batch:
            _release(prepared, committed)
        outcomes = [_resolve(key(prepared.dest)) for prepared in batch] if xid else []
        for prepared in batch:
            if not os.path.lexists(_file(prepared.dest, "json")):
                _file(prepared.dest, "cache").unlink(missing_ok=True)
        if not isinstance(exc, Exception):
            raise
        if not committed:
            failed = batch[min(len(results), len(batch) - 1)].dest
            raise _failure(exc, failed, batch, outcomes) from exc
    else:
        for prepared in batch:
            _release(prepared, True)
            _finish(key(prepared.dest))
    return results


def _unchanged(before, now) -> bool:
    return before is None and now is None or audio_identity.same_witness(before, now)


def _failure(exc, path, batch, outcomes) -> PublicationFailed:
    uncertain = any(outcome in (PENDING, UNRESOLVED) for outcome in outcomes)
    if isinstance(exc, PublicationFailed):
        failure = exc
    else:
        kind = "storage" if isinstance(exc, OSError) else "database" if isinstance(exc, DatabaseError) else "publication"
        failure = PublicationFailed(kind, f"publishing failed after validation: {type(exc).__name__}: {exc}", path=path)
    failure.last_good = ("uncertain" if uncertain else
                         "none" if all(prepared.prior is None for prepared in batch) else "retained")
    return failure


def _release(prepared, committed):
    """Finish the waveform promotion the way the transaction went."""
    promotion, prepared.promotion = prepared.promotion, None
    if promotion is not None:
        with contextlib.suppress(Exception):     # an undo that fails is repeated from the kept copy
            promotion.discard() if committed else promotion.undo()


def _journal(prepared, xid, kept):
    """Durable evidence of what is about to be replaced, written before the first rename."""
    previous = _file(prepared.dest, "prev")
    previous.unlink(missing_ok=True)
    if prepared.prior is not None:
        os.link(prepared.dest, previous)
    _write_json(_file(prepared.dest, "json"), {
        "path": str(prepared.dest), "xid": xid, "track_id": prepared.prior_track_id, "prior": prepared.prior,
        "staged": prepared.witness, "cache": kept, "started": time.time()})


# ------------------------------------------------------------------ recovery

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
    """End the fence (one rename), then drop what recovery would have used."""
    with contextlib.suppress(FileNotFoundError):
        os.replace(_file(name, "json"), _file(name, "done"))
    for suffix in ("prev", "cache"):
        _file(name, suffix).unlink(missing_ok=True)
    _fsync_dir(_root() / CONTROL_DIRNAME)


def _resolve(name) -> str | None:
    """Finish one journaled publication; the caller holds its exclusive lock.  Repeatable at any point."""
    from library.models import Track

    journal = _read_json(_file(name, "json"))
    if journal is None:
        return None
    try:
        path, staged, prior = Path(journal["path"]), journal["staged"], journal["prior"]
        track_id, xid = journal["track_id"], journal["xid"]
    except (KeyError, TypeError):
        return UNRESOLVED                # unreadable evidence: keep the file fenced
    previous, live = _file(name, "prev"), audio_identity.stat_source(path)
    same = audio_identity.same_content_witness
    state = _transaction_state(xid, router.db_for_write(Track))
    if state == "in progress":
        return PENDING                   # its database session has not ended yet
    if state == "committed":
        outcome = COMPLETED
    elif state is None and not same(live, prior) and _track_at(path) is not None:
        outcome = UNRESOLVED             # the server kept no record, and the file was already replaced
    elif _track_at(path) != track_id:
        # Recalled, moved or registered by someone else since: never bring the old audio back.
        if same(live, staged) and _track_at(path) is None:
            path.unlink()
        outcome = DISCARDED
    elif live is not None and not same(live, staged) and not same(live, prior):
        outcome = DISCARDED              # replaced again by an unguarded writer, which owns it now
    else:
        if not same(live, prior):
            if prior is not None:
                os.replace(previous, path)
            else:
                path.unlink(missing_ok=True)
            _fsync_dir(path.parent)
        previous.unlink(missing_ok=True)     # before the witness is renewed: dropping a link changes ctime
        _restore_cache(name, path, track_id, journal.get("cache"))
        outcome = RESTORED
    if outcome != UNRESOLVED:
        _finish(name)
    return outcome


def _restore_cache(name, path, track_id, kept):
    """Put the last-good waveform cache back.  If it was trusted, renew its file witness -- only after the
    restored file's bytes are proved identical to the ones it was made from.  Display data: never fatal."""
    from library.management.commands.analyze_tracks import get_waveforms_dir
    from library.services import waveform_cache

    if track_id is None:
        return
    copy = _file(name, "cache")
    try:
        if kept is None:
            waveform_cache.remove(track_id, get_waveforms_dir())
            return
        before = audio_identity.stat_source(path)
        if kept["digest"] and _digest(path) == kept["digest"] \
                and audio_identity.same_witness(before, audio_identity.stat_source(path)):
            payload = json.loads(copy.read_text(encoding="utf-8"))
            payload["source"] = before
            _write_json(copy, payload)
        waveform_cache.restore_file(track_id, copy, get_waveforms_dir())
    except Exception as exc:  # noqa: BLE001
        print(f"  Waveform cache of Track {track_id} not restored ({type(exc).__name__}: {exc}); "
              f"refresh its waveform")


def recover_all():
    """Finish every interrupted publication that nobody is working on (analysis timer, or an operator)."""
    outcomes = {}
    if not (_root() / CONTROL_DIRNAME).is_dir():
        return outcomes
    for journal in sorted((_root() / CONTROL_DIRNAME).glob("*.json")):
        path = (_read_json(journal) or {}).get("path")
        try:
            with _exclusive([journal.stem], "lock", 0):
                outcome = _resolve(journal.stem)
        except PublicationFailed:
            continue                     # its publisher is alive
        except Exception as exc:  # noqa: BLE001 -- one damaged entry must not stop the timer
            print(f"  Interrupted delivery {journal.stem} not recovered: {type(exc).__name__}: {exc}")
            outcome = UNRESOLVED
        if outcome:
            _report_recovery(journal.stem, Path(path) if path else None, outcome)
            outcomes[journal.stem] = outcome
    _sweep()
    return outcomes


# ------------------------------------------------------------------ reporting

def _brief(text) -> str:
    """One short line for a text message, without server paths or the decoder's memory addresses (which would
    make every repeat of one failure look new)."""
    text = re.sub(r" @ 0x[0-9a-f]+", "", str(text))
    text = " ".join(str(text).replace(str(_root()), "").replace(f"/{CONTROL_DIRNAME}/", "").split())
    return text if len(text) <= 220 else text[:217] + "..."


def _program(path: Path) -> str:
    from library.models import Category
    with contextlib.suppress(DatabaseError):
        name = Category.objects.filter(code=path.parent.name).values_list("name", flat=True).first()
        if name:
            return name
    return path.parent.name


def failure_facts(failure: PublicationFailed, paths) -> dict:
    """The five things an operator needs to know."""
    failed = Path(failure.path) if failure.path else None
    last_good = {"retained": "Yes, the previous audio is unchanged and still airs",
                 "none": "There was no previous audio",
                 "uncertain": "Not confirmed; the engine will not play this file until recovery finishes"}
    if failure.code == "validation":
        action = "Yes: check the source and deliver this episode again"
    elif failure.last_good == "uncertain":
        action = "Yes, if this does not recover within a few minutes"
    else:
        action = "Yes: run the delivery again; if it repeats, check the server"
    return {"program": _program(failed or Path(paths[0])),
            "segment": failed.name if failed else ", ".join(Path(path).name for path in paths),
            "reason": _brief(failure), "published": False, "last_good": last_good[failure.last_good],
            "operator_action": action, "code": failure.code}


def report_failure(failure: PublicationFailed, facts: dict, paths) -> str:
    """One critical event and one alert to the station's notification recipients (email and SMS gateways).

    An identical failure (same file, reason and audio) is repeated at most daily, and different failures of
    one file at most once per the configured cooldown, however often its script retries.  Never raises."""
    name = key(failure.path or paths[0])
    return _alert(name, f"{failure.code}:{failure.fingerprint}", f"{facts['program']} NOT UPDATED", [
        f"Segment: {facts['segment']}", f"Reason: {facts['reason']}", "New audio published: No",
        f"Last-good audio kept: {facts['last_good']}", f"Action needed: {facts['operator_action']}"], facts)


def report_success(paths) -> None:
    """Close the incident of a delivery that had been reported as failing."""
    for path in paths:
        incident = _file(path, "incident")
        if os.path.lexists(incident):
            incident.unlink(missing_ok=True)
            _send("info", f"{_program(path)} delivery recovered", [
                f"Segment: {path.name}", "New audio published: Yes", "Action needed: No"], {"path": path.name})


def _report_recovery(name, path, outcome):
    if outcome in (None, PENDING):
        return
    label, segment = (_program(path), path.name) if path else ("A recurring file", name)
    if outcome == COMPLETED:
        _emit("info", f"{label}: interrupted delivery had completed", {"segment": segment})
    elif outcome == DISCARDED:
        _emit("warning", f"{label}: interrupted delivery discarded; its file has another owner", {"segment": segment})
    else:
        restored = outcome == RESTORED
        _alert(name, f"recovery:{outcome}", f"{label} NOT UPDATED", [
            f"Segment: {segment}", "Reason: the delivery was interrupted while publishing",
            "New audio published: No" if restored else "New audio published: Not confirmed",
            "Last-good audio kept: " + ("Yes, it was restored and airs again" if restored else
                                        "Not confirmed; the engine will not play this file"),
            "Action needed: Yes: " + ("run the delivery again" if restored else
                                      "recall this file, then run the delivery again")], {"segment": segment})


def _alert(name, fingerprint, title, lines, detail) -> str:
    try:
        from monitoring.models import NotificationConfig

        _control()
        incident, now = _read_json(_file(name, "incident")) or {}, time.time()
        age = now - float(incident.get("notified") or 0)
        cooldown = NotificationConfig.load().cooldown_minutes * 60
        if age < (REPEAT_SAME_FAILURE_SECONDS if incident.get("fingerprint") == fingerprint
                  and incident.get("status") != "failed" else cooldown):
            return "suppressed"
        status = _send("critical", title, lines, detail)
        _write_json(_file(name, "incident"), {"fingerprint": fingerprint, "notified": now, "status": status})
        return status
    except Exception as exc:  # noqa: BLE001 -- reporting never changes a publication's outcome
        print(f"  Delivery failure not reported: {type(exc).__name__}: {exc}")
        return "failed"


def _emit(level, title, detail):
    from monitoring.models import emit_event
    emit_event(category="media_delivery", level=level, title=title[:200], detail=detail)


def _send(level, title, lines, detail) -> str:
    from monitoring.services.notify import send_operational_email

    _emit(level, title, detail)
    prefix = "[IsadoraAir] CRITICAL: " if level == "critical" else "[IsadoraAir] "
    return send_operational_email(prefix + title, "\n".join(lines))
