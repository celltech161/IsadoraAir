"""Read-only Library reconciliation scan (roadmap 3.11 Phase B; see docs/LIBRARY_RECONCILIATION.md).

``Scanner(...).run()`` walks the managed media tree under ``LIBRARY_ROOT`` (never following a symlink, never
leaving the root), compares it with the committed Track rows, groups possible duplicates and gathers relink
evidence for missing Tracks, and returns a JSON-serializable report.  ``write_report``/``load_report`` keep
reports under ``REPORTS_ROOT/library-reconciliation/``: written atomically, the last complete one named by
``latest.json``; an interrupted or failed scan never replaces it.

Nothing here writes a Track row, a file, a cue marker, readiness, a waveform cache or a
``DuplicateCandidate``.  The only content reads are the bounded byte hashing of equal-size files (duplicate
evidence), the bounded decodes of relink candidates (``audio_identity``) and, only when the operator asks for it
(``verify_audio_pairs``), the bounded decodes that verify likely duplicate pairs -- all done by the
operator-run command, never in a web request.

Decoded-audio verification of likely pairs (``Scanner.upgrade_with_decoded_identity``).  A likely duplicate
finding of exactly two registered Tracks becomes ``audio_equivalent`` only with recorded proof: for each of the
two files, the full decoded-audio identity (``audio_identity``: algorithm, SHA-256 of the canonical PCM, sample
rate, frame count) bound to the file it was taken from -- its path and the six-field stat witness the walk
recorded (``FileEntry.witness``).  An identity comes from the Track's trusted waveform cache when that cache was
made from exactly the walked file (its source path, device, inode, size, mtime and ctime), and otherwise, when
verification was requested and its budget allows, from a decode in this scan of exactly the walked file: opened
once (``O_NOFOLLOW``), its ``fstat`` equal to the walk's witness, ffprobe and ffmpeg reading that open file and
never the pathname, and the open file and the pathname both still that witness afterwards
(``_decode_open_file``).  Matching identities: ``audio_equivalent``, with ``audio_verification`` evidence that
``library_duplicate_resolution`` accepts for deletion.  Different identities from the same decoder: the pair is
``uncertain``, never resolvable.  Different identities from different ffmpeg versions prove nothing: a cached
identity not made by the running ffmpeg is decoded again (verification and budget allowing), otherwise the pair
stays unverified.  Anything else -- no trusted cache and no decode, a failed or interrupted decode, an exhausted
budget -- leaves it ``likely`` with the reason recorded: no false positive.  Groups of three or more Tracks keep
the earlier label-only upgrade from trusted caches (no evidence, review only).

Bounds: at most ``verify_audio_pairs`` pairs (at most ``MAX_VERIFY_AUDIO_PAIRS``) take fresh verification -- one
slot per pair that needs any decode, taken before its first; pairs proven by trusted caches or by this scan's
earlier decodes need none.  Independently at most ``2 * verify_audio_pairs`` decodes, each file decoded at most
once per scan, and a pair starts only when everything it may need fits.  Time: ``VERIFY_AUDIO_MAX_SECONDS`` for
all of them together, and each file (probe and decode together, one deadline) gets at most
``VERIFY_DECODE_TIMEOUT_SECONDS`` and never more than what is left of the total; ffmpeg is killed at the limit.
They run one at a time, streaming (bounded memory), at the scan's own priority.

Every duplicate group of at most ``DUPLICATE_GROUP_LIMIT`` Tracks also records ``member_files``: each
duplicate-eligible member's path and walk witness (``Scanner.record_member_files``), the file identity an
operator's manual editorial resolution of a pair is bound to (``library_duplicate_resolution``).  It is the walk's
own metadata: no extra read.

Every ``category_drift`` finding likewise records ``drift``: the folder and the primary Category the scan saw, the
walked file's path, relative path and six-field witness, and the Track's ``filepath``/``filename``/``category_id``
(``drift_fingerprint``) -- the evidence a category-drift repair (``library_category_drift``) is bound to.  A report
without it (an earlier version's) stays review only.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from django.apps import apps
from django.conf import settings
from django.utils import timezone

from library.services import audio_identity, cue_markers, waveform_cache

SCHEMA = "isadoraair.library_reconciliation"
SCHEMA_VERSION = 1
REPORT_DIRNAME = "library-reconciliation"

#: The file types the importer registers (library.management.commands.import_songs.SUPPORTED_EXT).
SUPPORTED_EXT = frozenset({".mp3", ".flac", ".wav", ".m4a", ".ogg", ".oga", ".aiff", ".aif", ".mp2", ".alac"})
_SPOKEN_NAME = re.compile(r"spoken-[0-9a-f]{32}\.flac")
#: A file changed this recently may be mid-delivery (track_deletion.SOURCE_FRESHNESS_GRACE_SECONDS).
PROGRESS_SECONDS = 2            # the progress file is written this often at most
FRESH_SECONDS = 60
MAX_CANDIDATES = 5
DUPLICATE_GROUP_LIMIT = 25
DUPLICATE_DETAIL_MEMBER_LIMIT = 50
DUPLICATE_DETAIL_RESPONSE_LIMIT = 100
DUPLICATE_DETAIL_DECISION_LIMIT = 50
DURATION_TOLERANCE_SECONDS = 2.0
#: At least this share (and SUSPECT_MIN) of local Tracks missing marks the storage itself suspect.
SUSPECT_FRACTION, SUSPECT_MIN = 0.5, 20
HASH_CHUNK = 1 << 20
TRACK_CHUNK = 2000
DEFAULT_MAX_DECODES = 100
DEFAULT_MAX_HASH_BYTES = 20 * (1 << 30)
HASH_BUDGET_GIB_CHOICES = (20, 40, 80, 160)    # what the page offers; the command takes --max-hash-gb
#: Decoded-audio verification of likely duplicate pairs: off unless requested (``--verify-audio-pairs``).
VERIFY_AUDIO_PAIR_CHOICES = (25, 50, 100)       # what the page offers
MAX_VERIFY_AUDIO_PAIRS = 100                    # most pairs one scan may decode for (two decodes each at most)
VERIFY_AUDIO_MAX_SECONDS = 30 * 60              # all of one scan's verification probes and decodes together
VERIFY_DECODE_TIMEOUT_SECONDS = 300             # one file, probe and decode together; ffmpeg is killed at the limit
LIST_LIMIT = 200                       # samples kept for counted-only categories

TYPES = ("missing", "moved", "unregistered", "duplicate", "category_drift", "shared_source", "protected",
         "in_delivery", "uncertain")


class ScanError(Exception):
    """The scan cannot produce a trustworthy report (e.g. the Library root is unavailable)."""


class ScanBusy(ScanError):
    """Another scan holds the scan lock."""


class HashUncertain(Exception):
    """A file could not be bound to one stable identity for exact-byte comparison."""


def report_dir() -> Path:
    return Path(settings.REPORTS_ROOT) / REPORT_DIRNAME


def library_root() -> Path:
    return Path(getattr(settings, "LIBRARY_ROOT", "/srv/isadoraair/music"))


# --------------------------------------------------------------------------- report storage

def _write_json_atomic(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(value, handle, separators=(",", ":"))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def write_report(report: dict) -> Path:
    """Store a finished report; only a complete (or suspect) scan becomes ``latest``."""
    directory = report_dir()
    path = directory / f"scan-{report['scan_id']}.json"
    _write_json_atomic(path, report)
    pointer = {"scan_id": report["scan_id"], "file": path.name, "status": report["status"],
               "finished_at": report.get("finished_at")}
    _write_json_atomic(directory / "last_attempt.json", pointer)
    if report["status"] in ("complete", "suspect"):
        _write_json_atomic(directory / "latest.json", pointer)
    return path


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


_REPORT_CACHE: dict = {}


def load_report(scan_id: str | None = None) -> dict | None:
    """The latest complete report (or ``scan_id``'s), parsed once per file version."""
    directory = report_dir()
    if scan_id is None:
        pointer = _read_json(directory / "latest.json")
        if not isinstance(pointer, dict):
            return None
        scan_id = pointer.get("scan_id")
    if not isinstance(scan_id, str) or not re.fullmatch(r"[0-9A-Za-z-]{1,64}", scan_id):
        return None
    path = directory / f"scan-{scan_id}.json"
    try:
        info = path.stat()
    except OSError:
        return None
    key = (str(path), info.st_mtime_ns, info.st_size)
    if _REPORT_CACHE.get("key") != key:
        report = _read_json(path)
        if not isinstance(report, dict) or report.get("schema") != SCHEMA:
            return None
        _REPORT_CACHE.clear()
        _REPORT_CACHE.update(key=key, report=report)
    return _REPORT_CACHE["report"]


def scan_status() -> dict:
    """What the page shows about scanning: the last attempt, the latest complete scan, a running one."""
    directory = report_dir()
    running = _read_json(directory / "running.json")
    if isinstance(running, dict):
        holder = _lock_holder_alive(directory)
        running["alive"] = holder
        # By this host's clock, not the browser's.
        for name, since in (("elapsed_seconds", "started"), ("quiet_seconds", "heartbeat")):
            if isinstance(running.get(since), (int, float)):
                running[name] = max(0, round(time.time() - running[since]))
    return {"latest": _read_json(directory / "latest.json"), "last_attempt": _read_json(directory / "last_attempt.json"),
            "running": running if isinstance(running, dict) else None}


def _lock_holder_alive(directory: Path) -> bool:
    """True while a scan process holds the scan lock (a crashed scan's progress file is then stale)."""
    try:
        fd = os.open(directory / ".scan.lock", os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


@contextlib.contextmanager
def scan_lock():
    directory = report_dir()
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / ".scan.lock", os.O_RDWR | os.O_CREAT, 0o640)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ScanBusy("another library reconciliation scan is running") from None
        yield
    finally:
        os.close(fd)


# --------------------------------------------------------------------------- helpers

@dataclass
class FileEntry:
    path: str
    rel: str
    dev: int
    ino: int
    size: int
    mtime_ns: int
    ctime_ns: int
    nlink: int
    registered: bool = False
    duplicate_eligible: bool = False
    duplicate_exclusion: str = ""

    @property
    def suffix(self) -> str:
        return os.path.splitext(self.path)[1].lower()

    @property
    def name(self) -> str:
        return os.path.basename(self.path)

    def describe(self) -> dict:
        return {"path": self.path, "rel": self.rel, "size": self.size, "mtime_ns": self.mtime_ns}

    def witness(self) -> list:
        """The identity the file was walked (and, for an exact duplicate, hashed) under."""
        return [self.dev, self.ino, self.size, self.mtime_ns, self.ctime_ns, self.nlink]


def stat_witness(info) -> list:
    """The same six fields of an ``os.stat_result``, for comparison with ``FileEntry.witness()``."""
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink]


