"""The rolling audio-gap history: compressed, in RAM only, bounded by time and by size (docs/audio-gap-diagnostics.md).

Standard library only, and no engine imports: the engine writes it, the web application and commands read it.

One segment file covers about a minute and is a series of complete gzip members, one for each second. So a reader never
needs the writer's cooperation: `zcat` and the functions below read a segment while it grows, and a write that was cut
short costs that one member. Segment names carry the start time and the writer's session, and sort in time order.
"""
import gzip
import json
import os
import time
import uuid
import zlib
from pathlib import Path

HISTORY_DIR = Path("/run/isadoraair/audio-gap-history")
STATUS_NAME = "status.json"
DEFAULT_MINUTES = 20
DEFAULT_MAX_MB = 32
SEGMENT_S = 60.0
FLUSH_S = 1.0
STATUS_STALE_S = 10.0
RAM_FILESYSTEMS = frozenset({"tmpfs", "ramfs"})
# However large the configured limit, the history takes no more than this part of what its filesystem still offers.
MAX_FREE_SHARE = 0.25


def filesystem_type(path, mounts="/proc/self/mounts"):
    """The type of the filesystem that holds `path` (or its nearest existing parent), None if it cannot be told."""
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    path = str(path.resolve())
    best = (-1, None)
    try:
        for line in Path(mounts).read_text(encoding="utf-8").splitlines():
            fields = line.split()
            point = fields[1].replace("\\040", " ")
            if path == point or path.startswith(point.rstrip("/") + "/"):
                best = max(best, (len(point), fields[2]), key=lambda item: item[0])
    except (OSError, IndexError, UnicodeError):
        return None
    return best[1]


def segments(directory=HISTORY_DIR):
    return sorted(Path(directory).glob("h-*.jsonl.gz"))


def segment_start(path):
    try:
        return int(Path(path).name.split("-")[1]) / 1000.0
    except (IndexError, ValueError):
        return None


def read_status(directory=HISTORY_DIR, now=None):
    """The writer's last status with "fresh" added, or None when there is none."""
    try:
        status = json.loads((Path(directory) / STATUS_NAME).read_text(encoding="utf-8"))
        status["fresh"] = 0 <= (time.time() if now is None else now) - status["updated"] + 2.0 < STATUS_STALE_S
        return status
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _members(data):
    """The decompressed gzip members of one segment, as far as they are complete."""
    while data:
        engine = zlib.decompressobj(31)
        try:
            text = engine.decompress(data)
        except zlib.error:
            return
        if not engine.eof:
            return
        yield text
        data = engine.unused_data


def read_records(source=HISTORY_DIR, start=None, end=None):
    """Every record between two wall-clock times, oldest first. `source` is a directory of segments, one segment, or a
    plain JSON-lines file of r0193 and earlier (its rotated `.1` sibling is read too), or the folder of a capture, whose
    two parts overlap by a second or more."""
    source = Path(source)
    if (source / "history").is_dir():
        before = read_records(source / "history", start, end)
        last = before[-1]["wall_ts"] if before else float("-inf")
        return before + [record for record in read_records(source / "history-after", start, end) if record["wall_ts"] > last]
    if source.is_dir():
        files = segments(source)
    elif source.suffix == ".gz":
        files = [source]
    else:
        files = [Path(f"{source}.1"), source]
    records = []
    for path in files:
        first = segment_start(path)
        if end is not None and first is not None and first > end + 1:
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue        # expired between the listing and the read
        for text in _members(data) if path.suffix == ".gz" else (data,):
            for line in text.splitlines():
                try:
                    record = json.loads(line)
                    stamp = record["wall_ts"]
                    if (start is None or stamp >= start) and (end is None or stamp <= end):
                        records.append(record)
                except (ValueError, KeyError, TypeError):
                    continue
    records.sort(key=lambda item: item["wall_ts"])
    return records


