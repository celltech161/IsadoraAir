"""Audio-gap captures: what an operator or a confirmed interruption saves from the rolling history.

A capture is one folder below CAPTURES_DIR; its `capture.json` is the only index, so there is no table. The web request
copies the RAM history and answers; a process of its own (`collect_audio_gap`) adds everything slower and the time after
the press. Nothing here runs in the engine. docs/audio-gap-diagnostics.md describes contents, limits and retention.

Two locks, both flock, so the end of a process always frees them:
  .admission      one capture starts, or old ones are pruned, at a time
  <id>/.busy      exclusive while the collector works, shared while a package is built; pruning skips a busy capture

A capture is admitted only when its whole allotment (the history as it is, plus COLLECT_BYTES) fits below the storage limit
and leaves the disk its minimum. While its state is "collecting" it is neither deleted nor packaged, whether its collector
has taken the lock yet or not; one that never reports back becomes "partial" (load).
"""
import contextlib
import errno
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from hardware.models import AudioPipeline
from library.services import audio_gap_history
from library.services.audio_gap_events import STATE_DIR

CAPTURES_DIR = STATE_DIR / "captures"
POST_AUDIO_PATH = Path("/run/isadoraair/post_stereotool_audio.json")
AFTER_S = 45                    # history collected after the press
AFTER_MAX_S = 150               # and at most this long when the button is pressed again meanwhile
OVERDUE_S = 90                  # a collector that is gone this long after its end did not finish
MAX_CAPTURES = 100
COLLECT_BYTES = 24 * 1024 * 1024            # what the collector may add to the copied history
LOCK_WAIT_S = 10
MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024     # and the disk keeps at least this much
NOTES_MAX = 2000
SOURCES = {"fm": "FM", "hd": "HD stream", "sd": "SD stream", "studio": "Studio monitor", "other": "Other or unspecified"}
ACTIVE, COMPLETE, PARTIAL, FAILED = "collecting", "complete", "partial", "failed"
_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{8}")


class CaptureRefused(Exception):
    """A capture cannot start; the text is for the operator."""


def _write_json(path, value):
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=1, default=str)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o640)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def _flock(path, mode):
    """The lock, or BlockingIOError at once with LOCK_NB."""
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o640)
    try:
        fcntl.flock(descriptor, mode)
        yield
    finally:
        os.close(descriptor)


def availability(now=None):
    """What the Monitoring page may offer: (state, sentence, status). State "hidden" means diagnostics are off."""
    pipeline = AudioPipeline.objects.filter(pk=1).only("audio_gap_diagnostics_enabled").first()
    if pipeline is None or not pipeline.audio_gap_diagnostics_enabled:
        return "hidden", "", None
    status = audio_gap_history.read_status(now=now)
    if status is None or status["state"] == "stopped":
        return "waiting", "Audio-gap diagnostics are switched on and start with the next engine restart.", status
    if status["state"] != "active":
        return "unavailable", f"Diagnostic history is not being recorded: {status.get('error') or status['state']}.", status
    if not status["fresh"]:
        return "stale", "Diagnostic history has stopped updating. Is the engine running?", status
    return "ready", "", status


def encoder_state(now=None):
    """Whether the encoder side reports too: "reporting", or a sentence. Neither says how the streams sound."""
    try:
        age = (time.time() if now is None else now) - POST_AUDIO_PATH.stat().st_mtime
        outdated = not json.loads(POST_AUDIO_PATH.read_text(encoding="utf-8")).get("probe")
    except (OSError, ValueError, AttributeError):
        age, outdated = None, False
    if age is None or age >= 10:
        return "no telemetry (it starts with an encoder restart); this says nothing about the streams"
    if outdated:
        return "old instrumentation that can make the streams skip: restart the encoders"
    return "reporting"


def _folder(capture_id):
    if not isinstance(capture_id, str) or not _ID.fullmatch(capture_id):
        raise FileNotFoundError(capture_id)
    folder = CAPTURES_DIR / capture_id
    if folder.is_symlink() or not folder.is_dir():
        raise FileNotFoundError(capture_id)
    return folder