def normalized_title(title) -> str:
    text = unicodedata.normalize("NFKC", title or "").casefold()
    return " ".join(text.split())


def track_fingerprint(row: dict) -> dict:
    """The Track fields a relink depends on, as the scan saw them."""
    return {key: row.get(key) for key in ("filepath", "filename", "format", "waveform_path", "cue_marker_revision")}


def drift_fingerprint(row: dict) -> dict:
    """The Track fields a category-drift repair depends on, as the scan saw them."""
    return {key: row.get(key) for key in ("filepath", "filename", "category_id")}


def _errno_name(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, type(exc).__name__)


#: ``path_owner`` of a file that a projected spoken Track has. Deleting that Track gives the file up (docs/SPOKEN_CONTENT.md).
SPOKEN_OWNER = "spoken projection file"


def _reserved_by_active_messages():
    """``owner(path, resolved)``: why Active Messages has this path. The quarantine roots and the publication namespace
    directory are resolved once; the guard's own predicate still decides inside the namespace."""
    try:
        from active_messages import playout, track_guard
    except ImportError:              # pragma: no cover - the app is part of the project
        return lambda path, resolved: None
    quarantine_roots = tuple(track_guard._quarantine_roots())
    namespace = playout._library_root() / playout.CATEGORY_CODE
    namespaces = {str(namespace), os.path.realpath(namespace)}

    def owner(path, resolved):
        try:
            if any(resolved == root or resolved.startswith(root + os.sep) for root in quarantine_roots):
                return "Active Messages quarantine"
            if os.path.dirname(resolved) in namespaces and track_guard.reserved_destination(path) is not None:
                return "Active Messages publication namespace"
        except Exception:            # an ownership check that cannot decide is treated as protected
            return "ownership could not be determined"
        return None
    return owner


def path_owner_now(path) -> str | None:
    """``path_owner`` of ``_protection_predicates`` for one canonical path, asked of the database as it is now."""
    path = str(path)
    if _SPOKEN_NAME.fullmatch(os.path.basename(path)):
        return SPOKEN_OWNER
    try:
        SpokenAsset = apps.get_model("spoken", "SpokenAsset")
    except LookupError:
        SpokenAsset = None
    root = os.path.realpath(library_root())
    if SpokenAsset is not None and path.startswith(root + os.sep) \
            and SpokenAsset._base_manager.filter(library_relpath=os.path.relpath(path, root)).exists():
        return SPOKEN_OWNER
    return _reserved_by_active_messages()(path, path)


def _protection_predicates():
    """Callables naming paths and Track ids that belong to another subsystem (absent apps: nothing)."""
    spoken_tracks, spoken_relpaths = set(), set()
    try:
        SpokenAsset = apps.get_model("spoken", "SpokenAsset")
    except LookupError:
        SpokenAsset = None
    if SpokenAsset is not None:
        for track_id, relpath in SpokenAsset._base_manager.values_list("track_id", "library_relpath").iterator():
            if track_id is not None:
                spoken_tracks.add(track_id)
            if relpath:
                spoken_relpaths.add(relpath)
    am_tracks = set()
    try:
        Publication = apps.get_model("active_messages", "ActiveBroadcastPublication")
    except LookupError:
        Publication = None
    if Publication is not None:
        for track_id, snapshot in Publication._base_manager.values_list("track_id", "track_id_snapshot").iterator():
            am_tracks.update(t for t in (track_id, snapshot) if t is not None)
    reserved = _reserved_by_active_messages()            # resolved once per scan

    def path_owner(path: str, rel: str, resolved: str | None = None) -> str | None:
        """``resolved``: the path's realpath (the walk's paths are already canonical)."""
        name = os.path.basename(path)
        if _SPOKEN_NAME.fullmatch(name) or rel in spoken_relpaths:
            return SPOKEN_OWNER
        return reserved(path, resolved or os.path.abspath(path))

    def track_owner(track_id: int) -> str | None:
        if track_id in spoken_tracks:
            return "projected spoken Track"
        if track_id in am_tracks:
            return "Active Messages publication Track"
        return None

    return path_owner, track_owner