class RollingHistory:
    """The one writer. Every method runs on the diagnostic thread; none of them raises for a full or missing disk."""

    def __init__(self, directory=HISTORY_DIR, *, retention_s=DEFAULT_MINUTES * 60, max_bytes=DEFAULT_MAX_MB * 1024 * 1024,
                 segment_s=SEGMENT_S, flush_s=FLUSH_S, require_ram=True, clock=time.time):
        self.directory = Path(directory)
        self.retention_s, self.max_bytes = float(retention_s), int(max_bytes)
        self.segment_s, self.flush_s, self.require_ram, self.clock = float(segment_s), float(flush_s), require_ram, clock
        self.session = uuid.uuid4().hex[:8]
        self.started = clock()
        self.state = "new"
        self.error = None
        self.extra = {}             # further status fields, set by the owner
        self._pending, self._pending_since = [], None
        self._path = self._fd = None
        self._segment_started = self._segment_bytes = self._sequence = 0
        self._limit = self.max_bytes

    def open(self):
        """True when records can be kept. Never falls back to a disk: without RAM storage nothing is recorded."""
        kind = filesystem_type(self.directory)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            if self.require_ram and kind not in RAM_FILESYSTEMS:
                self.state, self.error = "not_ram_backed", f"{self.directory} is on {kind or 'an unknown filesystem'}, not in RAM"
            else:
                self.state = "active"
                self._enforce(self.clock())
        except OSError as exc:
            self.state, self.error = "failed", str(exc)[:200]
        self._write_status()
        return self.state == "active"

    def append(self, record):
        if self.state != "active":
            return
        now = self.clock()
        # Digital silence measures -inf dB; json writes it as -Infinity, which json reads back.
        self._pending.append(json.dumps(record, separators=(",", ":"), ensure_ascii=True, default=str))
        if self._pending_since is None:
            self._pending_since = now
        elif not 0 <= now - self._pending_since < self.flush_s:
            self.flush()

    def flush(self):
        if self.state != "active" or not self._pending:
            return
        now = self.clock()
        lines, self._pending, self._pending_since = self._pending, [], None
        try:
            if self._fd is None or not 0 <= now - self._segment_started < self.segment_s or self._segment_bytes > self._limit // 8:
                self._next_segment(now)
            self._write(lines)
            self.error = None
        except OSError as exc:      # full: give up the oldest minute, and this second
            self.error = str(exc)[:200]
            self._close()
            for path in segments(self.directory)[:1]:
                path.unlink(missing_ok=True)
        self._write_status()

    def close(self):
        self.flush()
        self._close()
        if self.state == "active":
            self.state = "stopped"
            self._write_status()

    def _write(self, lines):
        data = gzip.compress(("\n".join(lines) + "\n").encode("ascii"), 6, mtime=0)
        if os.write(self._fd, data) != len(data):
            raise OSError("short write")
        self._segment_bytes += len(data)

    def _next_segment(self, now):
        self._close()
        self._enforce(now)
        self._sequence += 1
        path = self.directory / f"h-{int(now * 1000):013d}-{self.session}-{self._sequence:05d}.jsonl.gz"
        self._fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o640)
        self._path, self._segment_started, self._segment_bytes = path, now, 0
        # Each segment names its session, so a restart is visible even in a history that lost its first minutes.
        self._write([json.dumps({"kind": "session", "wall_ts": now, "monotonic_ns": time.monotonic_ns(), "session": self.session,
                                 "session_started": self.started, "sequence": self._sequence, "writer": "engine", "pid": os.getpid()})])

    def _close(self):
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    def _enforce(self, now):
        """Drops whole segments, oldest first: those that ended before the retention time, then those over the limit."""
        files = segments(self.directory)
        sizes, ends = {}, {}
        for index, path in enumerate(files):
            try:
                stat = path.stat()
            except OSError:
                continue
            sizes[path], ends[path] = stat.st_size, stat.st_mtime
        room = os.statvfs(self.directory)
        total = sum(sizes.values())
        self._limit = max(1024 * 1024, min(self.max_bytes, int((room.f_bavail * room.f_frsize + total) * MAX_FREE_SHARE)))
        for path in self.directory.parent.glob("audio_gap_diagnostics.jsonl*"):
            if path.stat().st_mtime < now - self.retention_s:       # the last ring of r0193
                path.unlink(missing_ok=True)
        for path in list(sizes):
            # One segment's worth of room is kept free for the next one.
            if ends[path] < now - self.retention_s or total > self._limit - self._limit // 8:
                path.unlink(missing_ok=True)
                total -= sizes.pop(path)

    def _write_status(self):
        files = segments(self.directory)
        used = 0
        for path in files:
            try:
                used += path.stat().st_size
            except OSError:
                pass
        now = self.clock()
        oldest = segment_start(files[0]) if files else None
        status = {"state": self.state, "updated": now, "session": self.session, "session_started": self.started, "pid": os.getpid(),
                  "retention_s": self.retention_s, "max_bytes": self._limit, "bytes": used, "segments": len(files), "oldest": oldest,
                  "history_s": round(now - oldest, 1) if oldest else 0.0, "error": self.error, **self.extra}
        temporary = self.directory / f".{STATUS_NAME}.tmp"
        try:
            temporary.write_text(json.dumps(status, default=str), encoding="utf-8")
            os.replace(temporary, self.directory / STATUS_NAME)
        except OSError:
            pass


def discard_history(directory=HISTORY_DIR):
    """Diagnostics are off: free the memory an earlier run still holds, including the two files of r0193."""
    for path in (*segments(directory), Path(directory) / STATUS_NAME, *Path(directory).parent.glob("audio_gap_diagnostics.jsonl*")):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


