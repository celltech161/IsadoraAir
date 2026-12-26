"""Trusted waveform caches: format, validation and the only writer (roadmap 1.21, r0123).

A waveform cache (``<WAVEFORMS_DIR>/<track id>.json``, recorded as ``Track.waveform_path``) may be
*displayed* when it is readable; it may feed a *marker calculation* (Repick) only when it is
**trusted**: the version-2 format below, computed from audio whose decoded identity
(library.services.audio_identity) was established for the very file the Track names now.

Version 2::

    {"schema": "isadoraair.waveform", "schema_version": 2, "track_id": <int>,
     "audio_identity": {algorithm, sha256, sample_rate, channels, sample_format, frames, decoder} | null,
     "source": {path, dev, ino, size, mtime_ns, ctime_ns},     # the file the identity was taken from
     "analysis": {"sample_rate", "window_seconds", "waveform_points"},
     "generation": {"writer", "started_ns"},                  # decode start; a later decode wins
     "analysis_duration": <float > 0>,
     "envelope_times": [...], "envelope_db": [...],         # same length >= 1, finite, ascending
     "samples_left": [...], "samples_right": [...],         # same length >= 1, integers 0..255
     "marker_revision": <int>, "markers": {<the eight markers>},   # the Track's markers at promotion
     "cue_in_seconds": ..., "next_start": ...}              # legacy reader fields (same snapshot)

Trust re-verification is bounded: the cache's identity is current while the Track's file still
has the recorded source witness (path, device, inode, size, mtime and the kernel-maintained ctime,
which no ordinary write, rename or metadata change leaves untouched). Any difference -- a tag
edit, a replacement, a move -- makes the cache *unverified* until a decode (Reanalyze Track or
automatic analysis) re-establishes the identity; no request ever trusts a cache on path or time alone,
and none decodes audio merely to check trust.

Waveform trust and marker freshness are separate: a trusted cache whose marker snapshot predates
the Track's current marker revision is ``trusted_stale_markers`` -- its samples and envelope
remain good, and readers take the markers from the database. A snapshot that claims a newer
revision than the database, or different values at the same revision, is ``inconsistent``.

Every replacement of a cache file goes through this module (``promote``, ``install_file``,
``restore_file``, ``remove``): under a per-Track lock (``flock`` on
``<WAVEFORMS_DIR>/.locks/<id>.lock`` -- one location per station whatever directory is written,
so a publisher's scratch analysis and the real cache serialize too; bounded wait), staged in
the destination directory, validated,
renamed atomically over the old file and made durable (file and directory ``fsync``). A failure
at any point leaves the previous cache in place. Lock order: a holder of a cache lock never waits
for a database row lock (it only reads), so a writer may take the cache lock while it holds a
Track row lock and nothing can deadlock; nobody decodes audio while holding the cache lock.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import secrets
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from library.services import audio_identity

SCHEMA = "isadoraair.waveform"
SCHEMA_VERSION = 2
M2_SCHEMA_VERSION = 3
MAX_BYTES = 64 * 1024 * 1024
#: The cache's analysed duration may differ from the stored duration by this much (absolute or relative).
DURATION_TOLERANCE_SECONDS = 1.0
DURATION_TOLERANCE_RATIO = 0.02
ENVELOPE_DB_FLOOR, ENVELOPE_DB_CEILING = -120.0, 0.5
LOCK_DIRNAME = ".locks"
LOCK_TIMEOUT_SECONDS = 15.0
PREVIOUS_SUFFIX = ".prev"
DELETED_SUFFIX = ".deleted"

# Verdicts
MISSING, UNREADABLE, MALFORMED, WRONG_TRACK, INCONSISTENT = "missing", "unreadable", "malformed", "wrong_track", \
    "inconsistent"
UNSUPPORTED, LEGACY, UNVERIFIED_AUDIO, INCOMPLETE = "unsupported", "legacy", "unverified_audio", "incomplete"
TRUSTED, TRUSTED_STALE_MARKERS = "trusted", "trusted_stale_markers"
RANGE_VERIFIED, RANGE_VERIFIED_STALE_MARKERS = "range_verified", "range_verified_stale_markers"


@dataclass
class Verdict:
    status: str
    reason: str
    payload: dict | None = field(default=None, repr=False)

    @property
    def trusted(self) -> bool:
        """Derived from the Track's current file, all of which passes the strict decoder."""
        return self.status in (TRUSTED, TRUSTED_STALE_MARKERS)

    @property
    def range_verified(self) -> bool:
        """Derived from the audio's own bytes in the Track's current file, which the strict decoder refuses as a whole
        (library.services.range_analysis). Never ``trusted``."""
        return self.status in (RANGE_VERIFIED, RANGE_VERIFIED_STALE_MARKERS)

    @property
    def incomplete_end(self) -> bool:
        """Range verified, but the file's last MP3 frame is incomplete: the end of the recording may be missing."""
        return self.range_verified and _cut(self.payload)

    @property
    def measurable(self) -> bool:
        """The envelope is exactly that of the current audio: it may feed a cue-point calculation, and an approval may
        name that audio. Says nothing about the file, its completeness or its use on air. Every user of this instead
        of ``trusted`` is listed in docs/RANGE_ANALYSIS.md."""
        return self.trusted or self.range_verified

    @property
    def markers_current(self) -> bool:
        return self.status in (TRUSTED, RANGE_VERIFIED)

    @property
    def displayable(self) -> bool:
        return self.measurable or self.status in (UNVERIFIED_AUDIO, LEGACY)


