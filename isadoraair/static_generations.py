"""Static content generation lifecycle: activation history, worker leases,
conservative pruning (r0157, roadmap 1.29).

``isadoraair.static_storage`` publishes ``STATIC_ROOT/versions/<generation>/``
trees. This module decides how long they stay. The policy is fixed (no
settings, models, services or timers) and errs towards keeping:

* the **current** generation (the one the last successful collectstatic
  activated) is always kept;
* the **ten most recently superseded** generations are always kept;
* any other generation is kept until **180 days after it was superseded**
  (not after it was created). Reactivating a generation -- a collection whose
  sources match an older generation again -- makes it current and clears its
  supersession time; when it is superseded again the 180 days start over;
* a generation a **live process holds a lease on** is kept: each web process
  records the generation it serves (``versions/.isadoraair-leases/``, private
  0700) before it first names it, so old Gunicorn workers of an incomplete
  installation keep theirs;
* whenever safety is uncertain -- an unreadable or malformed history, a lease
  that cannot be judged (another PID namespace, an unreadable /proc entry), a
  generation the history does not know yet -- the generation is kept and the
  reason reported.

A generation becomes prunable only when ALL of these allow it. Supported
recovery (Update Center restore, a backup restoration) runs collectstatic,
which rebuilds a pruned generation from the restored sources.

Housekeeping (activation, stale temporaries, dead leases, pruning) runs under
an exclusive ``flock`` on the ``versions/`` directory descriptor, after each
successful publication. Its failures are logged and never undo the
publication. Removal renames the generation aside first and re-reads the
leases, so a process that leased it in the meantime gets it back; every
operation is descriptor-relative and never follows a symlink (r0108).
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import secrets
import stat
import time
from dataclasses import dataclass, field

from . import static_storage as ss

RETAIN_PREVIOUS = 10
RETAIN_SECONDS = 180 * 24 * 3600
HISTORY_NAME = ".isadoraair-generations.json"
HISTORY_FORMAT = 1
LEASES_DIRECTORY = ".isadoraair-leases"
LEASE_SUFFIX = ".lease"
PRUNE_PREFIX = f"{ss.TEMP_PREFIX}prune-"
LOCK_TIMEOUT_SECONDS = 60.0


class HistoryUnavailable(ss.StaticGenerationError):
    """The activation history cannot be trusted; nothing is pruned."""


# -- process identity (leases) ---------------------------------------------------------------
def _read_text(path):
    with open(path, encoding="ascii") as handle:
        return handle.read().strip()


def _start_time(pid):
    """The process's start time in clock ticks (/proc/<pid>/stat field 22)."""
    raw = _read_text(f"/proc/{pid}/stat")
    return int(raw[raw.rindex(")") + 2:].split()[19])


def process_identity(pid=None):
    pid = os.getpid() if pid is None else pid
    return {
        "pid": pid,
        "start_time": _start_time(pid),
        "boot_id": _read_text("/proc/sys/kernel/random/boot_id"),
        "pid_namespace": os.readlink("/proc/self/ns/pid"),
    }


LIVE, DEAD, UNCERTAIN = "live", "dead", "uncertain"


def lease_state(lease):
    """LIVE / DEAD / UNCERTAIN for a parsed lease, judged from this process."""
    try:
        here = process_identity()
    except (OSError, ValueError):
        return UNCERTAIN
    if lease.get("boot_id") != here["boot_id"]:
        return DEAD                                   # written before the last boot
    if lease.get("pid_namespace") != here["pid_namespace"]:
        return UNCERTAIN                              # its PID means nothing here
    try:
        started = _start_time(int(lease["pid"]))
    except FileNotFoundError:
        return DEAD
    except (OSError, ValueError, KeyError, TypeError):
        return UNCERTAIN
    return LIVE if started == lease.get("start_time") else DEAD


