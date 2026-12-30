"""Audio-gap captures: what an operator or a confirmed interruption saves from the rolling history.

A capture is one folder below CAPTURES_DIR; its `capture.json` is the only index, so there is no table. The web request
copies the RAM history and answers; a process of its own (`collect_audio_gap`) adds everything slower and the time after
the press. Nothing here runs in the engine. docs/audio-gap-diagnostics.md describes contents, limits and retention.

Two locks, both flock, so the end of a process always frees them:
  .admission      one capture starts, or old ones are pruned, at a time
  <id>/.busy      exclusive while the collector works, shared while a package is downloaded; pruning skips a busy capture
"""
import contextlib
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
RESERVE_BYTES = 40 * 1024 * 1024            # room one capture may need; checked before it starts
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
    """Whether the encoder side reports too: it needs its own restart after diagnostics are switched on."""
    try:
        age = (time.time() if now is None else now) - POST_AUDIO_PATH.stat().st_mtime
    except OSError:
        return "not reporting (encoders restarted since diagnostics were switched on?)"
    return "reporting" if age < 10 else "stopped reporting"


def _folder(capture_id):
    if not isinstance(capture_id, str) or not _ID.fullmatch(capture_id):
        raise FileNotFoundError(capture_id)
    folder = CAPTURES_DIR / capture_id
    if folder.is_symlink() or not folder.is_dir():
        raise FileNotFoundError(capture_id)
    return folder


def _size(folder):
    total = 0
    for path in folder.rglob("*"):
        try:
            total += path.lstat().st_size
        except OSError:
            pass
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
        value = update(folder, interrupted)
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
    """False when a collector or a download uses it. Renamed first: a half-deleted capture never shows in the list."""
    try:
        with _flock(folder / ".busy", fcntl.LOCK_EX | fcntl.LOCK_NB):
            doomed = folder.with_name(f".deleting-{folder.name}")
            os.rename(folder, doomed)
            shutil.rmtree(doomed, ignore_errors=True)
        return True
    except OSError:
        return False


def _prune_locked(reserve=0):
    """Oldest first, automatic captures nobody pressed the button for before the operator's own."""
    for left in CAPTURES_DIR.glob(".deleting-*"):
        shutil.rmtree(left, ignore_errors=True)
    for left in CAPTURES_DIR.glob(".new-*"):
        shutil.rmtree(left, ignore_errors=True)
    captures = listing()
    total, count, limit = sum(c["bytes"] for c in captures), len(captures), _storage_limit()
    operators = lambda c: c["kind"] == "manual" or bool(c["presses"][1:])  # noqa: E731
    for capture in sorted(captures, key=lambda c: (operators(c), c["requested_at"])):
        if total + reserve <= limit and count <= MAX_CAPTURES:
            return True
        if capture["state"] != ACTIVE and _remove(CAPTURES_DIR / capture["id"]):
            total, count = total - capture["bytes"], count - 1
    return total + reserve <= limit and count <= MAX_CAPTURES


def prune():
    if CAPTURES_DIR.is_dir():
        with _flock(CAPTURES_DIR / ".admission", fcntl.LOCK_EX):
            _prune_locked()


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


def copy_history(target, since=None):
    """The RAM history as it is now, gzip as it lies there. Segments that expire meanwhile are simply missing."""
    target.mkdir(parents=True, exist_ok=True)
    copied = []
    for path in audio_gap_history.segments():
        with contextlib.suppress(FileNotFoundError):
            if since is None or path.stat().st_mtime >= since:
                shutil.copyfile(path, target / path.name)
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
            if shutil.disk_usage(CAPTURES_DIR).free < MIN_FREE_BYTES + RESERVE_BYTES:
                raise CaptureRefused("Not saved: the disk is almost full.")
            incident = pressed if at is None else float(at)
            local = datetime.fromtimestamp(incident).astimezone(timezone.get_default_timezone())
            capture_id = f"{local:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
            value = {"schema": 1, "id": capture_id, "kind": kind, "reason": reason[:300], "requested_at": incident,
                     "requested_local": local.isoformat(timespec="milliseconds"), "timezone": str(timezone.get_default_timezone()),
                     "presses": [{"at": pressed, "kind": kind}], "source": "", "notes": "", "state": ACTIVE,
                     "collect_until": pressed + AFTER_S, "finished_at": None, "unavailable": [],
                     "history": {"from": status["oldest"], "to": status["updated"], "session": status["session"]}}
            # The evidence first: it is what expires. It appears under its name only when it is complete.
            folder = CAPTURES_DIR / f".new-{capture_id}"
            folder.mkdir()
            try:
                if not copy_history(folder / "history"):
                    raise CaptureRefused("Not saved: there is no diagnostic history yet.")
                value["history"]["saved_ms"] = round((time.time() - pressed) * 1000)
                _write_json(folder / "capture.json", value)
                os.rename(folder, CAPTURES_DIR / capture_id)
            except BaseException:
                shutil.rmtree(folder, ignore_errors=True)
                raise
            _prune_locked(RESERVE_BYTES)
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
            value = update(CAPTURES_DIR / capture_id, failed)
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


def collector_lock(capture_id):
    return _flock(_folder(capture_id) / ".busy", fcntl.LOCK_EX | fcntl.LOCK_NB)


def package(capture_id):
    """An open temporary zip of one capture, with its notes as they are now. Built while a shared lock keeps it."""
    folder = _folder(capture_id)
    output = tempfile.TemporaryFile()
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