class WaveformBusy(Exception):
    """Another writer holds this Track's cache lock (or operation lock)."""


class PromotionRefused(Exception):
    """A staged cache was not promoted; the previous cache is untouched. ``code`` says why."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# ------------------------------------------------------------------ reading and validation

def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _int(value, minimum=0) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def _structure_problem(payload: dict, *, versioned: bool) -> str | None:
    duration = payload.get("analysis_duration")
    if not _number(duration) or duration <= 0:
        return "analysis_duration is not a positive finite number"
    times, levels = payload.get("envelope_times"), payload.get("envelope_db")
    if not isinstance(times, list) or not isinstance(levels, list):
        return "envelope_times/envelope_db missing"
    if not times or len(times) != len(levels):
        return "envelope_times and envelope_db are empty or of different lengths"
    if not all(_number(t) for t in times) or not all(_number(v) for v in levels):
        return "envelope contains non-numeric or non-finite values"
    if times[0] < 0 or any(b <= a for a, b in zip(times, times[1:])):
        return "envelope_times are negative or not strictly increasing"
    window = (payload.get("analysis") or {}).get("window_seconds") if versioned else None
    slack = window if _number(window) and window > 0 else max(times[-1] - times[-2], 0.0) if len(times) > 1 else 0.5
    if times[-1] > duration + slack + 1e-6:
        return "envelope extends past analysis_duration"
    if any(v < ENVELOPE_DB_FLOOR - 1e-6 or v > ENVELOPE_DB_CEILING for v in levels):
        return "envelope_db outside the analyzer's range"
    left, right = payload.get("samples_left"), payload.get("samples_right")
    if not isinstance(left, list) or not isinstance(right, list) or len(left) != len(right):
        return "samples_left/samples_right missing or of different lengths"
    if not all(isinstance(s, int) and not isinstance(s, bool) and 0 <= s <= 255 for s in left + right):
        return "stereo samples are not integers 0..255"
    return None


def _v2_metadata_problem(payload: dict) -> str | None:
    analysis = payload.get("analysis")
    if not isinstance(analysis, dict) or not _int(analysis.get("sample_rate"), 1) \
            or not _number(analysis.get("window_seconds")) or analysis["window_seconds"] <= 0 \
            or not _int(analysis.get("waveform_points"), 1):
        return "invalid analysis metadata"
    generation = payload.get("generation")
    if not isinstance(generation, dict) or not _int(generation.get("started_ns"), 1) \
            or not isinstance(generation.get("writer"), str):
        return "invalid generation metadata"
    source = payload.get("source")
    if not isinstance(source, dict) or not isinstance(source.get("path"), str) or not all(
            _int(source.get(name)) for name in audio_identity.WITNESS_FIELDS if name != "path"):
        return "invalid source metadata"
    identity = payload.get("audio_identity")
    if identity is not None and not audio_identity.well_formed(identity):
        return "malformed audio identity"
    from library.services import cue_markers
    revision, markers = payload.get("marker_revision"), payload.get("markers")
    if not _int(revision) or not isinstance(markers, dict) or set(markers) != set(cue_markers.MARKERS) \
            or not all(value is None or _number(value) for value in markers.values()):
        return "incomplete marker snapshot"
    return None


def _duration_mismatch(track_duration, analysis_duration) -> bool:
    if not _number(track_duration) or track_duration <= 0:
        return False
    tolerance = max(DURATION_TOLERANCE_SECONDS, DURATION_TOLERANCE_RATIO * track_duration)
    return abs(analysis_duration - track_duration) > tolerance


def _reject_constant(name):
    raise ValueError(f"non-finite JSON constant {name}")


def read(path) -> tuple[dict | None, Verdict | None]:
    """Parse a cache file defensively: (payload, None) or (None, failing verdict)."""
    if not path:
        return None, Verdict(MISSING, "no waveform cache recorded for this Track")
    path = Path(path)
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None, Verdict(MISSING, f"waveform cache {path.name} does not exist")
    except OSError as exc:
        return None, Verdict(UNREADABLE, f"waveform cache {path.name} cannot be read: {exc.strerror}")
    if not os.path.isfile(path):
        return None, Verdict(UNREADABLE, f"waveform cache {path.name} is not a regular file")
    if info.st_size > MAX_BYTES:
        return None, Verdict(UNREADABLE, f"waveform cache {path.name} is implausibly large")
    try:
        payload = json.loads(path.read_bytes().decode("utf-8"), parse_constant=_reject_constant)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        return None, Verdict(MALFORMED, f"waveform cache {path.name} is not valid JSON ({type(exc).__name__})")
    if not isinstance(payload, dict):
        return None, Verdict(MALFORMED, f"waveform cache {path.name} is not a JSON object")
    return payload, None


def identity_consistent(identity, analysis_duration, window_seconds) -> bool:
    """The identified audio lasts as long as the envelope says (within two analysis windows)."""
    return audio_identity.duration_matches(identity, analysis_duration, window_seconds)


def check_payload(payload: dict, track_id: int, structure_problem=_structure_problem) -> Verdict | None:
    """Track-independent checks of a parsed payload: a failing verdict, or None (well formed)."""
    found = payload.get("track_id")
    if not _int(found) or found != track_id:
        return Verdict(WRONG_TRACK, f"the cache names Track {found!r}, not {track_id}")
    version = payload.get("schema_version")
    if "schema" in payload or "schema_version" in payload:
        if payload.get("schema") != SCHEMA or type(version) is not int or version not in (
                SCHEMA_VERSION, M2_SCHEMA_VERSION):
            return Verdict(UNSUPPORTED, f"unsupported cache schema {payload.get('schema')!r} "
                                        f"version {payload.get('schema_version')!r}")
        versioned = True
    else:
        versioned = False
    problem = structure_problem(payload, versioned=versioned) or (_v2_metadata_problem(payload) if versioned else None)
    if problem:
        return Verdict(MALFORMED, problem)
    if versioned:
        from library.services.stereo_analysis import ENVELOPE_METHOD

        method = payload["analysis"].get("envelope_method")
        if version == M2_SCHEMA_VERSION and method != ENVELOPE_METHOD:
            return Verdict(UNSUPPORTED, "unknown or missing M2 envelope method")
        if version == M2_SCHEMA_VERSION and payload.get("audio_identity") is None:
            return Verdict(MALFORMED, "M2 cache lacks its audio identity")
        if version == SCHEMA_VERSION and "envelope_method" in payload["analysis"]:
            return Verdict(MALFORMED, "version-2 cache cannot declare an envelope method")
        identity, window = payload["audio_identity"], payload["analysis"]["window_seconds"]
        if identity is not None and not identity_consistent(identity, payload["analysis_duration"], window):
            return Verdict(INCONSISTENT, f"the identified audio lasts "
                                         f"{identity['frames'] / identity['sample_rate']:.3f}s but the envelope "
                                         f"{payload['analysis_duration']:.3f}s")
    return None


def _ranged(payload) -> bool:
    # The engine loads audio_identity when it starts and this module at its first Cue Out, which can be after an update.
    # Beside the audio_identity of an earlier release a range cache is unverified, and all else is as before.
    return payload["audio_identity"]["algorithm"] == getattr(audio_identity, "RANGE_ALGORITHM", None) or _cut(payload)


def _cut(payload) -> bool:
    return payload["audio_identity"]["algorithm"] == getattr(audio_identity, "CUT_ALGORITHM", None)


def range_problem(payload) -> str:
    """Why a cache's claim to be measured on an audio range is not accepted; empty if it is. A strict identity must not
    come with such a claim, nor a range identity without a complete one."""
    evidence, source = payload.get("verification"), payload["source"]
    if not _ranged(payload):
        return "" if evidence is None else "the cache claims a strict identity and a range verification at once"
    from library.services import media_integrity as integrity
    if payload.get("schema_version") != M2_SCHEMA_VERSION:
        return "a range verification needs a D4-P waveform"
    # Read beside an earlier media_integrity (see _ranged), a cut range is as unknown as to that release.
    cut = _cut(payload)
    method = getattr(integrity, "STRICT_RANGE_CUT", None) if cut else integrity.STRICT_RANGE
    if not isinstance(evidence, dict) or method is None or evidence.get("method") != method:
        return "the cache does not say how its audio range was verified"
    if evidence.get("inspector") != integrity.INSPECTOR:
        return "its audio range was verified by rules this release does not use"
    if evidence.get("completeness") not in ((integrity.INCOMPLETE,) if cut else (integrity.COMPLETE, integrity.NO_LOSS_FOUND)):
        return "its audio range was not found free of losses"
    findings = evidence.get("findings")
    if not isinstance(findings, list) or not all(isinstance(code, str) and code in integrity.FINDINGS for code in findings) \
            or cut != ("partial_final_frame" in findings) \
            or set(findings) & (integrity.AUDIO_FINDINGS | integrity.DOUBTS) - {"partial_final_frame"}:
        return "its audio range comes with findings that rule it out"
    span = evidence.get("range")
    if not isinstance(span, dict) or not _int(span.get("offset")) or not _int(span.get("end"), 1) \
            or not span["offset"] < span["end"] <= source["size"]:
        return "its audio range does not lie within the file"
    if cut and (not isinstance(evidence.get("last_frame"), dict) or evidence["last_frame"].get("offset") != span["end"]):
        return "its audio range does not end at the incomplete frame"
    return ""


def validate(track, path=None) -> Verdict:
    """The cache's verdict for ``track`` (default path: ``track.waveform_path``). Reads the cache and
    stats the Track's file; never decodes audio."""
    payload, failure = read(path if path is not None else track.waveform_path)
    return failure or validate_payload(track, payload)


