"""Holding background work quiet while a release is applied.

Order is the whole design: (1) what was running is recorded, (2) the hold exists, (3) the units that start the work are
stopped, (4) the work is seen to have ended. From (2) on systemd starts none of the held units, also after a reboot.
Running work is never stopped; the wait for it has a limit.

The record belongs to the station, not to one job. A later job inherits it, so what comes back in the end is what ran
before the FIRST hold. The hold goes only when the installed code and the database are known to belong together.

Unit names, drop-in and hold are compiled in. Nothing here comes from a request, a manifest or the application."""
from __future__ import annotations

import dataclasses
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import threading

from .security import assert_root_protected, assert_root_protected_parents


#: Where the application looks (library/services/analyzer_admission.py); config.jobs_root's parent on every station.
HOLD = Path("/var/lib/isadoraair-updater/analyzer.hold")
WORKER_LOCK = (0x414E4C5A, 1)                            # the analyzer's PostgreSQL session advisory lock
RECORD_NAME = "held-work.json"
DROP_IN = "05-update-hold.conf"
IDLE = frozenset({"inactive", "failed"})
PHASES = frozenset({"holding", "quiet", "held", "resuming", "attention", "resumed"})
WAIT_LIMIT_SECONDS = 75 * 60
_PLAIN_PATH = re.compile(r"/[A-Za-z0-9/_.-]+")
_SHA = re.compile(r"[0-9a-f]{40}")


@dataclasses.dataclass(frozen=True)
class Work:
    """One kind of background work: the service that does it, and the units that start the service."""
    name: str
    hold_name: str
    service: str
    starters: tuple[str, ...]
    waiting_text: str
    busy: str
    #: Work begun by hand takes this file's lock (made here, readable for the application). Empty: PostgreSQL's lock.
    lock_name: str = ""
    #: A timer that fires while its service is held would count its turn as done. Stopped before the hold exists, it
    #: catches up once instead (Persistent=true). Work that has begun by then is waited for like any other.
    stop_first: bool = False

    @property
    def units(self) -> tuple[str, ...]:
        return (self.service, *self.starters)


ANALYZER = Work("analyzer", HOLD.name, "isadoraair-analyze.service",
                ("isadoraair-analyze.path", "isadoraair-analyze.timer"),
                "the background analyzer is finishing its current operation", "ANALYZER_BUSY")
BACKUP = Work("backup", "backup.hold", "isadoraair-backup.service", ("isadoraair-backup.timer",),
              "a backup is running", "BACKUP_BUSY", lock_name="backup.lock", stop_first=True)
HELD_WORK = (ANALYZER, BACKUP)


class LifecycleError(RuntimeError):
    pass


def write_durably(path: Path, text: str, mode: int) -> None:
    """The whole new content or the whole old one, also after a power cut."""
    temporary = path.with_name(f".{path.name}.new")
    temporary.unlink(missing_ok=True)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    sync_folder(path.parent)