def _private_leases_directory(versions_fd, label, *, create):
    flags = ss._primitives()
    try:
        fd = os.open(LEASES_DIRECTORY, flags.directory, dir_fd=versions_fd)
    except FileNotFoundError:
        if not create:
            return None
        try:
            os.mkdir(LEASES_DIRECTORY, 0o700, dir_fd=versions_fd)
        except FileExistsError:
            pass
        fd = os.open(LEASES_DIRECTORY, flags.directory, dir_fd=versions_fd)
    except OSError as exc:
        raise ss._refusal(f"{label}/{LEASES_DIRECTORY}", exc) from exc
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode):
        os.close(fd)
        raise ss.StaticConfinementError(errno.ENOTDIR, f"{label}/{LEASES_DIRECTORY} is not a directory")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.fchmod(fd, 0o700)
    return fd


def write_lease(root, identity):
    """Record that this process serves ``identity``. Returns the lease name;
    raises OSError on failure (the caller contains it)."""
    payload = dict(process_identity(), generation=identity, written_at=time.time())
    root_fd = ss.open_static_root(root, create=False)
    if root_fd is None:
        raise FileNotFoundError(errno.ENOENT, "STATIC_ROOT does not exist")
    try:
        versions_fd = ss._open_child_directory(root_fd, ss.GENERATIONS_DIRECTORY, f"{root}/{ss.GENERATIONS_DIRECTORY}")
        if versions_fd is None:
            raise FileNotFoundError(errno.ENOENT, "no published generations")
        try:
            leases_fd = _private_leases_directory(versions_fd, f"{root}/{ss.GENERATIONS_DIRECTORY}", create=True)
            try:
                name = f"{identity}-{secrets.token_hex(8)}{LEASE_SUFFIX}"
                fd = os.open(name, ss._primitives().create, 0o600, dir_fd=leases_fd)
                try:
                    os.write(fd, json.dumps(payload).encode("ascii"))
                finally:
                    os.close(fd)
                return name
            finally:
                os.close(leases_fd)
        finally:
            os.close(versions_fd)
    finally:
        os.close(root_fd)


def _read_leases(versions_fd, label):
    """{lease name: parsed lease or None (unreadable)}."""
    leases_fd = _private_leases_directory(versions_fd, label, create=False)
    if leases_fd is None:
        return {}
    flags = ss._primitives()
    result = {}
    try:
        for name in os.listdir(leases_fd):
            if not name.endswith(LEASE_SUFFIX):
                continue
            try:
                fd = os.open(name, flags.entry, dir_fd=leases_fd)
                with os.fdopen(fd, "rb") as handle:
                    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                        raise ValueError("not a regular file")
                    lease = json.loads(handle.read(4096))
                    if not isinstance(lease, dict) or not isinstance(lease.get("generation"), str):
                        raise ValueError("malformed lease")
                result[name] = lease
            except (OSError, ValueError):
                result[name] = None
    finally:
        os.close(leases_fd)
    return result


# -- history ----------------------------------------------------------------------------------
def _read_history(versions_fd, label):
    """(history dict, problem) -- history None with a problem string when it
    exists but cannot be trusted; ({}, None)-shaped empty history when absent."""
    flags = ss._primitives()
    try:
        fd = os.open(HISTORY_NAME, flags.entry, dir_fd=versions_fd)
    except FileNotFoundError:
        return {"format": HISTORY_FORMAT, "current": None, "generations": {}}, None
    except OSError as exc:
        return None, f"{label}/{HISTORY_NAME} could not be opened safely: {exc}"
    try:
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None, f"{label}/{HISTORY_NAME} is not a regular file"
            history = json.loads(handle.read(4 * 1024 * 1024))
        generations = history["generations"]
        if history.get("format") != HISTORY_FORMAT or not isinstance(generations, dict):
            raise ValueError("unexpected format")
        for entry in generations.values():
            for key in ("first_published", "last_activated", "superseded_at"):
                value = entry.get(key)
                if value is not None and not isinstance(value, (int, float)):
                    raise ValueError(f"bad {key}")
        if history.get("current") is not None and history["current"] not in generations:
            raise ValueError("current generation has no entry")
        return history, None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return None, f"{label}/{HISTORY_NAME} is malformed: {exc}"