def validate_payload(track, payload, structure_problem=_structure_problem) -> Verdict:
    """``validate`` for a payload its caller has parsed. ``structure_problem`` is for a caller with a faster check of
    the envelope (hidden_track_detection, which reads the whole library)."""
    from library.services import cue_markers
    failure = check_payload(payload, track.pk, structure_problem)
    if failure:
        return failure
    if _duration_mismatch(track.duration_seconds, payload["analysis_duration"]):
        return Verdict(INCONSISTENT, f"the cache's analysed duration {payload['analysis_duration']:.3f}s does not "
                                     f"match the Track's {track.duration_seconds:.3f}s")
    if "schema" not in payload:
        return Verdict(LEGACY, "legacy waveform cache (no version-2 identity): display only", payload)
    if not payload["samples_left"]:
        return Verdict(INCOMPLETE, "the cache has no stereo waveform samples (the stereo decode failed)", payload)
    revision, markers = payload["marker_revision"], payload["markers"]
    if revision > track.cue_marker_revision or (
            revision == track.cue_marker_revision
            and any(not cue_markers._same(markers[name], getattr(track, name)) for name in cue_markers.MARKERS)):
        return Verdict(INCONSISTENT, f"the cache's marker snapshot (revision {revision}) contradicts the "
                                     f"Track's markers (revision {track.cue_marker_revision})")
    if payload["audio_identity"] is None:
        return Verdict(UNVERIFIED_AUDIO, "the audio could not be identified when this cache was made", payload)
    ranged = _ranged(payload)
    if payload["audio_identity"]["algorithm"] != audio_identity.ALGORITHM and not ranged:
        return Verdict(UNVERIFIED_AUDIO, "the cache's audio identity uses an unsupported algorithm", payload)
    problem = range_problem(payload)
    if problem:
        return Verdict(UNVERIFIED_AUDIO, problem, payload)
    source = payload["source"]
    if source["path"] != str(track.filepath):
        return Verdict(UNVERIFIED_AUDIO, "the cache was made from a different file path", payload)
    if not audio_identity.same_witness(source, audio_identity.stat_source(track.filepath)):
        return Verdict(UNVERIFIED_AUDIO, "the Track's file changed since the cache was made (refresh the waveform)",
                       payload)
    if revision < track.cue_marker_revision:
        return Verdict(RANGE_VERIFIED_STALE_MARKERS if ranged else TRUSTED_STALE_MARKERS,
                       f"{'range-verified' if ranged else 'trusted'} waveform; its marker snapshot (revision {revision}) "
                       f"predates the Track's (revision {track.cue_marker_revision})", payload)
    if ranged:
        return Verdict(RANGE_VERIFIED, "verified on the audio's own bytes, not on the whole file", payload)
    return Verdict(TRUSTED, "trusted", payload)