def track_audio_evidence(track_id, filepath, *, track=None) -> dict:
    """What a Track's own records say about its last identified audio (read only).

    ``identity`` is the decoded-audio revision its version-2 waveform cache recorded for exactly
    ``filepath``, when nothing contradicts it: no cue-point approval names other audio.  Otherwise
    ``identity`` is None and ``problems`` says why (a relink then stays manual)."""
    from library.models import Track

    evidence = {"identity": None, "source_size": None, "problems": []}
    if track is None:
        track = Track.objects.filter(pk=track_id).only(
            "filepath", "waveform_path", "duration_seconds", "cue_marker_revision", "cue_marker_state",
            *cue_markers.MARKERS,
        ).first()
    if track is None:
        evidence["problems"].append("the Track no longer exists")
        return evidence

    def value(name):
        return track.get(name) if isinstance(track, dict) else getattr(track, name)

    if value("filepath") != filepath:
        evidence["problems"].append("the Track's file path changed after this evidence was collected")
        return evidence
    cache = value("waveform_path")
    if not cache:
        evidence["problems"].append("the Track records no authoritative waveform cache")
        return evidence
    payload, failure = waveform_cache.read(cache)
    if failure is None:
        failure = waveform_cache.check_payload(payload, track_id)
    if failure is not None or payload.get("schema") != waveform_cache.SCHEMA:
        evidence["problems"].append("no version-2 waveform cache records this Track's audio identity"
                                    + (f" ({failure.reason})" if failure is not None else ""))
        return evidence
    if waveform_cache._duration_mismatch(value("duration_seconds"), payload.get("analysis_duration")):
        evidence["problems"].append("the waveform cache duration contradicts the Track")
    if not payload.get("samples_left"):
        evidence["problems"].append("the waveform cache has no complete stereo waveform")
    revision_number, markers = payload.get("marker_revision"), payload.get("markers") or {}
    if revision_number > value("cue_marker_revision") or (
            revision_number == value("cue_marker_revision")
            and any(not cue_markers._same(markers.get(name), value(name)) for name in cue_markers.MARKERS)):
        evidence["problems"].append("the waveform cache marker snapshot contradicts the Track")
    source = payload.get("source") or {}
    if isinstance(source.get("size"), int):
        evidence["source_size"] = source["size"]
    if source.get("path") != filepath:
        evidence["problems"].append("the waveform cache was made from a different file path")
    revision = audio_identity.revision(payload.get("audio_identity"))
    if revision is None:
        evidence["problems"].append("the waveform cache has no usable decoded-audio identity")
    elif payload["audio_identity"].get("algorithm") != audio_identity.ALGORITHM:
        evidence["problems"].append("the waveform cache uses an unsupported decoded-audio identity")
    state = value("cue_marker_state") or {}
    others = sorted({entry.get("audio_revision") for entry in state.values()
                     if isinstance(entry, dict) and entry.get("audio_revision")} - {revision})
    if revision is not None and others:
        evidence["problems"].append("cue-point approvals refer to different audio")
    if not evidence["problems"]:
        evidence["identity"] = revision
    return evidence


# --------------------------------------------------------------------------- the scan