def _size(folder, strict=False):
    """Bytes on disk. strict: OSError when a part cannot be read, instead of a sum that is too small."""
    def unreadable(exc):
        if strict and not isinstance(exc, FileNotFoundError):
            raise exc
    total = 0
    for parent, _folders, names in os.walk(folder, onerror=unreadable):
        for name in names:
            try:
                status = os.lstat(os.path.join(parent, name))
                total += max(status.st_size, status.st_blocks * 512)
            except OSError as exc:
                unreadable(exc)
    return total


def _busy(folder):
    try:
        with _flock(folder / ".busy", fcntl.LOCK_EX | fcntl.LOCK_NB):
            return False
    except OSError:
        return True


def update(folder, change):
    """Read, change and write capture.json under its own lock: notes and the collector never undo each other."""
    with _flock(folder / ".meta", fcntl.LOCK_EX):
        value = json.loads((folder / "capture.json").read_text(encoding="utf-8"))
        change(value)
        _write_json(folder / "capture.json", value)
        return value


def load(capture_id, now=None):
    folder = _folder(capture_id)
    try:
        value = json.loads((folder / "capture.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise FileNotFoundError(capture_id) from None
    now = time.time() if now is None else now
    if value["state"] == ACTIVE and now > value["collect_until"] + OVERDUE_S and not _busy(folder):
        def interrupted(current):
            if current["state"] == ACTIVE:
                current.update(state=PARTIAL, finished_at=now)
                current["unavailable"].append({"item": "later evidence", "reason": "collection was interrupted (web or engine restart?)"})
        try:
            value = update(folder, interrupted)
        except OSError:                 # a full disk: say it all the same, and write it another time
            interrupted(value)
    return {**value, "bytes": _size(folder)}


def listing(now=None):
    captures = []
    for folder in sorted(CAPTURES_DIR.glob("*-*-*"), reverse=True) if CAPTURES_DIR.is_dir() else ():
        with contextlib.suppress(FileNotFoundError, KeyError):
            captures.append(load(folder.name, now))
    return captures


def _storage_limit():
    value = AudioPipeline.objects.filter(pk=1).values_list("audio_gap_capture_storage_mb", flat=True).first()
    return (value or 500) * 1024 * 1024


def _remove(folder):
    """False when it is still collecting or a download uses it. Renamed first: a half-deleted capture never shows in the
    list; what could not be deleted stays as .deleting-*, counts as occupied and is tried again."""
    with contextlib.suppress(FileNotFoundError, KeyError):
        if load(folder.name)["state"] == ACTIVE:        # it never becomes active again, so asking before the lock is enough
            return False
    try:
        with _flock(folder / ".busy", fcntl.LOCK_EX | fcntl.LOCK_NB):
            doomed = folder.with_name(f".deleting-{folder.name}")
            os.rename(folder, doomed)
            shutil.rmtree(doomed, ignore_errors=True)
        return True
    except OSError:
        return False


def _operators(capture):
    return capture["kind"] == "manual" or bool(capture["presses"][1:])


def _measure():
    """Every folder in the store, also leftovers and unreadable ones: (path, capture or None, bytes on disk, bytes that count).

    A capture that is still collecting counts with everything it was allotted. Raises OSError when that cannot be told."""
    entries = []
    for path in sorted(CAPTURES_DIR.iterdir()):
        if path.is_symlink() or not path.is_dir():
            continue
        try:
            capture = load(path.name)
        except (FileNotFoundError, KeyError):
            capture = None
        size = _size(path, strict=True)
        active = capture is not None and capture["state"] == ACTIVE
        entries.append((path, capture, size, max(size, capture.get("allotted_bytes") or COLLECT_BYTES) if active else size))
    return entries


def _make_room(need=0, slots=0):
    """Whether `need` bytes and `slots` captures fit below the limits, after deleting old captures if necessary.

    What cannot be read goes first, then automatic captures nobody pressed the button for, then the operator's own, oldest
    first. A new capture that would not fit even so costs no old one. Only what is really gone counts as freed."""
    for pattern in (".deleting-*", ".new-*"):       # the admission lock is held: nobody is working on these
        for left in CAPTURES_DIR.glob(pattern):
            shutil.rmtree(left, ignore_errors=True)
    entries, limit = _measure(), _storage_limit()
    total, count = sum(entry[3] for entry in entries), len(entries)
    fits = lambda: total + need <= limit and count + slots <= MAX_CAPTURES  # noqa: E731
    if fits():
        return True
    old = [entry for entry in entries if not entry[0].name.startswith(".") and (entry[1] is None or entry[1]["state"] != ACTIVE)
           and not _busy(entry[0])]
    old.sort(key=lambda entry: (0, 0) if entry[1] is None else (1 + _operators(entry[1]), entry[1]["requested_at"]))
    if slots and (total + need - sum(entry[2] for entry in old) > limit or count + slots - len(old) > MAX_CAPTURES):
        return False
    for path, _capture, size, _counted in old:
        if fits():
            break
        if _remove(path):
            left = path.with_name(f".deleting-{path.name}")
            remains = left.exists()
            total, count = total - size + (_size(left, strict=True) if remains else 0), count - (not remains)
    return fits()


def _disk_room(need):
    """Whether the disk keeps its minimum after `need` more bytes and all that running captures may still write."""
    pending = sum(counted - size for _path, _capture, size, counted in _measure())
    return shutil.disk_usage(CAPTURES_DIR).free - pending - need >= MIN_FREE_BYTES


def stored_bytes():
    """All the store occupies, with what a failed deletion left behind; None when it cannot be told."""
    try:
        return sum(entry[2] for entry in _measure()) if CAPTURES_DIR.is_dir() else 0
    except OSError:
        return None


def prune():
    if CAPTURES_DIR.is_dir():
        with _flock(CAPTURES_DIR / ".admission", fcntl.LOCK_EX):
            _make_room()


def delete(ids):
    """(deleted, busy) ids. Only folders below CAPTURES_DIR whose name is a capture id are ever touched."""
    deleted, busy = [], []
    for capture_id in ids:
        try:
            folder = _folder(capture_id)
        except FileNotFoundError:
            continue
        (deleted if _remove(folder) else busy).append(capture_id)
    return deleted, busy


def copy_history(target, since=None, room=None):
    """The RAM history as it is now, gzip as it lies there. Segments that expire meanwhile are simply missing.

    `room(bytes)` is asked before each segment; without room it stops with OSError and keeps what it has."""
    target.mkdir(parents=True, exist_ok=True)
    copied = []
    for path in audio_gap_history.segments():
        with contextlib.suppress(FileNotFoundError):
            status = path.stat()
            if since is None or status.st_mtime >= since:
                if room is not None and not room(status.st_size):
                    raise OSError(errno.ENOSPC, "No room left for this capture")
                try:
                    shutil.copyfile(path, target / path.name)
                except BaseException:
                    (target / path.name).unlink(missing_ok=True)
                    raise
                copied.append(path)
    return copied


def start(*, kind="manual", reason="", at=None, launch=True):
    """Save the history now. Returns (capture, created).

    While a capture is still collecting, another request does not make a second one: its time is added to the first,
    whose history covers it. That is what bounds repeated clicks and several operators."""
    pressed = time.time()
    state, message, status = availability(pressed)
    if state != "ready":
        raise CaptureRefused(message or "Audio-gap diagnostics are switched off.")
    try:
        CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
        with _flock(CAPTURES_DIR / ".admission", fcntl.LOCK_EX):
            for current in listing(pressed)[:3]:
                if current["state"] == ACTIVE and pressed <= current["collect_until"]:
                    def join(value):
                        if len(value["presses"]) < 50:
                            value["presses"].append({"at": pressed, "kind": kind})
                        value["collect_until"] = max(value["collect_until"], min(pressed + AFTER_S, value["presses"][0]["at"] + AFTER_MAX_S))
                    return update(CAPTURES_DIR / current["id"], join), False
            # Room first, for all this capture may ever take; only then does it exist.
            allotted = COLLECT_BYTES
            for segment in audio_gap_history.segments():
                with contextlib.suppress(FileNotFoundError):
                    allotted += segment.stat().st_size
            if not _disk_room(allotted):
                raise CaptureRefused("Not saved: the disk is almost full.")
            if not _make_room(allotted, slots=1):
                raise CaptureRefused("Not saved: the storage for captures is full and nothing in it can be deleted now. Delete captures, "
                                     "or raise their limit under Audio Pipeline.")
            incident = pressed if at is None else float(at)
            local = datetime.fromtimestamp(incident).astimezone(timezone.get_default_timezone())
            capture_id = f"{local:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
            value = {"schema": 1, "id": capture_id, "kind": kind, "reason": reason[:300], "requested_at": incident,
                     "requested_local": local.isoformat(timespec="milliseconds"), "timezone": str(timezone.get_default_timezone()),
                     "presses": [{"at": pressed, "kind": kind}], "source": "", "notes": "", "state": ACTIVE,
                     "collect_until": pressed + AFTER_S, "finished_at": None, "unavailable": [], "allotted_bytes": allotted,
                     "history": {"from": status["oldest"], "to": status["updated"], "session": status["session"]}}
            # The evidence first: it is what expires. It appears under its name only when it is complete.
            folder = CAPTURES_DIR / f".new-{capture_id}"
            folder.mkdir()
            try:
                if not copy_history(folder / "history", room=lambda size: _size(folder) + size <= allotted):
                    raise CaptureRefused("Not saved: there is no diagnostic history yet.")
                value["history"]["saved_ms"] = round((time.time() - pressed) * 1000)
                _write_json(folder / "capture.json", value)
                os.rename(folder, CAPTURES_DIR / capture_id)
            except BaseException:
                shutil.rmtree(folder, ignore_errors=True)
                raise
    except OSError as exc:
        raise CaptureRefused(f"Not saved: {exc.strerror or 'storage error'}.") from exc
    if launch:
        try:
            subprocess.Popen([sys.executable, str(Path(settings.BASE_DIR) / "manage.py"), "collect_audio_gap", capture_id],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, cwd=str(settings.BASE_DIR))
        except OSError as exc:
            def failed(current):
                current.update(state=PARTIAL, finished_at=time.time())
                current["unavailable"].append({"item": "later evidence", "reason": f"collection did not start: {exc.strerror}"})
            try:
                value = update(CAPTURES_DIR / capture_id, failed)
            except OSError:
                failed(value)
    return value, True


def annotate(capture_id, *, source=None, notes=None):
    folder = _folder(capture_id)
    if source is not None and source != "" and source not in SOURCES:
        raise ValueError("Unknown listening source.")
    if notes is not None and len(notes) > NOTES_MAX:
        raise ValueError(f"Notes may have at most {NOTES_MAX} characters.")

    def change(value):
        if source is not None:
            value["source"] = source
        if notes is not None:
            value["notes"] = "".join(c for c in notes if c == "\n" or c.isprintable())
        value["edited_at"] = time.time()
    return update(folder, change)


@contextlib.contextmanager
def collector_lock(capture_id):
    """Waits a little: a check of the same lock by the page or by pruning must not cost a capture its collector."""
    deadline = time.monotonic() + LOCK_WAIT_S
    while True:
        lock = _flock(_folder(capture_id) / ".busy", fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            lock.__enter__()
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def collector_room(folder, allotted, size):
    """Whether a running capture may write `size` more bytes: within its allotment, and with the disk's minimum kept."""
    return _size(folder, strict=True) + size <= allotted and shutil.disk_usage(folder).free - size >= MIN_FREE_BYTES


def package(capture_id):
    """An open temporary zip of one capture, with its notes as they are now. Built while a shared lock keeps it."""
    folder = _folder(capture_id)
    value = load(capture_id)
    if value["state"] == ACTIVE:
        raise BlockingIOError(errno.EAGAIN, "still collecting")
    if shutil.disk_usage(CAPTURES_DIR).free - value["bytes"] < MIN_FREE_BYTES:
        raise CaptureRefused("The disk is too full to build the download.")
    output = tempfile.TemporaryFile(dir=CAPTURES_DIR)
    try:
        with _flock(folder / ".busy", fcntl.LOCK_SH | fcntl.LOCK_NB), zipfile.ZipFile(output, "w") as archive:
            for path in sorted(folder.rglob("*")):
                if path.is_file() and not path.is_symlink() and not path.name.startswith("."):
                    # The history is compressed already.
                    method = zipfile.ZIP_STORED if path.suffix == ".gz" else zipfile.ZIP_DEFLATED
                    archive.write(path, f"audio-gap-{capture_id}/{path.relative_to(folder)}", method)
        output.seek(0)
        return output
    except BaseException:
        output.close()
        raise