def current_audio_revision(track) -> str | None:
    """The decoded-audio revision of the Track's file, when a trusted cache establishes it (no decode). Strict
    only."""
    verdict = validate(track)
    return audio_identity.revision(verdict.payload["audio_identity"]) if verdict.trusted else None


def measured_audio_revision(track) -> str | None:
    """The revision a cue-point edit or approval names and playout's Cue Out goes by: strict, or ``range:...`` from a
    range-verified cache."""
    return measured_revision_of(validate(track))


def measured_revision_of(verdict) -> str | None:
    return audio_identity.measured_revision(verdict.payload["audio_identity"]) if verdict.measurable else None


# ------------------------------------------------------------------ building

def build_payload(track_id, *, identity, source, analysis, writer, started_ns, analysis_duration, times,
                  envelope_db, samples_left, samples_right, envelope_method=None) -> dict:
    """The marker snapshot is added at promotion (``promote``)."""
    metadata = dict(analysis)
    version = SCHEMA_VERSION
    if envelope_method is not None:
        metadata["envelope_method"] = envelope_method
        version = M2_SCHEMA_VERSION
    return {"schema": SCHEMA, "schema_version": version, "track_id": int(track_id),
            "audio_identity": identity, "source": dict(source), "analysis": metadata,
            "generation": {"writer": writer, "started_ns": int(started_ns)},
            "analysis_duration": analysis_duration, "envelope_times": times, "envelope_db": envelope_db,
            "samples_left": samples_left, "samples_right": samples_right}


