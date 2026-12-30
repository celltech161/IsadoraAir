"""Silence at the mixer output, and what counts as a confirmed transport interruption (docs/audio-gap-diagnostics.md).

Standard library only. Nothing here runs on an audio streaming thread: GStreamer's own `level` element measures the
signal, the engine's main loop feeds SilenceDetector, and the diagnostic thread writes the log and watches the triggers.
"""
import json
import math
import os
import time
from collections import deque
from pathlib import Path

STATE_DIR = Path("/var/lib/isadoraair/audio-gaps")
SILENCE_LOG_NAME = "silence-events.jsonl"
SILENCE_THRESHOLD_DB = -60.0
SILENCE_MIN_S = 0.100
SILENCE_WINDOW_MS = 10
SILENCE_LOG_MAX_BYTES = 2 * 1024 * 1024
SILENCE_EVENTS_PER_MINUTE = 30


class SilenceDetector:
    """Turns consecutive level windows into silences. Silent means: the peak of every channel is below the threshold.

    `observe` returns ("started", start) once the minimum duration is reached, ("ended", start, end) when sound returns
    after that, else None. Times are the pipeline's running time in seconds, exact to one window at each end."""

    def __init__(self, threshold_db=SILENCE_THRESHOLD_DB, min_s=SILENCE_MIN_S, window_s=SILENCE_WINDOW_MS / 1000.0):
        self.threshold_db = float(threshold_db)
        # A silence rarely begins on a window's edge: one that lasts the minimum holds one full window less.
        self.min_s = float(min_s) - float(window_s)
        self.start = self.end = None
        self.confirmed = False

    def observe(self, peaks, at, duration):
        if peaks and all(math.isnan(p) or p < self.threshold_db for p in peaks):
            if self.start is None:
                self.start = at
            self.end = at + duration
            if not self.confirmed and self.end - self.start >= self.min_s - 1e-6:
                self.confirmed = True
                return ("started", self.start)
            return None
        return self.finish()

    def finish(self):
        start, end, confirmed = self.start, self.end, self.confirmed
        self.start = self.end = None
        self.confirmed = False
        return ("ended", start, end) if confirmed else None


def classify_silence(before, after):
    """What the engine's own state says about a silence. It names circumstances; it is not a verdict about a fault.

    Returns (circumstance, intentional). `intentional` is True only when the operating state itself explains silence."""
    if before.get("starting"):
        return "engine_startup", True
    if after.get("stopping"):
        return "engine_shutdown", True
    if before.get("fade_to_stop") or after.get("fade_to_stop"):
        return "fade_to_stop", True
    playing = {d["occurrence"] for d in before.get("decks", ()) if not d["paused"]}
    if not playing and any(d["paused"] for d in before.get("decks", ())):
        return "deck_paused", True
    if not playing and before.get("mode") == "manual":
        return "manual_idle", True
    later = {d["occurrence"] for d in after.get("decks", ()) if not d["paused"]}
    if not playing:
        return "nothing_playing", False
    # One item throughout: usually a pause in the recording itself.
    return ("within_item" if playing == later and len(playing) == 1 else "at_transition"), False


class SilenceLog:
    """One compact JSON line for each finished silence, on disk: at most two files, and a limited number a minute."""

    def __init__(self, directory=STATE_DIR, max_bytes=SILENCE_LOG_MAX_BYTES, per_minute=SILENCE_EVENTS_PER_MINUTE):
        self.path = Path(directory) / SILENCE_LOG_NAME
        self.max_bytes, self.per_minute = int(max_bytes), int(per_minute)
        self._queue = deque(maxlen=256)     # appended by the main loop, emptied by the diagnostic thread
        self._recent = deque()
        self._suppressed = 0
        self.last_error = None

    def add(self, event):
        self._queue.append(event)

    def write_pending(self, now=None):
        now = time.monotonic() if now is None else now
        while self._queue:
            event = self._queue.popleft()
            while self._recent and now - self._recent[0] > 60:
                self._recent.popleft()
            if len(self._recent) >= self.per_minute:
                self._suppressed += 1
                continue
            self._recent.append(now)
            if self._suppressed:
                event = {**event, "not_logged_before_this": self._suppressed}
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size >= self.max_bytes:
                    os.replace(self.path, f"{self.path}.1")
                with open(self.path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(event, separators=(",", ":"), default=str) + "\n")
                self._suppressed = 0
                self.last_error = None
            except OSError as exc:
                self.last_error = str(exc)[:200]


def read_silence_events(directory=STATE_DIR, start=None, end=None):
    events = []
    for name in (f"{SILENCE_LOG_NAME}.1", SILENCE_LOG_NAME):
        try:
            lines = (Path(directory) / name).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                event = json.loads(line)
                if (start is None or event["ended"] >= start) and (end is None or event["started"] <= end):
                    events.append(event)
            except (ValueError, KeyError, TypeError):
                continue
    return events