def _write_history(versions_fd, history):
    flags = ss._primitives()
    temporary = f"{ss.TEMP_PREFIX}history-{secrets.token_hex(8)}"
    fd = os.open(temporary, flags.create, 0o600, dir_fd=versions_fd)
    try:
        try:
            os.write(fd, (json.dumps(history, indent=1, sort_keys=True) + "\n").encode("ascii"))
            os.fsync(fd)
            ss._add_mode(fd, os.fstat(fd), ss.STATIC_FILE_MODE, HISTORY_NAME)
        finally:
            os.close(fd)
        os.rename(temporary, HISTORY_NAME, src_dir_fd=versions_fd, dst_dir_fd=versions_fd)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=versions_fd)
        except OSError:
            pass
        raise


def _generations_on_disk(versions_fd):
    names = []
    for name in os.listdir(versions_fd):
        if name.startswith("."):
            continue
        try:
            if stat.S_ISDIR(os.stat(name, dir_fd=versions_fd, follow_symlinks=False).st_mode):
                names.append(name)
        except FileNotFoundError:
            continue
    return sorted(names)


def _reconcile_history(history, on_disk, now, *, activate=None):
    """Bring ``history`` in line with what is on disk; ``activate`` makes a
    generation current (supersession times move accordingly). Mutates and
    returns the notes it made."""
    notes = []
    generations = history["generations"]
    for name in on_disk:
        if name not in generations:
            # Unknown to the history (lost history, or published without
            # activation): its retention clock starts now -- never earlier.
            generations[name] = {"first_published": now, "last_activated": None, "superseded_at": now}
            notes.append(f"{name}: not in the history; retained as superseded from now")
    for name in list(generations):
        if name not in on_disk and name != activate:
            del generations[name]
    if activate is not None and history.get("current") != activate:
        previous = history.get("current")
        if previous in generations:
            generations[previous]["superseded_at"] = now
        entry = generations.setdefault(activate, {"first_published": now, "last_activated": None,
                                                  "superseded_at": None})
        entry["last_activated"] = now
        entry["superseded_at"] = None
        history["current"] = activate
        notes.append(f"{activate}: activated" + (f" (superseding {previous})" if previous else ""))
    return notes


# -- the decision -----------------------------------------------------------------------------
@dataclass
class GenerationStatus:
    name: str
    current: bool = False
    first_published: float | None = None
    last_activated: float | None = None
    superseded_at: float | None = None
    leases: dict = field(default_factory=dict)          # state -> count
    keep_reasons: list = field(default_factory=list)

    @property
    def prunable(self):
        return not self.keep_reasons


def evaluate(history, on_disk, leases, now, *, history_problem=None):
    """[GenerationStatus] for every generation on disk, newest first, each
    with the reasons it must be kept (an empty list = prunable)."""
    generations = (history or {}).get("generations", {})
    current = (history or {}).get("current")
    lease_states = {}
    for lease in leases.values():
        if lease is None:
            lease_states.setdefault(None, []).append(UNCERTAIN)
        else:
            lease_states.setdefault(lease["generation"], []).append(lease_state(lease))
    superseded = sorted((name for name in on_disk if name != current and name in generations
                         and generations[name].get("superseded_at") is not None),
                        key=lambda name: (generations[name]["superseded_at"],
                                          generations[name].get("last_activated") or 0, name),
                        reverse=True)
    recent = set(superseded[:RETAIN_PREVIOUS])
    statuses = []
    for name in on_disk:
        entry = generations.get(name, {})
        status = GenerationStatus(name=name, current=name == current,
                                  first_published=entry.get("first_published"),
                                  last_activated=entry.get("last_activated"),
                                  superseded_at=entry.get("superseded_at"))
        for state in lease_states.get(name, []):
            status.leases[state] = status.leases.get(state, 0) + 1
        reasons = status.keep_reasons
        if history_problem:
            reasons.append(f"history untrusted: {history_problem}")
        if status.current:
            reasons.append("current generation")
        elif name not in generations or status.superseded_at is None:
            reasons.append("no recorded supersession time")
        else:
            if name in recent:
                reasons.append(f"one of the {RETAIN_PREVIOUS} most recently superseded")
            age = now - status.superseded_at
            if age < RETAIN_SECONDS:
                days = (RETAIN_SECONDS - age) / 86400
                reasons.append(f"superseded {max(age, 0) / 86400:.1f} days ago (kept {days:.1f} more days)")
        if status.leases.get(LIVE):
            reasons.append(f"leased by {status.leases[LIVE]} live process(es)")
        if status.leases.get(UNCERTAIN):
            reasons.append(f"{status.leases[UNCERTAIN]} lease(s) cannot be judged")
        if lease_states.get(None):
            reasons.append("an unreadable lease may name it")
        statuses.append(status)
    order = {name: index for index, name in enumerate(superseded)}
    statuses.sort(key=lambda s: (not s.current, order.get(s.name, len(order)), s.name))
    return statuses