# ------------------------------------------------------------------ locking and promotion

def canonical_path(wave_dir, track_id) -> Path:
    return Path(wave_dir) / f"{int(track_id)}.json"


def lock_dir() -> Path:
    """The station's waveform lock directory: ``<WAVEFORMS_DIR>/.locks``."""
    from django.conf import settings
    path = Path(getattr(settings, "WAVEFORMS_DIR", "/srv/isadoraair/waveforms")) / LOCK_DIRNAME
    os.makedirs(path, 0o755, exist_ok=True)
    return path


def _open_lock(name):
    # Read-only is enough for flock, so a lock file another service user created still opens.
    return os.open(lock_dir() / name, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)


def _acquire_track_lock(track_id, timeout):
    """Acquire and return the per-Track flock fd; the caller owns and closes it."""
    fd = _open_lock(f"{int(track_id)}.lock")
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise WaveformBusy(f"the waveform cache of Track {track_id} is locked by another writer") \
                        from None
                time.sleep(0.05)
    except BaseException:
        os.close(fd)
        raise


def _deleted_marker(track_id) -> Path:
    return lock_dir() / f"{int(track_id)}{DELETED_SUFFIX}"


def _mark_track_deleted(track_id) -> None:
    """Persist the deletion fence while the caller holds this Track's lock."""
    marker = _deleted_marker(track_id)
    try:
        fd = os.open(
            marker,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644,
        )
    except FileExistsError:
        # An earlier committed delete already fenced this id.  Do not require
        # write access to a marker another service user may have created.
        if not stat.S_ISREG(marker.lstat().st_mode):
            raise OSError(f"waveform deletion fence is not a regular file: {marker}")
        return
    try:
        os.write(fd, b"deleted\n")
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(marker.parent)