class InterruptionTrigger:
    """Decides on the diagnostic thread whether a record proves that audio transport was interrupted.

    Only three findings count, each one a fact about the transport itself and never about the sound:
      * the program's own timeline jumped at the mixer output (a timestamp gap of 8 ms or more, or DISCONT);
      * a running ALSA endpoint (A engine playback, B processor input, C processor output) left RUNNING, or its position
        went backwards (B and C);
      * the position of B or C stood still for 100 ms or more.
    Silence, late callbacks and the encoder's capture (D, often restarted by the operator) never trigger. Nothing counts
    until every endpoint in use has been healthy for `settle_s`, so a start or a restarted processor counts once at most.
    """

    BOUNDARIES = ("A_pre_playback", "B_pre_capture", "C_post_playback")

    def __init__(self, settle_s=30.0, stall_ms=100.0, min_interval_s=900.0, per_day=6):
        self.settle_s, self.stall_ms, self.min_interval_s, self.per_day = settle_s, stall_ms, min_interval_s, per_day
        self._healthy_since = None
        self._fired = deque()
        self.suppressed = 0

    def _faults(self, record):
        faults = []
        pre = record.get("pre") or {}
        if (pre.get("continuity_event_delta") or 0) > 0:
            faults.append(f"program timeline jumped at the mixer output (gap {(pre.get('last_continuity_pts_gap_ns') or 0) / 1e6:.0f} ms)")
        for name, item in (record.get("alsa_boundaries") or {}).items():
            if name not in self.BOUNDARIES or not isinstance(item, dict):
                continue
            if "samples" not in item:       # A: one plain status for each record, without a window's extremes
                if item.get("state") not in (None, "RUNNING"):
                    faults.append(f"{name} left RUNNING ({item['state']})")
                continue
            if not item["samples"]:
                continue
            if item.get("non_running_count"):
                faults.append(f"{name} left RUNNING ({item.get('state')})")
            if item.get("pointer_reset_count"):
                faults.append(f"{name} position went backwards")
            if (item.get("hw_ptr_stall_max_ms") or 0) >= self.stall_ms:
                faults.append(f"{name} stood still for {item['hw_ptr_stall_max_ms']:.0f} ms")
        return faults

    def observe(self, record, now=None):
        now = time.monotonic() if now is None else now
        faults = self._faults(record)
        settled = self._healthy_since is not None and now - self._healthy_since >= self.settle_s
        if not faults:
            if self._healthy_since is None:
                self._healthy_since = now
            return None
        self._healthy_since = None      # one incident fires once, however long it lasts
        if not settled:
            return None
        while self._fired and now - self._fired[0] > 86400:
            self._fired.popleft()
        if len(self._fired) >= self.per_day or (self._fired and now - self._fired[-1] < self.min_interval_s):
            self.suppressed += 1
            return None
        self._fired.append(now)
        return "; ".join(faults)[:300]


class AudioGapMonitor:
    """What the engine adds to its transport records: silences, host pressure and confirmed interruptions.

    `on_level` and `on_loop_tick` run on the engine's main loop and only compute; everything that touches a file or
    starts a process runs in `housekeeping` and `observe`, on the diagnostic thread."""

    LOOP_TICK_MS = 100

    def __init__(self, context_fn, *, host_sampler=None, log=None, launch_fn=None):
        self.context_fn = context_fn        # the engine's decks, mode and state at this moment
        self.host = host_sampler
        self.log = log or SilenceLog()
        self.launch_fn = launch_fn          # None: automatic capture is off
        self.detector = SilenceDetector()
        self.trigger = InterruptionTrigger()
        self._open = None
        self._tick_due = None
        self._loop_late_ms = 0.0
        self.silences = 0
        self.last_launch = None

    def on_level(self, peaks, at, duration, wall_offset):
        """One level window. `wall_offset` turns the pipeline's running time into wall-clock time."""
        found = self.detector.observe(peaks, at, duration)
        if found is not None:
            self._found(found, wall_offset)

    def _found(self, found, wall_offset):
        if found[0] == "started":
            self._open = {"started": round(found[1] + wall_offset, 3), "before": self.context_fn()}
            return
        opened, self._open = self._open, None
        if opened is None:
            return
        after = self.context_fn()
        circumstance, intentional = classify_silence(opened["before"], after)
        self.silences += 1
        self.log.add({"started": opened["started"], "ended": round(found[2] + wall_offset, 3),
                      "duration_ms": round((found[2] - found[1]) * 1000), "resolution_ms": SILENCE_WINDOW_MS,
                      "threshold_dbfs": self.detector.threshold_db, "circumstance": circumstance, "intentional": intentional,
                      "at_start": opened["before"], "at_end": after})

    def finish(self, wall_offset=0.0):
        """The engine stops: a silence that is still open ends here."""
        found = self.detector.finish()
        if found is not None:
            self._found(found, wall_offset)

    def on_loop_tick(self, now=None):
        """How late the main loop ran this timer: the loop that starts and ends decks."""
        now = time.monotonic() if now is None else now
        if self._tick_due is not None:
            self._loop_late_ms = max(self._loop_late_ms, (now - self._tick_due) * 1000)
        self._tick_due = now + self.LOOP_TICK_MS / 1000.0
        return True

    def housekeeping(self, history):
        self.log.write_pending()
        opened = self._open
        history.extra = {"silence": {"since": opened["started"] if opened else None, "logged": self.silences, "error": self.log.last_error},
                         "automatic": {"on": self.launch_fn is not None, "suppressed": self.trigger.suppressed, "last": self.last_launch}}
        if self.host is not None:
            record = self.host.sample()
            late, self._loop_late_ms = self._loop_late_ms, 0.0
            record.update(wall_ts=time.time(), monotonic_ns=time.monotonic_ns(), main_loop_late_ms=round(max(0.0, late), 1),
                          silent_since=opened["started"] if opened else None)
            history.append(record)

    def observe(self, record):
        if self.launch_fn is None or record is None:
            return
        reason = self.trigger.observe(record)
        if reason is not None:
            self.last_launch = record.get("wall_ts")
            self.launch_fn(reason, record.get("wall_ts"))
