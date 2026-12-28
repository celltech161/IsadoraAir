"""Holding background work quiet while a release is applied.

Order is the whole design: (1) what was running is recorded, (2) the hold exists, (3) the units that start the work are
stopped, (4) the work is seen to have ended. From (2) on systemd starts none of the held units, also after a reboot.
Running work is never stopped; the wait for it has a limit.

The record belongs to the station, not to one job. While a hold is unresolved a later job inherits it, so what comes back
in the end is what ran before the FIRST hold. The hold goes only when the installed code and the database are known to
belong together. From then on that update is over ("resumed"), even if a unit did not start again or backups still wait for
the recovery payload ("attention": a debt about those units only). The next update looks at the station afresh.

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
#: The PostgreSQL session advisory lock that analyzers up to r0190 take. Seen during the update that replaces them.
WORKER_LOCK = (0x414E4C5A, 1)
RECORD_NAME = "held-work.json"
LOCKS_NAME = "work-locks.json"
BOOT_ID, PROC_LOCKS = Path("/proc/sys/kernel/random/boot_id"), Path("/proc/locks")
#: Written by the operator's payload procedure. Only whose it is is read here; the backup itself validates it.
RECOVERY_MANIFEST = Path("/var/lib/isadoraair/runtime-recovery/current/protected-updater/restore-manifest.json")
#: What the payload in force says about itself. UNKNOWN is everything that is neither: missing, damaged, unreadable.
CURRENT, STALE, UNKNOWN = "current", "stale", "unknown"
PAYLOAD_TEXT = ("Backups wait until the recovery payload is refreshed for the new protected updater generation "
                "(docs/RUNTIME_BACKUP_PAYLOAD.md). A scheduled backup that became due then follows by itself.")
PAYLOAD_LOOK_TEXT = {STALE: "At the last check it was of another generation.",
                     UNKNOWN: "At the last check it was missing or could not be read."}
DROP_IN = "05-update-hold.conf"
IDLE = frozenset({"inactive", "failed"})
PHASES = frozenset({"holding", "quiet", "held", "resuming", "attention", "resumed"})
WAIT_LIMIT_SECONDS = 75 * 60
_PLAIN_PATH = re.compile(r"/[A-Za-z0-9/_.-]+")
_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclasses.dataclass(frozen=True)
class Work:
    """One kind of background work: the service that does it, and the units that start the service."""
    name: str
    hold_name: str
    service: str
    starters: tuple[str, ...]
    waiting_text: str
    busy: str
    #: The work takes this file's lock for as long as it lasts, however it was started (made here, readable for the
    #: application).
    lock_name: str
    #: A timer that fires while its service is held would count its turn as done. Stopped before the hold exists, it
    #: catches up once instead (Persistent=true). Work that has begun by then is waited for like any other.
    stop_first: bool = False
    #: It would fail as long as the recovery payload is of another updater generation, and its turn would be used up.
    needs_payload: bool = False

    @property
    def units(self) -> tuple[str, ...]:
        return (self.service, *self.starters)


ANALYZER = Work("analyzer", HOLD.name, "isadoraair-analyze.service",
                ("isadoraair-analyze.path", "isadoraair-analyze.timer"),
                "the background analyzer is finishing its current operation", "ANALYZER_BUSY", lock_name="analyzer.lock")
BACKUP = Work("backup", "backup.hold", "isadoraair-backup.service", ("isadoraair-backup.timer",),
              "a backup is running", "BACKUP_BUSY", lock_name="backup.lock", stop_first=True, needs_payload=True)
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
    def __init__(self, state_root: Path, unit_root: Path, systemd, *, work: tuple[Work, ...] = HELD_WORK,
                 identity: tuple[int, str] | None = None, payload: Path = RECOVERY_MANIFEST):
        self.state_root, self.unit_root = Path(state_root), Path(unit_root)
        self.systemd, self.work = systemd, work
        self.record_path = self.state_root / RECORD_NAME
        self.lock = threading.RLock()                    # a job, the check at start and an operator's check
        self._files_lock = threading.Lock()              # apart from it: the page asks while a job decides
        self.identity, self.payload = identity, payload  # (generation, descriptor) of this runtime, if it is known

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
        """The condition that makes the hold work, on every held unit that exists. Nothing else of a unit is touched.
        On return it is on the disk with everything that leads to it, and systemd itself says that it applies: a hold
        that survives a power cut must not find a unit without its condition."""
        changed, installed = False, []
        for work in self.work:
            hold = str(self.hold_path(work))
            if not _PLAIN_PATH.fullmatch(hold):
                raise LifecycleError("the hold path cannot be written in a unit file")
            content = ("# Written by the protected updater: nothing starts this unit while an update holds it.\n"
                       f"[Unit]\nConditionPathExists=!{hold}\n")
            for unit in work.units:
                state = self.systemd.unit_state(unit)["LoadState"]
                if state in {"not-found", "masked"}:
                    continue
                if state == "loaded":                    # one that systemd cannot read does not start; prepared for its repair
                    installed.append((unit, hold))
                folder = self.unit_root / f"{unit}.d"
                assert_root_protected_parents(folder)
                if not folder.is_dir():
                    folder.mkdir(mode=0o755, exist_ok=True)
                    folder.chmod(0o755)                  # whatever the umask
                assert_root_protected(folder)
                path = folder / DROP_IN
                if path.is_symlink() or not path.is_file() or path.read_text(encoding="utf-8", errors="replace") != content:
                    write_durably(path, content, 0o644)
                    changed = True
                sync_folder(folder)                      # also what an interrupted run had only just put there
        sync_folder(self.unit_root)                      # the entries of the folders themselves
        # Also when a run was cut short after writing: systemd says itself whether it knows the files.
        if changed or any(self.systemd.unit_state(unit)["NeedDaemonReload"] == "yes" for unit, _hold in installed):
            self.systemd.daemon_reload()
        for unit, hold in installed:
            if not self.systemd.starts_only_without(unit, hold):
                raise LifecycleError(f"{unit} would start in spite of a hold; look at its drop-ins")

    # ---- before the update

    def hold(self, *, job_id: str, installed: str, target: str) -> None:
        """Steps 1 to 3. Repeatable; while a hold is unresolved, what was found before the first one stays recorded."""
        with self.lock:
            self._install_drop_ins()
            self.make_locks()
            record = self.record()
            if record is None or record["phase"] in {"resumed", "attention"}:
                # The last update is over, so the station counts as it is now, with what the operator changed since.
                # Only a unit that the updater itself still owes counts as it was.
                # That backups wait for the payload goes over to this update: only the payload itself ends it.
                record = {"schema_version": 1, "installed": installed, "migrating": None, "found": self._debts(record),
                          "waits_for_payload": self._waits(record)}
            elif record["phase"] == "resuming":          # decided, and cut short while the units came back
                record.update(installed=installed, migrating=None)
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

    # ---- the files that work locks. Read permission is enough to lock, so the application owns nothing.

    def make_locks(self) -> None:
        """Each lock file exists, is ours and is still the same file. Raises LifecycleError if work cannot be seen by it.

        A file is never replaced. One that is missing is made, unless the file before it is still locked by somebody:
        that work would be invisible. Which file it was is known for as long as the machine runs; no lock lasts longer."""
        with self._files_lock:
            boot = BOOT_ID.read_text().strip()
            known = self._known_locks(boot)
            found = {}
            for name in (work.lock_name for work in self.work):
                path, before = self.state_root / name, known.get(name)
                inode = self._lock_inode(path)
                if before is not None and inode != before and before in self._locked_inodes():
                    raise LifecycleError(f"{name} was removed or replaced while its lock is held; "
                                         "wait for that work to end")
                if inode is None:
                    # Made in place: a rename could put a second file over one that is locked already.
                    fd = os.open(path, os.O_RDONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
                    try:
                        os.fchmod(fd, 0o644)
                        os.fsync(fd)
                        inode = os.fstat(fd).st_ino
                    finally:
                        os.close(fd)
                    sync_folder(self.state_root)
                found[name] = inode
            if found != known:
                write_durably(self.state_root / LOCKS_NAME, json.dumps({"boot": boot, "inodes": found}) + "\n", 0o600)

    def _known_locks(self, boot: str) -> dict:
        try:
            value = json.loads((self.state_root / LOCKS_NAME).read_text(encoding="utf-8"))
            return dict(value["inodes"]) if value["boot"] == boot else {}
        except FileNotFoundError:
            return {}
        except (ValueError, KeyError, TypeError) as exc:
            raise LifecycleError(f"{LOCKS_NAME} is unreadable") from exc

    @staticmethod
    def _locked_inodes() -> set[int]:
        """Of every flock on this machine. Without the device: at worst a lock on another disk makes us wait."""
        return {int(match[1]) for line in PROC_LOCKS.read_text().splitlines()
                if " FLOCK " in line and (match := re.search(r":(\d+) \d+ (?:\d+|EOF)$", line))}

    @staticmethod
    def _open_lock(path: Path) -> int | None:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise LifecycleError(f"{path.name} cannot be opened") from exc
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_nlink != 1
                or (os.geteuid() == 0 and info.st_uid != 0)):
            os.close(fd)
            raise LifecycleError(f"{path.name} is not the protected file it should be")
        if stat.S_IMODE(info.st_mode) == 0o600:          # cut short between making it and opening it to readers
            os.fchmod(fd, 0o644)
        return fd

    def _lock_inode(self, path: Path) -> int | None:
        fd = self._open_lock(path)
        if fd is None:
            return None
        try:
            return os.fstat(fd).st_ino
        finally:
            os.close(fd)

    def lock_trouble(self) -> str:
        """Why work could go unseen, or nothing. Asked for every page, so that it also mends what it can."""
        try:
            self.make_locks()
        except (LifecycleError, OSError) as exc:
            return f"The locks of background work are not usable: {exc}."
        return ""

    def file_lock_held(self, work: Work) -> bool:
        self.make_locks()
        fd = self._open_lock(self.state_root / work.lock_name)
        if fd is None:
            raise LifecycleError(f"{work.lock_name} is missing")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)            # closing releases it
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False

    def busy(self, lock_held) -> Work | None:
        """Step 4, one look: the work that has not ended yet. ``lock_held(work)`` answers for work however begun."""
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
            if record["phase"] == "attention":           # that update is over: only what is still owed
                back = self._debts(record)
            else:
                head, clean = facts()
                if not belongs_together(record, head=head, clean=clean, verified=verified):
                    why = ("The installed release or the database state could not be read."
                           if head is None or clean is None else
                           "The installed release and the database may not belong together.")
                    for work in self.work:               # also when only the record had survived
                        if not self.hold_path(work).is_file():
                            write_durably(self.hold_path(work), str(record.get("job_id", "")) + "\n", 0o644)
                    self._save(record, "held", detail=why)
                    return {"phase": "held", "detail": why}
                back = record["found"]
            # A wait begins only with a payload that is seen to be of another generation, and ends only with one that is
            # seen to be of this one. In between, nothing that cannot be read changes anything.
            payload, waited = self.payload_state(), self._waits(record)
            waiting = [work for work in self.work if work.needs_payload and payload != CURRENT and (waited or (
                payload == STALE and any(self._to_start(unit, back.get(unit)) for unit in work.starters)))]
            if record["phase"] != "attention":           # noted first, so that a run cut short here does not forget it
                record = self._save(record, "resuming", detail="", waits_for_payload=bool(waiting))
            for work in self.work:
                if work not in waiting:
                    self.hold_path(work).unlink(missing_ok=True)
                elif not self.hold_path(work).is_file():
                    write_durably(self.hold_path(work), str(record.get("job_id", "")) + "\n", 0o644)
            sync_folder(self.state_root)
            trouble, notes, owed = [], [], {}
            for work in self.work:
                for unit in work.starters:
                    if unit in back and (work in waiting or not self._bring_back(unit, back[unit], trouble, notes)):
                        owed[unit] = {"found": back[unit], "since": self.systemd.unit_state(unit).get("ActiveEnterTimestampMonotonic", "")}
            if waiting:
                trouble += [PAYLOAD_TEXT, PAYLOAD_LOOK_TEXT[payload]]
            phase, detail = ("attention", " ".join(trouble)) if owed or waiting else ("resumed", " ".join(notes))
            self._save(record, phase, detail=detail, owed=owed, waits_for_payload=bool(waiting))
            return {"phase": phase, "detail": detail}

    def _to_start(self, unit: str, found: dict | None) -> bool:
        """It ran when the update began, and nobody has switched it off since."""
        if not found or found["ActiveState"] != "active":
            return False
        now = self.systemd.unit_state(unit)
        return now["UnitFileState"] not in {"disabled", "masked"} or now["UnitFileState"] == found["UnitFileState"]

    @staticmethod
    def _waits(record: dict | None) -> bool:
        return bool(record) and record.get("waits_for_payload") is True

    def _debts(self, record: dict | None) -> dict:
        """What the last update still owes. Units that wait for the payload stay in it whatever is switched on or off
        meanwhile, since nobody can start them now; whether they come back is decided when the wait ends."""
        waiting = {unit for work in self.work if work.needs_payload and self._waits(record) for unit in work.starters}
        return {unit: debt["found"] for unit, debt in (record or {}).get("owed", {}).items()
                if unit in waiting or self._still_owed(unit, debt)}

    def _still_owed(self, unit: str, debt: dict) -> bool:
        """Not once it runs, is switched off, or has run since: then it was the operator who stopped it."""
        now = self.systemd.unit_state(unit)
        return (now["ActiveState"] != "active" and self._to_start(unit, debt["found"])
                and now.get("ActiveEnterTimestampMonotonic", "") in {"", "0", debt["since"]})

    def _bring_back(self, unit: str, found: dict, trouble: list, notes: list) -> bool:
        """False: it should run and does not."""
        if found["ActiveState"] != "active":             # and nothing to say about one that is not installed
            if found["LoadState"] == "loaded":
                notes.append(f"{unit} was already stopped before this update and stays so.")
            return True
        if not self._to_start(unit, found):
            notes.append(f"{unit} was switched off during the update and stays so.")
            return True
        try:
            if self.systemd.unit_state(unit)["ActiveState"] != "active":
                self.systemd.start_held_unit(unit)
            now = self.systemd.unit_state(unit)
        except Exception:                                # noqa: BLE001 -- the other units still come back
            now = {"ActiveState": "unknown"}
        if now["ActiveState"] != "active":
            trouble.append(f"{unit} did not start again.")
            return False
        return True

    # ---- backups and the recovery payload

    def payload_state(self) -> str:
        """CURRENT only if the payload in force names the generation and the descriptor of the updater that runs, STALE
        only if it names others. This never replaces the backup's own validation, which decides about every archive."""
        if self.identity is None:
            return UNKNOWN
        try:
            fd = os.open(self.payload, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return UNKNOWN
                active = json.loads(stream.read(1024 * 1024))["active"]
            generation, descriptor = active["generation"], active["descriptor_sha256"]
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return UNKNOWN
        if type(generation) is not int or not isinstance(descriptor, str) or not _DIGEST.fullmatch(descriptor):
            return UNKNOWN
        return CURRENT if (generation, descriptor) == tuple(self.identity) else STALE

    def payload_has_come(self) -> bool:
        """Backups wait for the payload, and it is there now."""
        return self.status().get("waits_for_payload") is True and self.payload_state() == CURRENT

    def status(self) -> dict:
        """For the page: nothing secret, nothing that fails."""
        try:
            record = self.record()
        except (LifecycleError, OSError):
            return {"phase": "unknown", "detail": "The record of held work cannot be read."}
        if record is None:
            return {"phase": "none", "detail": ""}
        return {"phase": record["phase"], "detail": str(record.get("detail", ""))[:500], "job_id": record.get("job_id"),
                "waits_for_payload": record["phase"] == "attention" and self._waits(record)}