def _clear_deleted_marker(track_id) -> None:
    marker = _deleted_marker(track_id)
    try:
        marker.unlink()
    except FileNotFoundError:
        return
    _fsync_dir(marker.parent)


@contextlib.contextmanager
def track_lock(wave_dir, track_id, *, timeout=LOCK_TIMEOUT_SECONDS):
    """The per-Track cache lock (cross-process ``flock``); WaveformBusy after ``timeout`` seconds.
    ``wave_dir`` names the directory being written; the lock itself is per Track, station-wide."""
    fd = _acquire_track_lock(track_id, timeout)
    try:
        yield
    finally:
        os.close(fd)


def _fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _stage(directory, track_id, data: bytes) -> Path:
    staged = Path(directory) / f".{int(track_id)}.json.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o666)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        staged.unlink(missing_ok=True)
        raise
    os.close(fd)
    return staged


@dataclass
class Promotion:
    """A completed replacement. ``previous`` is the same-filesystem copy of the cache it replaced
    (None if there was none), kept only when the caller asked to be able to ``undo``."""
    track_id: int
    path: Path
    previous_existed: bool
    previous: Path | None = None
    lock_fd: int | None = None
    installed_witness: tuple | None = None
    payload: dict | None = field(default=None, repr=False)

    def _verify_owner(self):
        if self.lock_fd is None:
            raise PromotionRefused("finalized", "this waveform promotion has already been finalized")
        try:
            current = _file_witness(self.path)
        except FileNotFoundError:
            current = None
        if current != self.installed_witness:
            raise PromotionRefused(
                "ownership_lost",
                "the installed waveform no longer belongs to this promotion; rollback state was retained",
            )

    def _release(self):
        fd, self.lock_fd = self.lock_fd, None
        if fd is not None:
            os.close(fd)

    def undo(self):
        """Put back exactly what was there before while retaining this promotion's lock lease."""
        try:
            self._verify_owner()
            if self.previous is not None and self.previous.exists():
                os.replace(self.previous, self.path)
            elif not self.previous_existed:
                self.path.unlink(missing_ok=True)
            else:
                raise PromotionRefused("rollback_missing", "this promotion's rollback cache is missing")
            _fsync_dir(self.path.parent)
            self.previous = None
        finally:
            self._release()

    def discard(self):
        """Keep the new cache and drop only this promotion's uniquely owned rollback copy."""
        try:
            self._verify_owner()
            if self.previous is not None:
                self.previous.unlink(missing_ok=True)
                self.previous = None
                _fsync_dir(self.path.parent)
        finally:
            self._release()


    def abandon(self):
        """Release the lease and leave the canonical cache as it is: whether this promotion's transaction
        committed is unknown.  Only for a caller whose own durable copy of the previous cache decides later;
        the rollback link, a second name for the same content, is dropped."""
        previous, self.previous = self.previous, None
        try:
            if previous is not None:
                previous.unlink(missing_ok=True)
        finally:
            self._release()