class Scanner:
    def __init__(self, *, root=None, max_decodes=DEFAULT_MAX_DECODES, max_hash_bytes=DEFAULT_MAX_HASH_BYTES,
                 verify_audio_pairs=0, progress=None, now_ns=None, clock=None, max_evidence_seconds=None,
                 all_evidence=False):
        self.root_setting = Path(root) if root is not None else library_root()
        self.max_decodes = max_decodes
        self.max_hash_bytes = max_hash_bytes
        self.verify_audio_pairs = max(0, min(int(verify_audio_pairs or 0), MAX_VERIFY_AUDIO_PAIRS))
        self.verify_max_decodes = 2 * self.verify_audio_pairs
        self.verify_pairs_attempted = 0             # pairs that took a fresh-verification slot (<= verify_audio_pairs)
        self.current_decoder = None                 # the running ffmpeg's version, when verification was requested
        self.verify_decodes = 0
        self.verify_seconds = 0.0
        self.verify_deadline = None
        self.clock = clock or time.monotonic
        self.verify_counts = defaultdict(int)
        self.byte_digests: dict[str, str] = {}      # path -> SHA-256 of the files the exact phase hashed
        self.audio_memo: dict = {}                  # (dev, ino) -> (identity | None, source, reason)
        self.progress = progress or (lambda phase, done, **details: None)
        self.now_ns = now_ns or time.time_ns
        self.findings: list[dict] = []
        self.counts = defaultdict(int)
        self.errors: list[str] = []
        self.files: dict[str, FileEntry] = {}
        self.unsupported = defaultdict(int)
        self.samples = defaultdict(list)
        self.decodes = 0
        self.hashed_bytes = 0
        self.hashing = {}
        self.unhashed_files = 0                     # equal-size files the byte budget left uncompared
        self.max_evidence_seconds, self.all_evidence = max_evidence_seconds, all_evidence
        self.evidence: list = []                    # (Track values, status of its file), for integrity_evidence
        self.duplicate_decision_rows = 0
        self.duplicate_decision_group_links = 0

    # -- utilities
    def add(self, kind, reason, **fields):
        finding = {"id": f"F{len(self.findings) + 1:06d}", "type": kind, "reason": reason, **fields}
        self.findings.append(finding)
        self.counts[kind] += 1
        return finding

    def fresh(self, entry: FileEntry) -> bool:
        return self.now_ns() - max(entry.mtime_ns, entry.ctime_ns) < FRESH_SECONDS * 1_000_000_000

    @staticmethod
    def exclude_from_duplicates(entry: FileEntry | None, reason: str) -> None:
        if entry is not None:
            entry.duplicate_eligible = False
            entry.duplicate_exclusion = reason

    @staticmethod
    def include_in_duplicates(entry: FileEntry) -> None:
        entry.duplicate_eligible = True
        entry.duplicate_exclusion = ""

    def hash_became_uncertain(self, entry: FileEntry, reason: str) -> None:
        """Replace any earlier ordinary classification after a hash-time identity/I/O failure."""
        self.exclude_from_duplicates(entry, reason)
        for finding in self.findings:
            if finding["type"] == "unregistered" and (finding.get("file") or {}).get("path") == entry.path:
                finding["type"] = "uncertain"
                finding["reason"] = reason
                finding.pop("relink_candidate", None)
                self.counts["unregistered"] -= 1
                self.counts["uncertain"] += 1
                return
        if entry.registered and self.counts["healthy"]:
            self.counts["healthy"] -= 1
        self.add("uncertain", reason, file=entry.describe())

    # -- 1. the root
    def check_root(self):
        try:
            resolved = self.root_setting.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ScanError(f"the Library root {self.root_setting} is unavailable ({exc})") from None
        if not resolved.is_dir():
            raise ScanError(f"the Library root {resolved} is not a directory")
        if not os.access(resolved, os.R_OK | os.X_OK):
            raise ScanError(f"the Library root {resolved} cannot be read")
        try:
            with os.scandir(resolved) as it:
                next(it, None)
        except OSError as exc:
            raise ScanError(f"the Library root {resolved} cannot be listed ({_errno_name(exc)})") from None
        self.root = str(resolved)

    def rel(self, path: str) -> str:
        return os.path.relpath(path, self.root)

    # -- 2. the walk
    def walk(self):
        stack, seen = [self.root], 0
        while stack:
            directory = stack.pop()
            try:
                with os.scandir(directory) as entries:
                    entries = list(entries)
            except OSError as exc:
                self.add("uncertain", f"directory cannot be listed ({_errno_name(exc)})",
                         file={"path": directory, "rel": self.rel(directory)})
                continue
            for entry in entries:
                path = entry.path
                try:
                    if entry.name.startswith("."):
                        kind = "directory" if entry.is_dir(follow_symlinks=False) else "file"
                        self.counts["hidden_entries"] += 1
                        if len(self.samples["hidden"]) < LIST_LIMIT:
                            self.samples["hidden"].append({"rel": self.rel(path), "kind": kind})
                        continue
                    if entry.is_symlink():
                        self.add("uncertain", "symbolic link: not followed (it may point outside the Library)",
                                 file={"path": path, "rel": self.rel(path)})
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(path)
                        continue
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    self.add("uncertain", f"cannot be inspected ({_errno_name(exc)})",
                             file={"path": path, "rel": self.rel(path)})
                    continue
                if not stat.S_ISREG(info.st_mode):
                    self.add("uncertain", "not a regular file", file={"path": path, "rel": self.rel(path)})
                    continue
                suffix = os.path.splitext(entry.name)[1].lower()
                if suffix not in SUPPORTED_EXT:
                    self.unsupported[suffix or "(none)"] += 1
                    continue
                self.files[path] = FileEntry(path, self.rel(path), info.st_dev, info.st_ino, info.st_size,
                                             info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)
                seen += 1
                if seen % 200 == 0:
                    self.progress("walk", seen)
        self.counts["files_total"] = len(self.files)

    # -- 3. the Tracks
    def tracks(self):
        from library.models import Track

        path_owner, track_owner = _protection_predicates()
        self.path_owner = path_owner
        fields = ("id", "filepath", "filename", "title", "artist__name", "artist_id", "album__title", "category__code",
                  "category_id",
                  "duration_seconds", "format", "waveform_path", "ready2air", "isrc", "remote_url",
                  "cue_marker_revision", "cue_marker_state", *cue_markers.MARKERS)
        from library.services.integrity_evidence import FIELDS as evidence_fields
        by_inode = defaultdict(list)
        self.missing, self.metadata = [], []
        local = done = 0
        total = Track.objects.count()
        for values in Track.objects.order_by("id").values_list(*fields).iterator(chunk_size=TRACK_CHUNK):
            row = dict(zip(fields, values))
            done += 1
            if done % TRACK_CHUNK == 0:
                self.progress("tracks", done, total=total)
            summary = self.track_summary(row)
            owner = track_owner(row["id"])
            path = row["filepath"] or ""
            entry = self.files.get(path)
            if owner or row["remote_url"]:
                if entry is not None:
                    entry.registered = True
                    self.exclude_from_duplicates(entry, owner or "remote-hosted Track")
                self.add("protected", owner or "remote-hosted Track (remote_url)", track=summary)
                continue
            if not path:
                self.add("uncertain", "the Track has no file path", track=summary)
                continue
            absolute = os.path.abspath(path)
            if not (absolute + os.sep).startswith(self.root + os.sep) or absolute == self.root:
                self.add("protected", "the Track's file is outside the managed Library root", track=summary)
                continue
            try:
                resolved = os.path.realpath(path)
            except (OSError, ValueError):
                resolved = None
            owner = path_owner(path, self.rel(absolute), resolved)
            if owner:
                if entry is not None:
                    entry.registered = True
                    self.exclude_from_duplicates(entry, owner)
                self.add("protected", owner, track=summary)
                continue
            local += 1
            alias = resolved != absolute or absolute != path
            if entry is not None:
                entry.registered = True
                self.evidence.append((SimpleNamespace(**{name: row["id" if name == "pk" else name] for name in evidence_fields}),
                                      (entry.dev, entry.ino, entry.size, entry.mtime_ns, entry.ctime_ns)))
                by_inode[(entry.dev, entry.ino)].append(row["id"])
                if alias:
                    self.add("shared_source", "the Track's path is an alias (not its canonical path)", track=summary)
                    self.exclude_from_duplicates(entry, "unsafe path alias")
                if entry.size == 0:
                    self.add("uncertain", "the Track's file is empty (0 bytes)", track=summary, file=entry.describe())
                    self.exclude_from_duplicates(entry, "empty file")
                elif not os.access(path, os.R_OK):
                    self.add("uncertain", "the Track's file cannot be read", track=summary, file=entry.describe())
                    self.exclude_from_duplicates(entry, "unreadable file")
                elif self.fresh(entry):
                    self.add("in_delivery", "the Track's file changed within the last minute (delivery or replacement "
                             "in progress?)", track=summary, file=entry.describe())
                    self.exclude_from_duplicates(entry, "in delivery")
                elif alias:
                    self.exclude_from_duplicates(entry, "unsafe path alias")
                else:
                    self.include_in_duplicates(entry)
                    self.metadata.append((row["id"], row["artist_id"], normalized_title(row["title"]),
                                          row["duration_seconds"], (row["isrc"] or "").strip().upper()))
                    self.counts["healthy"] += 1
                self.check_drift(row, summary, entry)
                continue
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                self.missing.append((row, summary))
                continue
            except OSError as exc:
                self.add("uncertain", f"the Track's file cannot be inspected ({_errno_name(exc)})", track=summary)
                continue
            if stat.S_ISLNK(info.st_mode) or alias:
                self.add("shared_source", "the Track's path is reached through a symbolic link", track=summary)
            else:
                self.add("uncertain", "the Track's file exists but was not in the scanned tree (hidden folder?)",
                         track=summary)
        self.counts["tracks_total"] = done
        self.counts["tracks_local"] = local
        for inode, track_ids in by_inode.items():
            if len(track_ids) > 1:
                for entry in self.files.values():
                    if (entry.dev, entry.ino) == inode:
                        self.exclude_from_duplicates(entry, "several Tracks share this inode")
                self.add("shared_source", "several Tracks name the same file (hardlinks)", track_ids=sorted(track_ids))

    def track_summary(self, row) -> dict:
        return {"id": row["id"], "title": row["title"], "artist": row["artist__name"] or "",
                "album": row["album__title"] or "", "category": row["category__code"] or "",
                "duration": row["duration_seconds"], "format": row["format"], "filepath": row["filepath"],
                "ready2air": row["ready2air"],
                "fingerprint": track_fingerprint(row)}

    def check_drift(self, row, summary, entry):
        parts = entry.rel.split(os.sep)
        folder = parts[0] if len(parts) > 1 else ""
        if row["category__code"] and folder != row["category__code"]:
            # ``drift``: the evidence a repair (library_category_drift) is bound to -- the walked file's path and
            # six-field witness, and the Track fields the repair depends on.  Recorded only; nothing is changed.
            self.add("category_drift", f"the file is in '{folder or '(Library root)'}', the primary category is "
                     f"'{row['category__code']}'", track=summary, file=entry.describe(),
                     drift={"folder": folder, "category": row["category__code"], "category_id": row["category_id"],
                            "path": entry.path, "rel": entry.rel, "witness": entry.witness(),
                            "fingerprint": drift_fingerprint(row)})

    # -- 4. unregistered files and storage sanity
    def unregistered(self):
        registered_inodes = {(e.dev, e.ino) for e in self.files.values() if e.registered}
        self.unregistered_entries = []
        for entry in self.files.values():
            if entry.registered:
                continue
            owner = self.path_owner(entry.path, entry.rel)
            if owner:
                self.exclude_from_duplicates(entry, owner)
                self.add("protected", owner, file=entry.describe())
            elif (entry.dev, entry.ino) in registered_inodes:
                self.exclude_from_duplicates(entry, "hardlink alias of a registered Track")
                self.add("shared_source", "a hardlink of a registered Track's file", file=entry.describe())
            elif entry.size == 0:
                self.exclude_from_duplicates(entry, "empty file")
                self.add("uncertain", "empty file (0 bytes)", file=entry.describe())
            elif not os.access(entry.path, os.R_OK):
                self.exclude_from_duplicates(entry, "unreadable file")
                self.add("uncertain", "the file cannot be read", file=entry.describe())
            elif self.fresh(entry):
                self.exclude_from_duplicates(entry, "in delivery")
                self.add("in_delivery", "changed within the last minute: may still be arriving", file=entry.describe())
            else:
                self.include_in_duplicates(entry)
                self.unregistered_entries.append(entry)

    def storage_suspect(self) -> bool:
        local = self.counts["tracks_local"]
        return len(self.missing) >= SUSPECT_MIN and len(self.missing) >= SUSPECT_FRACTION * max(local, 1)

    # -- 5. missing Tracks and relink evidence
    def missing_tracks(self, suspect: bool):
        if suspect:
            for row, summary in self.missing:
                self.add("uncertain", "the Track's file is absent, but so are most others: the Library storage may "
                         "be unavailable", track=summary)
            return
        by_name, by_size = defaultdict(list), defaultdict(list)
        for entry in self.unregistered_entries:
            by_name[entry.name].append(entry)
            by_size[(entry.size, entry.suffix)].append(entry)
        claimed = set()
        for row, summary in self.missing:
            evidence = self.track_evidence(row)
            summary["evidence"] = evidence
            suffix = os.path.splitext(row["filepath"])[1].lower()
            pool = {e.path: e for e in by_name.get(os.path.basename(row["filepath"]), [])}
            if evidence.get("source_size"):
                pool.update({e.path: e for e in by_size.get((evidence["source_size"], suffix), [])})
            candidates = sorted(pool.values(), key=lambda e: e.rel)
            if not candidates:
                self.add("missing", "the Track's file does not exist; no candidate file was found", track=summary)
                continue
            if len(candidates) > MAX_CANDIDATES:
                self.add("moved", f"{len(candidates)} possible files: too many to compare automatically; review "
                         "manually", track=summary, candidates=[self.candidate(c, row, evidence, decode=False)
                                                                 for c in candidates[:MAX_CANDIDATES]],
                         relink=None)
                continue
            described = [self.candidate(c, row, evidence) for c in candidates]
            eligible = [i for i, c in enumerate(described) if c["eligible"]]
            if len(eligible) == 1:
                relink, reason = eligible[0], "a candidate file has the Track's decoded audio: relink can be reviewed"
                claimed.add(described[eligible[0]]["path"])
            elif len(eligible) > 1:
                relink, reason = None, "more than one candidate has the Track's decoded audio: choose manually"
            else:
                relink, reason = None, "candidate files found, but none proves to be this Track's audio: manual review"
            self.add("moved", reason, track=summary, candidates=described, relink=relink)
        for entry in self.unregistered_entries:
            # The witness lets a registration confirm that this is still the file seen here (library_registration).
            self.add("unregistered", "a supported audio file no Track names", file=dict(entry.describe(), witness=entry.witness()),
                     relink_candidate=entry.path in claimed)

    def track_evidence(self, row) -> dict:
        return track_audio_evidence(row["id"], row["filepath"], track=row)

    def candidate(self, entry: FileEntry, row, evidence, *, decode=True) -> dict:
        reasons = []
        suffix = os.path.splitext(row["filepath"])[1].lower()
        if entry.suffix != suffix:
            reasons.append(f"different format ({entry.suffix} instead of {suffix})")
        reasons += evidence["problems"]
        described = {"path": entry.path, "rel": entry.rel, "size": entry.size, "name_matches":
                     entry.name == os.path.basename(row["filepath"]), "identity_match": None, "witness": None,
                     "eligible": False}
        if not reasons and decode:
            if self.decodes >= self.max_decodes:
                reasons.append("not compared: this scan's decode budget was used up (rerun with --max-decodes)")
            else:
                self.decodes += 1
                self.progress("decode", self.decodes, total=self.max_decodes)
                before = audio_identity.stat_source(entry.path)
                identity, problem = audio_identity.compute_or_none(entry.path)
                after = audio_identity.stat_source(entry.path)
                if before is None or not audio_identity.same_witness(before, after):
                    reasons.append("the file changed while it was being compared")
                elif identity is None:
                    reasons.append(f"its audio could not be identified ({problem})")
                else:
                    described["identity"] = audio_identity.revision(identity)
                    described["identity_match"] = described["identity"] == evidence["identity"]
                    described["witness"] = after
                    if not described["identity_match"]:
                        reasons.append("its decoded audio differs from the Track's recorded audio")
        elif not decode and not reasons:
            reasons.append("not compared")
        described["reasons"] = reasons
        described["eligible"] = not reasons and described["identity_match"] is True
        return described

    # -- 6. duplicates
    def duplicates(self):
        from library.models import DuplicateCandidate, Track

        groups = []
        # Exact bytes: only files whose size collides, hardlinks counted once.
        by_size = defaultdict(dict)
        excluded_inodes = {(entry.dev, entry.ino) for entry in self.files.values()
                           if not entry.duplicate_eligible}
        for entry in self.files.values():
            if not entry.duplicate_eligible or (entry.dev, entry.ino) in excluded_inodes:
                continue
            if entry.size > 0:
                by_size[entry.size].setdefault((entry.dev, entry.ino), entry)
        path_track = {}
        for values in Track.objects.values_list("id", "filepath").iterator(chunk_size=TRACK_CHUNK):
            if values[1] in self.files:
                path_track[values[1]] = values[0]
        unhashed = seen = 0
        colliding = [entry for inodes in by_size.values() if len(inodes) > 1 for entry in inodes.values()]
        self.hashing = {"total": len(colliding), "total_bytes": sum(entry.size for entry in colliding),
                        "allowance_bytes": self.max_hash_bytes}
        self.hash_progress(0)
        failed_paths = set()
        for size, inodes in sorted(by_size.items()):
            if len(inodes) < 2:
                continue
            digests = defaultdict(list)
            for entry in inodes.values():
                self.hash_progress(seen)
                seen += 1
                if self.hashed_bytes + entry.size > self.max_hash_bytes:
                    unhashed += 1
                    self.hashing["left"] = unhashed
                    continue
                try:
                    digest = self._hash(entry)
                    digests[digest].append(entry)
                    self.byte_digests[entry.path] = digest
                except HashUncertain as exc:
                    failed_paths.add(entry.path)
                    self.hash_became_uncertain(entry, f"not exact-hashed: {exc}")
                except OSError as exc:
                    failed_paths.add(entry.path)
                    self.hash_became_uncertain(
                        entry, f"cannot be read for duplicate comparison ({_errno_name(exc)})")
            for digest, entries in digests.items():
                if len(entries) > 1:
                    groups.append({"confidence": "exact", "reason": "identical file bytes (hashed in this scan)",
                                   "file_count": len(entries),
                                   # The witness lets a later deletion confirm these are still the bytes
                                   # that were hashed (library_duplicate_resolution).
                                   "files": [dict(e.describe(), track_id=path_track.get(e.path), sha256=digest,
                                                  witness=e.witness())
                                             for e in sorted(entries, key=lambda e: e.rel)]})
        self.unhashed_files = unhashed
        if unhashed:
            self.errors.append(f"{unhashed} equal-size file(s) were not hashed: byte budget reached "
                               "(rerun with a larger hash budget: the page's choice, or --max-hash-gb)")
        if failed_paths:
            failed_track_ids = {path_track[path] for path in failed_paths if path in path_track}
            self.metadata = [row for row in self.metadata if row[0] not in failed_track_ids]
        # Metadata: same artist and normalized title, durations within the tolerance; and shared ISRCs.
        by_key, by_isrc = defaultdict(list), defaultdict(list)
        for track_id, artist_id, title, duration, isrc in self.metadata:
            if artist_id and title:
                by_key[(artist_id, title)].append((track_id, duration))
            if isrc:
                by_isrc[isrc].append((track_id, duration))
        for key, members in by_key.items():
            if len(members) < 2:
                continue
            if len(members) > DUPLICATE_GROUP_LIMIT:
                groups.append({"confidence": "uncertain", "reason": f"{len(members)} Tracks share this artist and "
                               "title: too many to pair; review manually", "track_ids": sorted(m[0] for m in members)})
                continue
            for cluster in _duration_clusters(members):
                groups.append({"confidence": "likely", "reason": "same artist and title, durations within 2 s",
                               "track_ids": cluster})
        seen_clusters = {tuple(g["track_ids"]) for g in groups if "track_ids" in g}
        for isrc, members in by_isrc.items():
            if len(members) < 2 or len(members) > DUPLICATE_GROUP_LIMIT:
                continue
            clusters = _duration_clusters(members)
            for cluster in clusters:
                if tuple(cluster) not in seen_clusters:
                    groups.append({"confidence": "likely", "reason": f"same ISRC {isrc}, durations within 2 s",
                                   "track_ids": cluster})
            clustered = {t for c in clusters for t in c}
            if len(clustered) < len(members):
                groups.append({"confidence": "uncertain", "reason": f"ISRC {isrc} is shared by Tracks of different "
                               "durations (an ISRC collision or a different edit)",
                               "track_ids": sorted(m[0] for m in members)})
        # Decisions first: a pair already reviewed as not duplicates is not decoded.  attach_decisions reads only
        # the members, never the confidence.
        self.attach_decisions(groups, DuplicateCandidate)
        self.upgrade_with_decoded_identity(groups)
        track_entry = {track_id: self.files[path] for path, track_id in path_track.items()}
        for group in groups:
            self.record_member_files(group, track_entry)
        for group in groups:
            self.add("duplicate", group["reason"], **{k: v for k, v in group.items() if k != "reason"})

    @staticmethod
    def record_member_files(group, track_entry) -> None:
        """The walk's record of each member Track's file (path and six-field witness), for the operator's manual
        editorial resolution (``library_duplicate_resolution.MANUAL_EDITORIAL``): only members whose file is still
        part of the duplicate comparison (registered, canonical, not shared, not in delivery, hashed without
        trouble), and only for groups of at most ``DUPLICATE_GROUP_LIMIT`` Tracks.  Metadata already collected by
        the walk: nothing is read, hashed or decoded for it."""
        members = group.get("members") or []
        files = []
        if len(members) <= DUPLICATE_GROUP_LIMIT:
            for track_id in members:
                entry = track_entry.get(track_id)
                if entry is not None and entry.registered and entry.duplicate_eligible:
                    files.append(dict(entry.describe(), track_id=track_id, witness=entry.witness()))
        group["member_files"] = files

    @staticmethod
    def _stat_matches(entry: FileEntry, info) -> bool:
        return stat.S_ISREG(info.st_mode) and stat_witness(info) == entry.witness()

    def hash_progress(self, done):
        self.hashing["done"] = done
        self.progress("duplicates", done, bytes=self.hashed_bytes, **{k: v for k, v in self.hashing.items() if k != "done"})

    def _hash(self, entry: FileEntry) -> str:
        """Hash exactly the walked file, reading no more than its witnessed size and the global budget."""
        digest = hashlib.sha256()
        flags = os.O_RDONLY | os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(entry.path, flags)
        try:
            before = os.fstat(fd)
            if not self._stat_matches(entry, before):
                raise HashUncertain("the file changed after the filesystem walk")
            remaining = entry.size
            while remaining:
                allowed = self.max_hash_bytes - self.hashed_bytes
                if allowed <= 0:
                    raise HashUncertain("the scan byte budget was reached while reading")
                chunk = os.read(fd, min(HASH_CHUNK, remaining, allowed))
                if not chunk:
                    raise HashUncertain("the file became shorter while it was being hashed")
                digest.update(chunk)
                self.hashed_bytes += len(chunk)
                remaining -= len(chunk)
                if self.hashing:                         # one large file on a slow disk is minutes of reading
                    self.hash_progress(self.hashing["done"])
            after = os.fstat(fd)
            try:
                path_after = os.stat(entry.path, follow_symlinks=False)
            except OSError:
                raise HashUncertain("the file path changed while it was being hashed") from None
            if not self._stat_matches(entry, after) or not self._stat_matches(entry, path_after):
                raise HashUncertain("the file changed while it was being hashed")
            return digest.hexdigest()
        finally:
            os.close(fd)

    def upgrade_with_decoded_identity(self, groups):
        """Decoded audio decides likely groups (see the module docstring): pairs of two Tracks with recorded,
        file-bound evidence; larger groups by trusted caches, label only (as before)."""
        from library.models import Track

        likely = [g for g in groups if g["confidence"] == "likely"]
        ids = {t for g in likely for t in g["track_ids"]}
        tracks, trusted = {}, {}
        for number, track in enumerate(Track.objects.filter(pk__in=ids).iterator(chunk_size=500)):
            self.progress("compare", number, total=len(ids))
            tracks[track.pk] = track
            verdict = waveform_cache.validate(track)
            trusted[track.pk] = verdict
        for group in likely:
            if len(group["track_ids"]) == 2:
                continue
            known = {audio_identity.revision(trusted[t].payload.get("audio_identity"))
                     if t in trusted and trusted[t].trusted else None for t in group["track_ids"]}
            if None not in known and len(known) == 1:
                group.update(confidence="audio_equivalent",
                             reason=group["reason"] + "; decoded audio identical (trusted waveform caches)")
            elif None not in known and len(known) > 1:
                group.update(confidence="uncertain",
                             reason=group["reason"] + "; but the decoded audio differs (trusted waveform caches)")
        pairs = [g for g in likely if len(g["track_ids"]) == 2]
        self.verify_counts["candidates"] = len(pairs)
        if self.verify_audio_pairs:
            # The running ffmpeg's version (one cached ``ffmpeg -version``), before the verification time starts:
            # a cached identity from another version is decoded again rather than taken as disproof.
            self.current_decoder = audio_identity.decoder_version()
            self.verify_deadline = self.clock() + VERIFY_AUDIO_MAX_SECONDS
        # Open pairs first (deterministic order); a pair already reviewed as not duplicates is never decoded.
        for group in sorted(pairs, key=lambda g: (not g.get("track_pair_review_open", True), g["track_ids"])):
            self.verify_pair(group, tracks, trusted, decode=bool(group.get("track_pair_review_open", True)))
        if self.verify_counts["budget_exhausted"]:
            limits = ", ".join(f"{self.verify_counts[k]} by the {what}" for k, what in (
                ("skipped_pair_limit", f"limit of {self.verify_audio_pairs} pair(s)"),
                ("skipped_decode_limit", "decode limit"), ("skipped_time_limit", "time limit"))
                if self.verify_counts[k])
            self.errors.append(f"{self.verify_counts['budget_exhausted']} likely duplicate pair(s) were not verified: "
                               f"this scan's audio verification budget was used up ({limits}; run again -- verified "
                               "pairs that are resolved no longer need it)")

    # -- decoded-audio verification of one likely pair
    def verify_pair(self, group, tracks, trusted, *, decode):
        a, b = group["track_ids"]
        evidence = {"status": "unverified", "reason": "", "files": [], "bytes": "not_compared"}
        group["audio_verification"] = evidence

        def unverified(reason, counter="unverified"):
            evidence["reason"] = reason
            self.verify_counts["unverified"] += 1
            if counter != "unverified":                 # a limit: skipped_pair_limit / _decode_limit / _time_limit
                self.verify_counts[counter] += 1
                self.verify_counts["budget_exhausted"] += 1

        entries = []
        for track_id in (a, b):
            track = tracks.get(track_id)
            entry = self.files.get(track.filepath) if track is not None and track.filepath else None
            if entry is None or not entry.registered or not entry.duplicate_eligible:
                return unverified(f"Track #{track_id}'s file was not part of this scan's duplicate comparison")
            entries.append((track, entry))
        if (entries[0][1].dev, entries[0][1].ino) == (entries[1][1].dev, entries[1][1].ino):
            return unverified("both Tracks name the same file")
        evidence["bytes"] = self._byte_relation(entries[0][1], entries[1][1])
        found = [self._known_identity(track, entry, trusted.get(track.pk)) for track, entry in entries]
        failed = [f for f in found if f[0] is None and f[2]]
        if failed:
            return unverified(failed[0][2])
        if self._conclusive(found):
            return self._record_pair(group, evidence, entries, found)
        # Fresh work: a file has no identity yet, or the two identities disagree but were made by different
        # ffmpeg versions (which may decode the same audio differently: no disproof).  ``redo`` is every
        # cache-derived identity not made by the running ffmpeg -- what a disagreement would have decoded again.
        missing = [i for i, f in enumerate(found) if f[0] is None]
        redo = [i for i, f in enumerate(found) if f[0] is not None and f[1] == "waveform_cache"
                and f[0].get("decoder") != self.current_decoder]
        if not (decode and self.verify_audio_pairs):
            why = ("this pair was already reviewed as not duplicates" if not decode
                   else "no trusted waveform cache records it" if missing
                   else "the identities on record were made by different decoder versions and disagree")
            return unverified(f"decoded audio not verified: {why}"
                              + ("" if not decode else " (Run reconciliation with \"Verify audio for likely "
                                                       "duplicates\" to compare it)"))
        # One fresh-verification slot per pair (``verify_audio_pairs``), taken before its first decode, and room
        # in the decode limit for everything the pair may need: never a budget that ends halfway through a pair.
        if self.verify_pairs_attempted >= self.verify_audio_pairs:
            return unverified("decoded audio not verified: this scan's audio verification budget was used up "
                              f"(it verifies at most {self.verify_audio_pairs} pair(s) needing a decode)",
                              "skipped_pair_limit")
        if self.verify_decodes + len(missing) + len(redo) > self.verify_max_decodes:
            return unverified("decoded audio not verified: this scan's audio verification budget was used up "
                              "(decode limit)", "skipped_decode_limit")
        self.verify_pairs_attempted += 1
        for i in (missing if missing else redo):
            found[i] = self._decode(entries[i][1])
            if found[i][0] is None:
                return unverified(found[i][2], "skipped_time_limit" if found[i][1] == "budget" else "unverified")
        if not self._conclusive(found):
            # Still disagreeing across decoder versions: decode the cached side(s) with the running ffmpeg.
            for i in [i for i, f in enumerate(found) if f[1] == "waveform_cache"
                      and f[0].get("decoder") != self.current_decoder]:
                found[i] = self._decode(entries[i][1])
                if found[i][0] is None:
                    return unverified(found[i][2], "skipped_time_limit" if found[i][1] == "budget" else "unverified")
        if not self._conclusive(found):
            return unverified("decoded audio not verified: the identities were made by different decoder versions "
                              "and disagree")
        return self._record_pair(group, evidence, entries, found)

    @staticmethod
    def _conclusive(found) -> bool:
        """Both identities known, and either the same audio or made by the same (named) decoder: a real
        mismatch.  A disagreement between different or unrecorded decoder versions proves nothing."""
        (first, _s1, _r1), (second, _s2, _r2) = found
        if first is None or second is None:
            return False
        decoder = first.get("decoder")
        return audio_identity.same_audio(first, second) or (
            isinstance(decoder, str) and bool(decoder) and decoder == second.get("decoder"))

    def _record_pair(self, group, evidence, entries, found):
        (first, first_source, _), (second, second_source, _) = found
        evidence["files"] = [
            dict(entry.describe(), track_id=track.pk, witness=entry.witness(), identity=identity,
                 identity_source=source)
            for (track, entry), (identity, source, _) in zip(entries, found)]
        how = ("trusted waveform caches" if first_source == second_source == "waveform_cache"
               else "decoded in this scan" if first_source == second_source == "decoded"
               else "a trusted waveform cache and a decode in this scan")
        if audio_identity.same_audio(first, second):
            evidence.update(status="verified", reason=f"decoded audio identical ({how})")
            self.verify_counts["verified"] += 1
            group.update(confidence="audio_equivalent",
                         reason=group["reason"] + f"; decoded audio identical ({how})")
        else:
            evidence.update(status="different", reason=f"the decoded audio differs ({how})")
            self.verify_counts["different"] += 1
            group.update(confidence="uncertain", reason=group["reason"] + f"; but the decoded audio differs ({how})")

    def _byte_relation(self, first: FileEntry, second: FileEntry) -> str:
        if first.size != second.size:
            return "different_size"
        digests = (self.byte_digests.get(first.path), self.byte_digests.get(second.path))
        if None in digests:
            return "not_compared"
        return "identical_bytes" if digests[0] == digests[1] else "different_bytes"

    def _known_identity(self, track, entry: FileEntry, verdict):
        """(identity, source, "") without decoding: this scan's earlier decode of the same file, or the Track's
        trusted cache made from exactly the walked file; (None, "", "") when neither; (None, "", reason) when
        this file's audio cannot be identified (a failed decode earlier in this scan)."""
        memo = self.audio_memo.get((entry.dev, entry.ino))
        if memo is not None:
            return memo
        if verdict is not None and verdict.trusted:
            identity, source = verdict.payload.get("audio_identity"), verdict.payload.get("source") or {}
            if (audio_identity.well_formed(identity) and identity.get("algorithm") == audio_identity.ALGORITHM
                    and source.get("path") == entry.path
                    and [source.get(k) for k in ("dev", "ino", "size", "mtime_ns", "ctime_ns")]
                    == [entry.dev, entry.ino, entry.size, entry.mtime_ns, entry.ctime_ns]):
                return dict(identity), "waveform_cache", ""
        return None, "", ""

    def _decode(self, entry: FileEntry):
        """Decode exactly the walked file (``_decode_open_file``), within the budgets; memoized per file."""
        remaining = self.verify_deadline - self.clock()
        if remaining < 1:
            return None, "budget", "decoded audio not verified: this scan's audio verification time was used up"
        self.verify_decodes += 1
        self.progress("verify", self.verify_decodes, total=self.verify_max_decodes)
        started = self.clock()
        try:
            result = self._decode_open_file(entry, min(VERIFY_DECODE_TIMEOUT_SECONDS, remaining))
        finally:
            self.verify_seconds += self.clock() - started
        self.audio_memo[(entry.dev, entry.ino)] = result
        return result

    @staticmethod
    def _decode_open_file(entry: FileEntry, timeout):
        """(identity, "decoded", "") of exactly the walked file, else (None, "decoded", reason).

        The file is opened once (read only, ``O_NOFOLLOW``, non-blocking) and the open file's ``fstat`` must be the
        walk's six-field witness; ffprobe and ffmpeg then read that open file (``audio_identity.compute_fd``),
        never the pathname, so a path swapped meanwhile -- a parent directory exchanged and restored -- cannot lend
        another recording's audio.  Afterwards the open file and the pathname must both still be that witness."""
        def path_witness():
            try:
                info = os.lstat(entry.path)
            except OSError:
                return None
            return stat_witness(info) if stat.S_ISREG(info.st_mode) else None

        def fd_witness(fd):
            try:
                info = os.fstat(fd)
            except OSError:
                return None
            return stat_witness(info) if stat.S_ISREG(info.st_mode) else None

        expected = entry.witness()
        if path_witness() != expected:
            return None, "decoded", "the file changed after the filesystem walk; its audio was not compared"
        try:
            fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError as exc:
            return None, "decoded", f"the file could not be opened ({_errno_name(exc)}); its audio was not compared"
        try:
            if fd_witness(fd) != expected:
                return None, "decoded", "the file changed after the filesystem walk; its audio was not compared"
            identity, problem = audio_identity.compute_fd_or_none(fd, timeout=timeout)
            if fd_witness(fd) != expected or path_witness() != expected:
                return None, "decoded", "the file changed while its audio was being decoded"
        finally:
            os.close(fd)
        if identity is None:
            return None, "decoded", f"its audio could not be identified ({problem})"
        return identity, "decoded", ""

    def attach_decisions(self, groups, DuplicateCandidate):
        memberships = defaultdict(set)
        ids = set()
        for index, group in enumerate(groups):
            members = group.get("track_ids") or [f["track_id"] for f in group.get("files", []) if f.get("track_id")]
            group["members"] = sorted(members)
            group["member_count"] = len(group["members"])
            group["pair_count"] = len(group["members"]) * (len(group["members"]) - 1) // 2
            group["decisions"] = {}
            group["pending_deletion_decisions"] = []
            for track_id in group["members"]:
                memberships[track_id].add(index)
            ids.update(members)
        if ids:
            rows = DuplicateCandidate.objects.filter(track_a_id__in=ids, track_b_id__in=ids).values_list(
                "track_a_id", "track_b_id", "resolution", "applied")
            iterator = rows.iterator(chunk_size=TRACK_CHUNK) if hasattr(rows, "iterator") else iter(rows)
            for a, b, resolution, applied in iterator:
                self.duplicate_decision_rows += 1
                for index in memberships.get(a, set()) & memberships.get(b, set()):
                    self.duplicate_decision_group_links += 1
                    low, high = sorted((a, b))
                    groups[index]["decisions"][f"{low}-{high}"] = {
                        "resolution": resolution, "applied": applied,
                    }
        for group in groups:
            decisions = group["decisions"]
            group["decision_count"] = len(decisions)
            not_dup = sum(1 for d in decisions.values() if d["resolution"] == "keep_both")
            group["keep_both_decision_count"] = not_dup
            # Two separate review needs.  A Track pair is reviewed through DuplicateCandidate decisions (unchanged);
            # an exact-byte copy that no Track names is a *file* to review -- it has no Track id and no pair, and
            # a resolved Track pair never closes it.
            group["track_pair_review_open"] = group["pair_count"] > 0 and not_dup < group["pair_count"]
            group["unregistered_file_count"] = sum(1 for f in group.get("files", []) if not f.get("track_id"))
            group["file_review_open"] = group["unregistered_file_count"] > 0
            group["open"] = group["track_pair_review_open"] or group["file_review_open"]
            group["pending_deletion_decisions"] = sorted(
                k for k, d in decisions.items() if d["resolution"] in ("keep_a", "keep_b") and not d["applied"])
            group["pending_deletion_decision_count"] = len(group["pending_deletion_decisions"])

    # -- 6. what is known about the audio
    def integrity(self, scan_id, suspect) -> dict | None:
        """The waveform files' evidence (integrity_evidence): reads those that changed, and no audio. A fault in it costs
        this part and not the scan; an unavailable Library must not replace what is known."""
        from library.services import integrity_evidence
        if suspect:
            return None
        self.progress("waveforms", 0)
        limit = {} if self.max_evidence_seconds is None else {"max_seconds": self.max_evidence_seconds}
        try:
            return integrity_evidence.collect(report_dir(), scan_id, self.evidence, progress=self.progress,
                                              everything=self.all_evidence, **limit)
        except Exception as exc:
            self.errors.append(f"the integrity evidence was not brought up to date ({type(exc).__name__}: {exc})")
            return None

    # -- run
    def run(self) -> dict:
        started = timezone.now()
        scan_id = _new_scan_id(started)
        timings, mark = {}, time.perf_counter()

        def lap(name):
            nonlocal mark
            now = time.perf_counter()
            timings[name] = round(now - mark, 3)
            mark = now

        self.check_root()
        self.progress("walk", 0)
        self.walk()
        lap("walk")
        self.progress("tracks", 0)
        self.tracks()
        self.unregistered()
        lap("tracks")
        suspect = self.storage_suspect()
        self.missing_tracks(suspect)
        lap("missing_and_relink_evidence")
        self.duplicates()
        lap("duplicates")
        integrity = self.integrity(scan_id, suspect)
        lap("integrity_evidence")
        self.progress("report", 0)
        self.counts["unsupported_files"] = sum(self.unsupported.values())
        open_duplicates = sum(1 for f in self.findings if f["type"] == "duplicate" and f.get("open"))
        return {
            "schema": SCHEMA, "schema_version": SCHEMA_VERSION, "scan_id": scan_id,
            "status": "suspect" if suspect else "complete",
            "status_reason": ("most Tracks' files are absent: the Library storage may be unmounted or unavailable; "
                              "missing Tracks are reported as uncertain") if suspect else "",
            "started_at": started.isoformat(), "finished_at": timezone.now().isoformat(),
            "library_root": self.root,
            "counts": {**{t: self.counts.get(t, 0) for t in TYPES},
                       **{k: self.counts.get(k, 0) for k in ("healthy", "tracks_total", "tracks_local",
                                                             "files_total", "hidden_entries", "unsupported_files")},
                       "duplicate_groups_open": open_duplicates,
                       "duplicate_groups_track_pair_review_open": sum(
                           1 for f in self.findings if f["type"] == "duplicate" and f.get("track_pair_review_open")),
                       "duplicate_groups_file_review_open": sum(
                           1 for f in self.findings if f["type"] == "duplicate" and f.get("file_review_open")),
                       "relink_reviewable": sum(1 for f in self.findings if f["type"] == "moved"
                                                and f.get("relink") is not None)},
            "timings_seconds": timings,
            "integrity": integrity,
            "budgets": {"decodes": self.decodes, "max_decodes": self.max_decodes,
                        "hashed_bytes": self.hashed_bytes, "max_hash_bytes": self.max_hash_bytes,
                        "unhashed_files": self.unhashed_files,
                        "duplicate_decision_rows": self.duplicate_decision_rows,
                        "duplicate_decision_group_links": self.duplicate_decision_group_links,
                        "audio_verification": {
                            "requested_pairs": self.verify_audio_pairs,
                            "pairs_attempted": self.verify_pairs_attempted, "max_decodes": self.verify_max_decodes,
                            "decodes": self.verify_decodes, "seconds": round(self.verify_seconds, 3),
                            "max_seconds": VERIFY_AUDIO_MAX_SECONDS if self.verify_audio_pairs else 0,
                            **{k: self.verify_counts.get(k, 0) for k in (
                                "candidates", "verified", "different", "unverified", "budget_exhausted",
                                "skipped_pair_limit", "skipped_decode_limit", "skipped_time_limit")}}},
            "unsupported_extensions": dict(sorted(self.unsupported.items())),
            "hidden_samples": self.samples["hidden"],
            "errors": self.errors,
            "findings": self.findings,
        }