class HostSampler:
    """One small record a second about the host and the engine process, from procfs and the unit cgroups only. What a
    kernel does not offer is None. Values are per interval, so a reader needs no neighbouring record."""

    DISK_PREFIXES = ("sd", "vd", "xvd", "nvme", "mmcblk")

    def __init__(self, proc="/proc", cgroups="/sys/fs/cgroup"):
        self.proc, self.cgroups = Path(proc), Path(cgroups)
        self._last, self._last_at = {}, None
        self._ticks = os.sysconf("SC_CLK_TCK")

    def _delta(self, key, value):
        previous = self._last.get(key)
        self._last[key] = value
        return None if previous is None or value < previous else value - previous

    def _text(self, *parts, root=None):
        try:
            return (root or self.proc).joinpath(*parts).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def sample(self, now=None):
        now = time.monotonic() if now is None else now
        elapsed = None if self._last_at is None else now - self._last_at
        self._last_at = now
        return {"kind": "host", "interval_ms": None if elapsed is None else round(elapsed * 1000, 1), "pressure_us": self._pressure(),
                "cpu": self._cpu(), "memory": self._memory(), "disks": self._disks(), "engine": self._threads(), "units_cpu_ms": self._units()}

    def _pressure(self):
        """Microseconds of stall in the interval: `some` = at least one task waited, `full` = all of them."""
        result = {}
        for resource in ("cpu", "io", "memory"):
            for line in self._text("pressure", resource).splitlines():
                scope, _, rest = line.partition(" ")
                total = rest.rpartition("total=")[2]
                if total.isdigit():
                    result[f"{resource}_{scope}"] = self._delta(("psi", resource, scope), int(total))
        return result or None

    def _cpu(self):
        result = {}
        for line in self._text("stat").splitlines():
            name, _, rest = line.partition(" ")
            if name == "cpu":
                values = [int(v) for v in rest.split()]
                busy = self._delta("busy", sum(values[:3]) + sum(values[5:8]))
                total = self._delta("total", sum(values[:8]))
                steal = self._delta("steal", values[7])
                result.update(busy_pct=round(100 * busy / total, 1) if busy is not None and total else None,
                              steal_ms=None if steal is None else round(steal * 1000 / self._ticks))
            elif name == "ctxt":
                result["context_switches"] = self._delta("ctxt", int(rest))
            elif name in ("procs_running", "procs_blocked"):
                result[name] = int(rest)
        return result or None

    def _memory(self):
        result = {}
        for line in self._text("meminfo").splitlines()[:20]:
            name, _, rest = line.partition(":")
            if name in ("MemAvailable", "SwapFree"):
                result[f"{name}_mb"] = int(rest.split()[0]) // 1024
        for line in self._text("vmstat").splitlines():
            name, _, value = line.partition(" ")
            if name in ("pswpin", "pswpout", "pgmajfault"):
                result[name] = self._delta(name, int(value))
        return result or None

    def _disks(self):
        result = {}
        for line in self._text("diskstats").splitlines():
            fields = line.split()
            name = fields[2]
            if not name.startswith(self.DISK_PREFIXES) or (name[-1].isdigit() and not name.startswith(("nvme", "mmcblk"))) or "p" in name[4:]:
                continue
            reads, read_ms, writes, write_ms, busy_ms = (self._delta((name, i), int(fields[i])) for i in (3, 6, 7, 10, 12))
            sectors = self._delta((name, 9), int(fields[9]))
            if reads is None or not (reads or writes or busy_ms):
                continue
            result[name] = {"reads": reads, "writes": writes, "written_kb": None if sectors is None else sectors // 2, "busy_ms": busy_ms,
                            "await_ms": round((read_ms + write_ms) / (reads + writes), 2) if reads + writes else None}
        return result

    def _threads(self):
        """How long this process's threads were ready to run but had to wait for a processor."""
        total = worst = 0
        main = None
        try:
            tasks = os.listdir(self.proc / "self" / "task")
        except OSError:
            return None
        for task in tasks:
            fields = self._text("self", "task", task, "schedstat").split()
            waited = self._delta(("wait", task), int(fields[1])) if len(fields) >= 2 else None
            if waited is None:
                continue
            total, worst = total + waited, max(worst, waited)
            if task == str(os.getpid()):
                main = waited
        # Forget the counters of threads that are gone.
        gone = [key for key in self._last if isinstance(key, tuple) and key[0] == "wait" and key[1] not in tasks]
        for key in gone:
            del self._last[key]
        return {"threads": len(tasks), "wait_ms_total": round(total / 1e6, 2), "wait_ms_worst_thread": round(worst / 1e6, 2),
                "wait_ms_main": None if main is None else round(main / 1e6, 2)}

    def _units(self):
        """Processor time of the busiest services: this is how analysis, imports, ingest and backups show themselves."""
        used = {}
        try:
            names = [("system.slice", name) for name in os.listdir(self.cgroups / "system.slice") if name.endswith(".service")]
        except OSError:
            return None
        for parts in (*names, ("user.slice",)):
            first = self._text(*parts, "cpu.stat", root=self.cgroups).partition("\n")[0].split()
            if len(first) == 2 and first[1].isdigit():
                delta = self._delta(("unit", parts[-1]), int(first[1]))
                if delta is not None and delta >= 5000:
                    used[parts[-1].removesuffix(".service")] = round(delta / 1000)
        return dict(sorted(used.items(), key=lambda item: -item[1])[:10])