def _file_witness(path: Path):
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _replace(track_id, final: Path, data: bytes, *, keep_previous: bool, lock_fd=None) -> Promotion:
    staged = _stage(final.parent, track_id, data)
    previous = final.with_name(
        f".{final.name}{PREVIOUS_SUFFIX}.{os.getpid()}.{secrets.token_hex(8)}"
    )
    existed = final.exists()
    replaced = False
    try:
        payload, failure = read(staged)
        if failure is None:
            failure = check_payload(payload, int(track_id))
        if failure is not None:
            raise PromotionRefused("invalid", f"the staged cache failed validation: {failure.reason}")
        if existed:
            os.link(final, previous)             # the same-filesystem rollback copy
        os.replace(staged, final)
        replaced = True
        _fsync_dir(final.parent)
        installed_witness = _file_witness(final)
    except BaseException as exc:
        staged.unlink(missing_ok=True)
        if replaced:
            try:
                if existed and previous.exists():
                    os.replace(previous, final)
                elif not existed:
                    final.unlink(missing_ok=True)
                _fsync_dir(final.parent)
            except BaseException as restore_exc:
                raise OSError(
                    f"waveform replacement failed and its previous cache could not be restored: {restore_exc}"
                ) from exc
        elif existed:
            previous.unlink(missing_ok=True)
        raise
    promotion = Promotion(
        int(track_id), final, existed, previous if existed else None,
        lock_fd=lock_fd if keep_previous else None,
        installed_witness=installed_witness,
    )
    if not keep_previous:
        if existed:
            try:
                previous.unlink(missing_ok=True)
            except OSError:
                # The new canonical cache was already renamed and directory-fsynced. A failure to
                # remove this operation's unique recovery link must not falsely report that the
                # old cache is still canonical; leaving the uniquely named link is safe debris.
                pass
    return promotion


def _newer_existing(final: Path, track_id, started_ns) -> bool:
    payload, failure = read(final)
    if failure or check_payload(payload, int(track_id)) or "schema" not in payload:
        return False
    return payload["generation"]["started_ns"] > started_ns


def _marker_snapshot(track_id) -> dict | None:
    from library.services import cue_markers
    row = cue_markers.snapshot(track_id)
    if row is None:
        return None
    return {"marker_revision": row["cue_marker_revision"], "markers": {name: row[name] for name in cue_markers.MARKERS},
            "cue_in_seconds": row["cue_in_seconds"], "next_start": row["next_start_seconds"]}


def promote(track_id, payload: dict, wave_dir, *, expected_source=None, keep_previous=False,
            lock_timeout=LOCK_TIMEOUT_SECONDS) -> Promotion:
    """Make ``payload`` (``build_payload``) the Track's cache in ``wave_dir``, atomically.

    Under the Track's cache lock: the Track must still exist and, with ``expected_source``, the file
    that was decoded must still be exactly that file (else ``source_changed``; whether it is still
    the Track's file is the validator's question -- a cache of another path is never trusted); a
    cache whose decode started later is
    never replaced by this older one (``superseded``); the Track's *current* markers are embedded
    as the snapshot. PromotionRefused / WaveformBusy / OSError leave the previous cache untouched."""
    from library.models import Track
    final = canonical_path(wave_dir, track_id)
    lock_fd = _acquire_track_lock(track_id, lock_timeout)
    try:
        filepath = Track.objects.filter(pk=track_id).values_list("filepath", flat=True).first()
        snapshot = _marker_snapshot(track_id)
        if filepath is None or snapshot is None:
            raise PromotionRefused("track_missing", f"Track {track_id} no longer exists")
        from library.services import media_publication
        fenced = media_publication.blocked(filepath)
        if fenced:
            raise PromotionRefused("fenced", fenced)
        if expected_source is not None and not audio_identity.same_witness(
                expected_source, audio_identity.stat_source(expected_source.get("path"))):
            raise PromotionRefused("source_changed", "the Track's file changed while the waveform was generated")
        if _newer_existing(final, track_id, payload["generation"]["started_ns"]):
            raise PromotionRefused("superseded", "a newer waveform was promoted meanwhile")
        # A primary key may be reused after a deliberate import/restore.  Its
        # visible live row is the authority to clear an older deletion fence.
        _clear_deleted_marker(track_id)
        written = {**payload, **snapshot}
        data = json.dumps(written, ensure_ascii=False, allow_nan=False).encode("utf-8")
        promotion = _replace(
            track_id, final, data, keep_previous=keep_previous,
            lock_fd=lock_fd if keep_previous else None,
        )
        promotion.payload = written        # what the file now holds, for a caller that would otherwise read it back
        if keep_previous:
            lock_fd = None                 # the Promotion owns the transaction-scoped lease
        return promotion
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