def _new_scan_id(when) -> str:
    """Unique even for two scans in one second: a later scan must never reuse an earlier report's id."""
    return when.strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(4)


def _duration_clusters(members):
    """Track-id groups of two or more whose known durations lie within the tolerance of their neighbour."""
    known = sorted((d, t) for t, d in members if d is not None)
    clusters, current = [], []
    for duration, track_id in known:
        if current and duration - current[-1][0] > DURATION_TOLERANCE_SECONDS:
            if len(current) > 1:
                clusters.append(sorted(t for _d, t in current))
            current = []
        current.append((duration, track_id))
    if len(current) > 1:
        clusters.append(sorted(t for _d, t in current))
    return clusters


def run_scan(**kwargs) -> dict:
    """Run one scan under the scan lock and store its report (a failure stores a failed attempt)."""
    directory = report_dir()
    with scan_lock():
        started = time.time()
        running_path = directory / "running.json"

        shown = {"phase": None, "at": 0.0}

        def progress(phase, done, **details):
            """Called as often as there is news; written at the start of a phase and then every two seconds at most.
            ``details``: ``total``, ``left`` (for a later scan), and for hashing ``bytes``, ``total_bytes``, ``allowance_bytes``."""
            now = time.monotonic()
            if phase == shown["phase"] and now - shown["at"] < PROGRESS_SECONDS:
                return
            shown.update(phase=phase, at=now)
            _write_json_atomic(running_path, {"pid": os.getpid(), "started": started, "phase": phase, "done": done,
                                              "heartbeat": time.time(), **details})
            if kwargs.get("echo"):
                kwargs["echo"](phase, done)

        def failed(reason):
            return {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "status": "failed",
                    "scan_id": _new_scan_id(timezone.now()),
                    "status_reason": reason, "started_at": None, "finished_at": timezone.now().isoformat(),
                    "counts": {}, "findings": [], "errors": [reason]}

        scanner = Scanner(progress=progress, **{k: v for k, v in kwargs.items() if k != "echo"})
        try:
            try:
                report = scanner.run()
            except ScanError as exc:
                report = failed(str(exc))
            write_report(report)
        except Exception as exc:
            # Recorded as a failed attempt (the last complete report stays "latest"), then re-raised.
            write_report(failed(f"the scan stopped with an unexpected error ({type(exc).__name__}: {exc})"))
            raise
        finally:
            with contextlib.suppress(FileNotFoundError):
                running_path.unlink()
        return report