# -- locked housekeeping ---------------------------------------------------------------------
class _Locked:
    def __init__(self, root, *, create):
        self.root = os.fspath(root)
        self.create = create
        self.root_fd = self.versions_fd = None

    def __enter__(self):
        self.root_fd = ss.open_static_root(self.root, create=False)
        if self.root_fd is None:
            raise FileNotFoundError(errno.ENOENT, f"{self.root} does not exist")
        label = f"{self.root}/{ss.GENERATIONS_DIRECTORY}"
        self.versions_fd = ss._open_child_directory(self.root_fd, ss.GENERATIONS_DIRECTORY, label)
        if self.versions_fd is None:
            raise FileNotFoundError(errno.ENOENT, f"{label} does not exist")
        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(self.versions_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() > deadline:
                    self.__exit__(None, None, None)
                    raise ss.StaticGenerationError(errno.EAGAIN, f"{label} is locked by another housekeeping run")
                time.sleep(0.1)

    def __exit__(self, *exc):
        for fd in (self.versions_fd, self.root_fd):
            if fd is not None:
                os.close(fd)                       # releases the flock
        self.root_fd = self.versions_fd = None
        return False


@dataclass
class HousekeepingReport:
    activated: str | None = None
    notes: list = field(default_factory=list)
    pruned: list = field(default_factory=list)
    kept: list = field(default_factory=list)            # [(name, reasons)]
    dead_leases_removed: int = 0
    problems: list = field(default_factory=list)


def _remove_dead_leases(versions_fd, label, leases, report):
    leases_fd = _private_leases_directory(versions_fd, label, create=False)
    if leases_fd is None:
        return
    try:
        for name, lease in leases.items():
            if lease is not None and lease_state(lease) == DEAD:
                try:
                    os.unlink(name, dir_fd=leases_fd)
                    report.dead_leases_removed += 1
                except FileNotFoundError:
                    pass
    finally:
        os.close(leases_fd)


def _prune_one(versions_fd, label, name, report):
    """Rename aside, re-read leases (a process may have leased it meanwhile:
    put it back), then remove descriptor-relatively."""
    aside = f"{PRUNE_PREFIX}{name}-{secrets.token_hex(4)}"
    os.rename(name, aside, src_dir_fd=versions_fd, dst_dir_fd=versions_fd)
    claimed = [lease for lease in _read_leases(versions_fd, label).values()
               if lease is None or (lease["generation"] == name and lease_state(lease) != DEAD)]
    if claimed:
        os.rename(aside, name, src_dir_fd=versions_fd, dst_dir_fd=versions_fd)
        report.kept.append((name, ["leased while it was being pruned"]))
        return
    ss._remove_tree(versions_fd, aside, f"{label}/{aside}")
    report.pruned.append(name)


def housekeeping(root, *, activate=None, prune=True, now=None):
    """Locked lifecycle pass: record ``activate`` as current, remove stale
    build temporaries and dead leases, then prune what ``evaluate`` allows.
    Returns a HousekeepingReport. Raises only for a failure to lock or open;
    individual removal failures are reported and retained."""
    now = time.time() if now is None else now
    report = HousekeepingReport(activated=activate)
    label = f"{os.fspath(root)}/{ss.GENERATIONS_DIRECTORY}"
    with _Locked(root, create=False) as locked:
        versions_fd = locked.versions_fd
        ss._remove_stale_temporaries(versions_fd, label, now)
        on_disk = _generations_on_disk(versions_fd)
        if activate is not None and activate not in on_disk:
            raise ss.StaticGenerationError(errno.ENOENT, f"{label}/{activate} is not published")
        history, problem = _read_history(versions_fd, label)
        if history is None:
            report.problems.append(problem)
            # Keep the untrusted file as evidence and start a conservative
            # history: every generation's clock starts now.
            aside = f"{HISTORY_NAME}.untrusted-{int(now)}"
            try:
                os.rename(HISTORY_NAME, aside, src_dir_fd=versions_fd, dst_dir_fd=versions_fd)
            except OSError as exc:
                report.problems.append(f"could not set the untrusted history aside: {exc}")
                return report
            history = {"format": HISTORY_FORMAT, "current": None, "generations": {}}
            prune = False                               # nothing is pruned in the run that found it
        report.notes += _reconcile_history(history, on_disk, now, activate=activate)
        _write_history(versions_fd, history)
        leases = _read_leases(versions_fd, label)
        try:
            _remove_dead_leases(versions_fd, label, leases, report)
        except OSError as exc:
            report.problems.append(f"dead leases not removed: {exc}")
        leases = _read_leases(versions_fd, label)
        for status in evaluate(history, on_disk, leases, now, history_problem=None if prune else "pruning skipped"):
            if not status.prunable:
                report.kept.append((status.name, status.keep_reasons))
                continue
            try:
                _prune_one(versions_fd, label, status.name, report)
            except OSError as exc:
                report.problems.append(f"{status.name}: not pruned ({exc})")
                report.kept.append((status.name, [f"removal failed: {exc}"]))
        if report.pruned:
            remaining = set(_generations_on_disk(versions_fd))
            history["generations"] = {k: v for k, v in history["generations"].items() if k in remaining}
            _write_history(versions_fd, history)
    return report


def inventory(root, *, now=None):
    """Read-only: (statuses, history problem or None, sizes {name: (files,
    bytes)}). Writes nothing, takes no lock, removes nothing."""
    now = time.time() if now is None else now
    root_fd = ss.open_static_root(root, create=False)
    if root_fd is None:
        return [], None, {}
    try:
        label = f"{os.fspath(root)}/{ss.GENERATIONS_DIRECTORY}"
        versions_fd = ss._open_child_directory(root_fd, ss.GENERATIONS_DIRECTORY, label)
        if versions_fd is None:
            return [], None, {}
        try:
            on_disk = _generations_on_disk(versions_fd)
            history, problem = _read_history(versions_fd, label)
            leases = _read_leases(versions_fd, label)
            preview = json.loads(json.dumps(history)) if history is not None else None
            if preview is not None:
                _reconcile_history(preview, on_disk, now)
            statuses = evaluate(preview, on_disk, leases, now, history_problem=problem)
            sizes = {name: _tree_size(versions_fd, name, f"{label}/{name}") for name in on_disk}
            return statuses, problem, sizes
        finally:
            os.close(versions_fd)
    finally:
        os.close(root_fd)


def _tree_size(parent_fd, name, label, depth=0):
    fd = ss._open_child_directory(parent_fd, name, label)
    if fd is None:
        return (0, 0)
    files = size = 0
    try:
        for child in os.listdir(fd):
            info = os.stat(child, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode) and depth < ss.MAX_DEPTH:
                sub = _tree_size(fd, child, f"{label}/{child}", depth + 1)
                files, size = files + sub[0], size + sub[1]
            elif stat.S_ISREG(info.st_mode):
                files, size = files + 1, size + info.st_size
    finally:
        os.close(fd)
    return files, size
