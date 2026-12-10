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

Publication, lease creation and housekeeping share the exclusive flock on
the versions directory. Only already-eligible unleased trees are detached.
Their private removal remnants and interrupted builds have distinct names.
"""
from __future__ import annotations

import errno
import fcntl
import json
import math
import re
import os
import secrets
import stat
import time
from contextlib import nullcontext
from dataclasses import dataclass, field

from . import static_storage as ss

RETAIN_PREVIOUS = 10
RETAIN_SECONDS = 180 * 24 * 3600
HISTORY_NAME = ss.PRIVATE_HISTORY
HISTORY_FORMAT = 2
LEASES_DIRECTORY = ss.PRIVATE_LEASES_DIRECTORY
LEASE_SUFFIX = ".lease"
PRUNE_PREFIX = ".removed-"
GENERATION_NAME = re.compile(rf"[0-9a-f]{{{ss.GENERATION_ID_LENGTH}}}")
LOCK_TIMEOUT_SECONDS = 60.0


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


def write_lease(root, identity, *, lock=None):
    """Record a lease while holding the same lock as final prune eligibility."""
    if not GENERATION_NAME.fullmatch(identity):
        raise ValueError("invalid generation identity")
    with nullcontext(lock) if lock is not None else GenerationLock(root, timeout=0) as locked:
        versions_fd = locked.versions_fd
        generation_fd = ss._open_child_directory(versions_fd, identity, f"{locked.label}/{identity}")
        if generation_fd is None:
            raise FileNotFoundError(errno.ENOENT, "generation no longer published")
        os.close(generation_fd)
        payload = json.dumps(dict(process_identity(), generation=identity)).encode("ascii")
        directory = ss.open_private_directory(versions_fd, LEASES_DIRECTORY, locked.label, create=True)
        name = f"{identity}-{secrets.token_hex(8)}{LEASE_SUFFIX}"
        try:
            ss._write_new_file(directory, name, [payload], f"{locked.label}/{name}", private=True)
        finally:
            os.close(directory)
    return name


def _read_leases(versions_fd, label):
    """{lease name: parsed lease or None (unreadable)}."""
    leases_fd = ss.open_private_directory(versions_fd, LEASES_DIRECTORY, label)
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
                    if (not isinstance(lease, dict)
                            or not isinstance(lease.get("generation"), str)
                            or not GENERATION_NAME.fullmatch(lease["generation"])
                            or type(lease.get("pid")) is not int or lease["pid"] <= 0
                            or type(lease.get("start_time")) is not int or lease["start_time"] < 0
                            or not all(isinstance(lease.get(key), str) and lease[key]
                                       for key in ("boot_id", "pid_namespace"))):
                        raise ValueError("malformed lease")
                result[name] = lease
            except (OSError, ValueError):
                result[name] = None
    finally:
        os.close(leases_fd)
    return result


# -- history ----------------------------------------------------------------------------------
def _empty_history():
    return {"format": HISTORY_FORMAT, "current": None, "generations": {}, "previous": []}


def _read_history(versions_fd, label):
    """Return validated history, or a reason to retain everything."""
    try:
        fd = os.open(HISTORY_NAME, ss._primitives().entry, dir_fd=versions_fd)
    except FileNotFoundError:
        return _empty_history(), None
    except OSError as exc:
        return None, f"{label}/{HISTORY_NAME} could not be opened safely: {exc}"
    try:
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError("not a regular file")
            history = json.loads(handle.read(4 * 1024 * 1024))
        generations, previous, current = history["generations"], history["previous"], history["current"]
        if history["format"] != HISTORY_FORMAT or not isinstance(generations, dict) or not isinstance(previous, list):
            raise ValueError("unexpected format")
        if current is not None and current not in generations:
            raise ValueError("current generation is missing")
        if len(set(previous)) != len(previous) or set(previous) != set(generations) - {current}:
            raise ValueError("inconsistent supersession order")
        for name, entry in generations.items():
            if not GENERATION_NAME.fullmatch(name):
                raise ValueError("invalid generation identity")
            for key in ("first_published", "last_activated", "superseded_at"):
                value = entry[key]
                optional = key == ("superseded_at" if name == current else "last_activated")
                if optional and value is None:
                    continue
                if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                    raise ValueError(f"invalid {key}")
            if name == current and entry["superseded_at"] is not None:
                raise ValueError("current generation cannot be superseded")
        return history, None
    except (OSError, ValueError, OverflowError, KeyError, TypeError) as exc:
        return None, f"{label}/{HISTORY_NAME} is malformed: {exc}"


def _write_history(versions_fd, label, history):
    directory = ss.open_private_directory(versions_fd, ss.PRIVATE_STAGING, label, create=True)
    temporary = f"{ss.TEMP_PREFIX}history-{secrets.token_hex(8)}"
    try:
        contents = (json.dumps(history, indent=1, sort_keys=True) + "\n").encode("ascii")
        ss._write_new_file(directory, temporary, [contents], f"{label}/{HISTORY_NAME}", private=True)
        os.rename(temporary, HISTORY_NAME, src_dir_fd=directory, dst_dir_fd=versions_fd)
        os.fsync(versions_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass
        finally:
            os.close(directory)


def _generations_on_disk(versions_fd):
    names = []
    for name in os.listdir(versions_fd):
        if not GENERATION_NAME.fullmatch(name):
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
    previous = history["previous"]
    unknown = []
    on_disk = set(on_disk)
    for name in sorted(on_disk - generations.keys()):
        generations[name] = {"first_published": now, "last_activated": None, "superseded_at": now}
        unknown.append(name)
        notes.append(f"{name}: not in the history; retained from now")
    previous[:] = unknown + [name for name in previous if name in on_disk]
    for name in generations.keys() - on_disk:
        del generations[name]
    if history["current"] not in on_disk:
        history["current"] = None
    if activate is not None and history["current"] != activate:
        prior = history["current"]
        if prior is not None:
            generations[prior]["superseded_at"] = now
            previous.append(prior)
        previous.remove(activate)
        generations[activate].update(last_activated=now, superseded_at=None)
        history["current"] = activate
        notes.append(f"{activate}: activated" + (f" (superseding {prior})" if prior else ""))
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
    superseded = list(reversed((history or {}).get("previous", [])))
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
        if current is None:
            reasons.append("no active generation recorded")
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
class GenerationLock:
    def __init__(self, root, *, create=False, timeout=None):
        self.root = os.fspath(root)
        self.create = create
        self.timeout = LOCK_TIMEOUT_SECONDS if timeout is None else timeout
        self.label = f"{self.root}/{ss.GENERATIONS_DIRECTORY}"
        self.versions_fd = None

    def __enter__(self):
        root_fd = ss.open_static_root(self.root, create=self.create)
        if root_fd is None:
            raise FileNotFoundError(errno.ENOENT, f"{self.root} does not exist")
        try:
            self.versions_fd = ss._open_directory(
                root_fd, ss.GENERATIONS_DIRECTORY, self.label, ss._primitives(), create=self.create, static=True)
        finally:
            os.close(root_fd)
        if self.versions_fd is None:
            raise FileNotFoundError(errno.ENOENT, f"{self.label} does not exist")
        deadline = time.monotonic() + self.timeout
        try:
            while True:
                try:
                    fcntl.flock(self.versions_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return self
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ss.StaticGenerationError(errno.EAGAIN, f"{self.label} is locked") from None
                    time.sleep(0.1)
        except BaseException:
            os.close(self.versions_fd)
            self.versions_fd = None
            raise

    def __exit__(self, *exc):
        os.close(self.versions_fd)
        self.versions_fd = None


@dataclass
class HousekeepingReport:
    activated: str | None = None
    notes: list = field(default_factory=list)
    pruned: list = field(default_factory=list)
    kept: list = field(default_factory=list)            # [(name, reasons)]
    dead_leases_removed: int = 0
    problems: list = field(default_factory=list)


def _remove_dead_leases(versions_fd, label, leases, report):
    leases_fd = ss.open_private_directory(versions_fd, LEASES_DIRECTORY, label)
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
    """Detach an eligible, unleased generation while holding GenerationLock."""
    directory = ss.open_private_directory(versions_fd, ss.PRIVATE_STAGING, label, create=True)
    aside = f"{PRUNE_PREFIX}{name}-{secrets.token_hex(4)}"
    try:
        os.rename(name, aside, src_dir_fd=versions_fd, dst_dir_fd=directory)
        report.pruned.append(name)
        try:
            ss._remove_tree(directory, aside, f"{label}/{ss.PRIVATE_STAGING}/{aside}")
        except OSError as exc:
            report.problems.append(f"{name}: detached, private cleanup deferred ({exc})")
    finally:
        os.close(directory)


def housekeeping(root, *, activate=None, prune=True, now=None, lock=None):
    """Record activation and safely prune under the publication and lease lock."""
    now = time.time() if now is None else now
    report = HousekeepingReport(activated=activate)
    with nullcontext(lock) if lock is not None else GenerationLock(root) as locked:
        versions_fd, label = locked.versions_fd, locked.label
        directory = ss.open_private_directory(versions_fd, ss.PRIVATE_STAGING, label)
        if directory is not None:
            try:
                staging_label = f"{label}/{ss.PRIVATE_STAGING}"
                ss._remove_stale_temporaries(directory, staging_label, now)
                ss._remove_stale_temporaries(directory, staging_label, now, prefix=PRUNE_PREFIX)
            finally:
                os.close(directory)
        on_disk = _generations_on_disk(versions_fd)
        if activate is not None and activate not in on_disk:
            raise ss.StaticGenerationError(errno.ENOENT, f"{label}/{activate} is not published")
        history, problem = _read_history(versions_fd, label)
        if history is None or (history["current"] is not None and history["current"] not in on_disk):
            report.problems.append(problem or "recorded current generation is missing; rebuilding history")
            directory = ss.open_private_directory(versions_fd, ss.PRIVATE_STAGING, label, create=True)
            try:
                aside = f"{ss.TEMP_PREFIX}untrusted-history-{secrets.token_hex(8)}"
                os.rename(HISTORY_NAME, aside, src_dir_fd=versions_fd, dst_dir_fd=directory)
            finally:
                os.close(directory)
            history = _empty_history()
            prune = False
        report.notes += _reconcile_history(history, on_disk, now, activate=activate)
        _write_history(versions_fd, label, history)
        leases = _read_leases(versions_fd, label)
        try:
            _remove_dead_leases(versions_fd, label, leases, report)
        except OSError as exc:
            report.problems.append(f"dead leases not removed: {exc}")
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
            _reconcile_history(history, _generations_on_disk(versions_fd), now)
            _write_history(versions_fd, label, history)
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
            if preview is not None and preview["current"] is not None and preview["current"] not in on_disk:
                preview, problem = None, "recorded current generation is missing"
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