def sync_folder(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def belongs_together(record: dict, *, head: str | None, clean: bool | None, verified: str | None) -> bool:
    """Whether the installed code and the database are known to agree. Unknown counts as no.

    ``clean``: no pending or conflicting migration for the installed code, and no local changes. That alone is not
    enough: code older than the database looks clean too. So once migrations towards a commit have begun, only that
    commit will do, whichever job left it so."""
    if clean is not True or not head:
        return False
    if verified is not None and head == verified:
        return True                                      # this job's own postflight has just proved it
    if record.get("migrating"):
        return head == record["migrating"]
    return head in {record.get("installed"), record.get("target")}


class Lifecycle:
    def __init__(self, state_root: Path, unit_root: Path, systemd, *, work: tuple[Work, ...] = HELD_WORK):
        self.state_root, self.unit_root = Path(state_root), Path(unit_root)
        self.systemd, self.work = systemd, work
        self.record_path = self.state_root / RECORD_NAME
        self.lock = threading.RLock()                    # a job, the check at start and an operator's check

    # ---- record and hold

    def hold_path(self, work: Work) -> Path:
        return self.state_root / work.hold_name

    def record(self) -> dict | None:
        try:
            fd = os.open(self.record_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or (os.geteuid() == 0 and info.st_uid != 0):
                raise LifecycleError("the record of held work is not protected")
            raw = stream.read(65537)
        try:
            record = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise LifecycleError("the record of held work is unreadable") from exc
        if (not isinstance(record, dict) or record.get("schema_version") != 1 or record.get("phase") not in PHASES
                or not isinstance(record.get("found"), dict)):
            raise LifecycleError("the record of held work has an unknown form")
        return record

    def _save(self, record: dict, phase: str, **more) -> dict:
        record = {**record, **more, "phase": phase}
        write_durably(self.record_path, json.dumps(record, sort_keys=True) + "\n", 0o600)
        return record

    def _install_drop_ins(self) -> None:
        """The condition that makes the hold work, on every held unit that exists. Nothing else of a unit is touched."""
        changed = False
        for work in self.work:
            hold = str(self.hold_path(work))
            if not _PLAIN_PATH.fullmatch(hold):
                raise LifecycleError("the hold path cannot be written in a unit file")
            content = ("# Written by the protected updater: nothing starts this unit while an update holds it.\n"
                       f"[Unit]\nConditionPathExists=!{hold}\n")
            for unit in work.units:
                if self.systemd.unit_state(unit)["LoadState"] != "loaded":
                    continue
                folder = self.unit_root / f"{unit}.d"
                assert_root_protected_parents(folder)
                folder.mkdir(mode=0o755, exist_ok=True)
                assert_root_protected(folder)
                path = folder / DROP_IN
                if path.is_symlink() or not path.is_file() or path.read_text(encoding="utf-8", errors="replace") != content:
                    write_durably(path, content, 0o644)
                    changed = True
        # Also when a run was cut short after writing: systemd says itself whether it knows the files.
        if changed or any(self.systemd.unit_state(unit)["NeedDaemonReload"] == "yes"
                          for work in self.work for unit in work.units):
            self.systemd.daemon_reload()

    # ---- before the update

    def hold(self, *, job_id: str, installed: str, target: str) -> None:
        """Steps 1 to 3. Repeatable; what was found before the first hold stays recorded."""
        with self.lock:
            self._install_drop_ins()
            self.make_locks()
            record = self.record()
            if record is None or record["phase"] == "resumed":
                record = {"schema_version": 1, "found": {}, "installed": installed, "migrating": None}
            for work in self.work:
                for unit in work.starters:
                    if unit not in record["found"]:
                        record["found"][unit] = self.systemd.unit_state(unit)
            self._save(record, "holding", job_id=job_id, target=target, detail="")
            for work in self.work:
                if work.stop_first:
                    self._stop_starters(work)
            for work in self.work:
                write_durably(self.hold_path(work), job_id + "\n", 0o644)
            for work in self.work:
                self._stop_starters(work)

    def _stop_starters(self, work: Work) -> None:
        for unit in work.starters:
            if self.systemd.unit_state(unit)["ActiveState"] not in IDLE:
                self.systemd.stop_held_unit(unit)

    def make_locks(self) -> None:
        """The files that work begun by hand locks. Read permission is enough to lock, so the application owns nothing."""
        for work in self.work:
            path = self.state_root / work.lock_name
            if work.lock_name and not path.exists():
                write_durably(path, "", 0o644)

    def file_lock_held(self, work: Work) -> bool:
        try:
            fd = os.open(self.state_root / work.lock_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)            # closing releases it
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False

    def busy(self, lock_held) -> Work | None:
        """Step 4, one look: the work that has not ended yet. ``lock_held(work)`` answers for work begun by hand."""
        for work in self.work:
            if self.systemd.unit_state(work.service)["ActiveState"] not in IDLE or lock_held(work):
                return work
        return None

    def quiet(self) -> None:
        with self.lock:
            record = self.record()
            if record is None or any(not self.hold_path(work).is_file() for work in self.work):
                raise LifecycleError("the hold disappeared while waiting")
            self._save(record, "quiet")

    def migrating(self, target: str) -> None:
        """Before the first migration: from here on the database may be ahead of the installed code."""
        with self.lock:
            record = self.record()
            if record is None or not _SHA.fullmatch(target):
                raise LifecycleError("no record to note the migration in")
            self._save(record, record["phase"], migrating=target)

    # ---- after it: success, failure, cancellation, or an updater that starts and finds a record

    def settle(self, facts, *, verified: str | None = None) -> dict:
        """Release the hold and bring back what ran, or keep it. ``facts()`` returns (head, clean). Repeatable."""
        with self.lock:
            record = self.record()
            if record is None or record["phase"] == "resumed":
                return {"phase": "none", "detail": ""}
            head, clean = facts()
            if not belongs_together(record, head=head, clean=clean, verified=verified):
                why = ("The installed release or the database state could not be read."
                       if head is None or clean is None else
                       "The installed release and the database may not belong together.")
                for work in self.work:                   # also when only the record had survived
                    if not self.hold_path(work).is_file():
                        write_durably(self.hold_path(work), str(record.get("job_id", "")) + "\n", 0o644)
                self._save(record, "held", detail=why)
                return {"phase": "held", "detail": why}
            record = self._save(record, "resuming", detail="")
            for work in self.work:
                self.hold_path(work).unlink(missing_ok=True)
            sync_folder(self.state_root)
            trouble, notes = [], []
            for work in self.work:
                for unit in work.starters:
                    self._bring_back(unit, record["found"].get(unit), trouble, notes)
            phase, detail = ("attention", " ".join(trouble)) if trouble else ("resumed", " ".join(notes))
            self._save(record, phase, detail=detail)
            return {"phase": phase, "detail": detail}

    def _bring_back(self, unit: str, found: dict | None, trouble: list, notes: list) -> None:
        if not found or found["LoadState"] != "loaded":
            return                                       # not installed when the update began
        if found["ActiveState"] != "active":
            notes.append(f"{unit} was already stopped before this update and stays so.")
            return
        now = self.systemd.unit_state(unit)
        if now["UnitFileState"] in {"disabled", "masked"} and now["UnitFileState"] != found["UnitFileState"]:
            notes.append(f"{unit} was switched off during the update and stays so.")
            return
        try:
            if now["ActiveState"] != "active":
                self.systemd.start_held_unit(unit)
            now = self.systemd.unit_state(unit)
        except Exception:                                # noqa: BLE001 -- the other units still come back
            now = {"ActiveState": "unknown"}
        if now["ActiveState"] != "active":
            trouble.append(f"{unit} did not start again.")

    def status(self) -> dict:
        """For the page: nothing secret, nothing that fails."""
        try:
            record = self.record()
        except (LifecycleError, OSError):
            return {"phase": "unknown", "detail": "The record of held work cannot be read."}
        if record is None:
            return {"phase": "none", "detail": ""}
        return {"phase": record["phase"], "detail": str(record.get("detail", ""))[:500], "job_id": record.get("job_id")}