def install_file(track_id, staged_file, wave_dir, *, keep_previous=False,
                 lock_timeout=LOCK_TIMEOUT_SECONDS) -> Promotion:
    """Install a cache another directory holds (a publisher's scratch analysis), validated, atomically."""
    payload, failure = read(staged_file)
    if failure is None:
        failure = check_payload(payload, int(track_id))
    if failure is not None:
        raise PromotionRefused("invalid", f"the cache to install failed validation: {failure.reason}")
    final = canonical_path(wave_dir, track_id)
    lock_fd = _acquire_track_lock(track_id, lock_timeout)
    try:
        marker = _deleted_marker(track_id)
        if marker.exists():
            # Unlike promote(), install_file is intentionally usable by a
            # worker that cannot see its caller's still-uncommitted new Track
            # row.  Only a committed deletion fence requires a database
            # recheck; a genuine new/recreated row clears that older fence.
            from library.models import Track
            if not Track.objects.filter(pk=track_id).exists():
                raise PromotionRefused("track_missing", f"Track {track_id} no longer exists")
            _clear_deleted_marker(track_id)
        if "schema" in payload and _newer_existing(final, track_id, payload["generation"]["started_ns"]):
            raise PromotionRefused("superseded", "a newer waveform was promoted meanwhile")
        promotion = _replace(
            track_id, final, Path(staged_file).read_bytes(), keep_previous=keep_previous,
            lock_fd=lock_fd if keep_previous else None,
        )
        if keep_previous:
            lock_fd = None                 # the Promotion owns the transaction-scoped lease
        return promotion
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


def restore_file(
    track_id,
    backup_file,
    wave_dir,
    *,
    lock_timeout=LOCK_TIMEOUT_SECONDS,
    using="default",
) -> None:
    """Put a publisher's copy of the previous cache back, verbatim and atomically (its rollback)."""
    final = canonical_path(wave_dir, track_id)
    data = Path(backup_file).read_bytes()
    with track_lock(wave_dir, track_id, timeout=lock_timeout):
        from library.models import Track

        if not Track._base_manager.using(using).filter(pk=track_id).exists():
            raise PromotionRefused("track_missing", f"Track {track_id} no longer exists")
        # A legitimate recreated Track owns this id and may restore/publish;
        # clear a stale fence while holding the same lock used by deletion.
        _clear_deleted_marker(track_id)
        staged = _stage(final.parent, track_id, data)
        try:
            os.replace(staged, final)
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
        _fsync_dir(final.parent)


def remove(track_id, wave_dir=None, *, path=None, lock_timeout=LOCK_TIMEOUT_SECONDS,
           track_deleted=False, preserve_file=False, using="default") -> bool:
    """Remove a Track's cache (default: canonical) under its lock.

    ``track_deleted`` writes a durable publisher fence before touching the
    cache.  ``preserve_file`` is the fail-closed malformed-path case: fence
    future writers without guessing that the canonical file is safe to unlink.
    """
    target = Path(path) if path is not None else canonical_path(wave_dir, track_id)
    if not target.parent.is_dir():
        return False
    with track_lock(target.parent, track_id, timeout=lock_timeout):
        if track_deleted:
            from library.models import Track

            # The row check and cache decision share the publisher's per-Track
            # lock.  A deliberately recreated primary key is the current owner:
            # retain its cache and clear any older deletion fence.
            if Track._base_manager.using(using).filter(pk=track_id).exists():
                _clear_deleted_marker(track_id)
                return False
            _mark_track_deleted(track_id)
        if preserve_file:
            return False
        try:
            target.unlink()
        except FileNotFoundError:
            return False
        with contextlib.suppress(OSError):
            _fsync_dir(target.parent)
        return True
