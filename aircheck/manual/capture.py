"""Capture thread: readiness gate, capture generations, loss classification
and timestamp anchors (1.23-B3, AD-15/AD-16/AD-18 as accepted).

State machine (one thread owns the PCM handle):

  WAIT       the device is NOT opened; poll the producer substream with backoff.
  OPEN       open the capture alias at the exact station rate, S16_LE, 16384/131072;
             any granted mismatch -> close at once.
  VERIFY     immediately re-read producer and slave; if this reader became a first
             opener (slave not producer-compatible) or the producer changed ->
             close at once (first-opener release) and back to WAIT.
  CAPTURING  read, count samples, record anchors, check the producer between and
             after reads; any loss -> release immediately (no hold) -> WAIT.

A capture *generation* is one continuous open handle after VERIFY. Within a
generation the sample index is exact (frames delivered to the recorder, from 0).
Any discontinuity ends the generation; nothing is ever bridged. The gap
between generations is recorded with its classification and with an exactness
label: exact, estimated or unknown.

Amplitude is never consulted. Digital silence is valid audio.
"""
import errno
import queue
import threading
import time
import uuid

from aircheck.manual import alsa
from aircheck.manual import source as src

# Loss / end classifications
SOURCE_LOST = "source_lost"                    # producer substream not RUNNING (absent, closed, stalled)
SOURCE_INCOMPATIBLE = "source_incompatible"    # producer RUNNING with other format/rate/channels
CAPTURE_OVERRUN = "capture_overrun"            # this reader's xrun (-EPIPE)
CAPTURE_STALLED = "capture_stalled"            # no frames for STALL_PERIODS periods with producer RUNNING
CAPTURE_DEVICE_LOST = "capture_device_lost"    # -ENODEV / -EBADFD / other read error
QUEUE_OVERFLOW = "queue_overflow"              # downstream (encoder/storage) could not keep up
SHUTDOWN = "shutdown"
WORKER_UNHEALTHY = "worker_unhealthy"
GEOMETRY_MISMATCH = "geometry_mismatch"
FIRST_OPENER_RELEASE = "first_opener_release"
OPEN_FAILED = "open_failed"

WAIT_SLICE_MS = 100          # producer is re-checked at least this often while capturing
STALL_PERIODS = 3
BACKOFF_MIN_S, BACKOFF_MAX_S = 0.25, 2.0


def _mono():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def _real():
    return time.time_ns()


class Chunk:
    __slots__ = ("generation", "first_sample", "frames", "data", "anchor")

    def __init__(self, generation, first_sample, frames, data, anchor):
        self.generation, self.first_sample, self.frames, self.data, self.anchor = (
            generation, first_sample, frames, data, anchor)


class GenerationEnd:
    """Sentinel placed on the PCM queue after a generation's last chunk."""
    __slots__ = ("generation", "frames", "reason", "detail")

    def __init__(self, generation, frames, reason, detail):
        self.generation, self.frames, self.reason, self.detail = generation, frames, reason, detail


class CaptureThread(threading.Thread):
    """Runs the state machine. Emits events through `emit(kind, **fields)`
    (must be cheap and non-blocking) and audio through `pcm_queue` (bounded).

    `pcm_factory(device, fmt, rate, channels, period, buffer)` and
    `observe(source)` are injectable for deterministic tests; production uses
    alsa.CapturePCM and source.observe."""

    def __init__(self, source, pcm_queue, emit, *, pcm_factory=None, observe=None, stop_event=None,
                 admit=None, terminal=None, mono=_mono, real=_real, sleep=time.sleep, name="aircheck-capture"):
        super().__init__(name=name, daemon=True)
        self.source = source
        self.q = pcm_queue
        self.emit = emit
        self.terminal = terminal or self._put_end
        self.pcm_factory = pcm_factory or (lambda *a: alsa.CapturePCM(*a, nonblock=True))
        self.observe = observe or src.observe
        # admit() -> (ok, reason): storage / configuration admission checked before every open
        self.admit = admit or (lambda: (True, None))
        self._end_request = None
        self._end_lock = threading.Lock()
        self.stop_event = stop_event or threading.Event()
        self.mono, self.real, self.sleep = mono, real, sleep
        self.rate = source.station_rate
        self.period_ms = CAPTURE_PERIOD_MS(self.rate)
        self.capture_ready = False          # published only after VERIFY; cleared before release
        self.generation = None
        self._last_gen_end = None           # (generation, mono_ns of last anchor, sample_index)
        self.progress_ns = self.mono()
        self.stop_reason = SHUTDOWN
        self.pcm_release = ("no_handle", None, None)

    # ------------------------------------------------------------ helpers
    def _backoff(self, attempt):
        d = min(BACKOFF_MAX_S, BACKOFF_MIN_S * (2 ** min(attempt, 4)))
        # deterministic jitter derived from the attempt (no random module state)
        d *= 1.0 + ((attempt * 37) % 10) / 100.0
        self.stop_event.wait(d)

    def stop(self, reason=SHUTDOWN):
        self.stop_reason = reason
        self.stop_event.set()

    def _close(self, pcm):
        # Only the capture thread calls libasound. Publish success only after
        # snd_pcm_close returns. A blocked open or close remains unverified.
        try:
            closed_ns = pcm.close()
        except Exception as exc:
            self.pcm_release = ("failed", self.mono(), str(exc))
            raise
        self.pcm_release = ("closed", closed_ns, None)
        return closed_ns

    def request_end(self, reason, *, generation, **detail):
        """Ask the capture thread to end this specific generation."""
        with self._end_lock:
            if generation is not None and generation == self.generation and self._end_request is None:
                self._end_request = (reason, dict(detail, requested_mono_ns=self.mono()))
                return True
        return False

    # ------------------------------------------------------------ main loop
    def run(self):
        attempt = 0
        while not self.stop_event.is_set():
            self.progress_ns = self.mono()
            ok, why = self.admit()
            if not ok:
                self.emit("admission_wait", reason=why, attempt=attempt)
                attempt += 1
                self._backoff(attempt)
                continue
            snap = self.observe(self.source)
            verdict = src.pre_open_verdict(self.source, snap)
            if verdict != src.READY:
                self.emit("readiness_wait", verdict=verdict, producer=src.producer_params(snap["producer"]),
                          attempt=attempt)
                attempt += 1
                self._backoff(attempt)
                continue
            if self.stop_event.is_set():
                break
            pcm = self._open(snap)
            if pcm is None:
                attempt += 1
                self._backoff(attempt)
                continue
            admitted, why = self.admit()
            if not admitted or self.stop_event.is_set():
                self._close(pcm)
                self.emit("admission_wait", reason=why or SHUTDOWN, attempt=attempt)
                continue
            attempt = 0
            try:
                self._capture(pcm, snap["producer"])
            finally:
                self.capture_ready = False
                if self.pcm_release[0] == "open":
                    self._close(pcm)
        self.emit("capture_thread_exit")

    def _open(self, snap):
        s = self.source
        self.pcm_release = ("opening", None, None)
        try:
            pcm = self.pcm_factory(s.pcm, src.CAPTURE_FORMAT, s.station_rate, src.CHANNELS,
                                   src.CAPTURE_PERIOD, src.CAPTURE_BUFFER)
        except alsa.AlsaError as e:
            self.pcm_release = ("open_failed", None, str(e))
            self.emit("open_failed", reason=OPEN_FAILED, error=str(e), errno=e.errno)
            return None
        self.pcm_release = ("open", None, None)
        refusal = None
        try:
            if not pcm.geometry_matches:
                refusal = dict(reason=GEOMETRY_MISMATCH, requested=pcm.requested, granted=pcm.granted)
            else:
                after = self.observe(s)
                verdict = src.post_open_verdict(s, after, snap["producer"])
                if verdict != src.READY:
                    refusal = dict(reason=FIRST_OPENER_RELEASE, verdict=verdict,
                                   slave=after["slave"], producer=src.producer_params(after["producer"]))
        except BaseException:
            self._close(pcm)
            raise
        if refusal is None:
            return pcm
        released = self._close(pcm)
        self.emit("open_refused", **refusal, held_ms=round((released - pcm.opened_ns) / 1e6, 3))
        return None

    def _capture(self, pcm, producer_before):
        gen = str(uuid.uuid4())
        with self._end_lock:
            self._end_request = None
            self.generation = gen
        frames_total = 0
        last_frames_ns = self.mono()
        stall_ns = STALL_PERIODS * self.period_ms * 1_000_000
        start_mono, start_real = self.mono(), self.real()
        clock_offset = start_real - start_mono
        prev = self._last_gen_end
        self.emit("generation_start", generation=gen, granted=pcm.granted, producer=src.producer_params(
            producer_before), opened_mono_ns=pcm.opened_ns, start_mono_ns=start_mono, start_realtime_ns=start_real,
            gap_from=None if prev is None else {"generation": prev[0], "last_anchor_mono_ns": prev[1],
                                                "estimated_gap_frames": round((start_mono - prev[1]) * self.rate
                                                                              / 1e9),
                                                "exactness": "estimated"})
        try:
            pcm.start()
        except alsa.AlsaError as exc:
            if exc.errno != errno.EBADFD:
                raise
        self.capture_ready = True
        reason, detail = SHUTDOWN, {}
        last_anchor = (start_mono, 0)
        while True:
            self.progress_ns = self.mono()
            if self.stop_event.is_set():
                reason = self.stop_reason
                break
            if self._end_request is not None:
                with self._end_lock:
                    reason, detail = self._end_request
                    self._end_request = None
                detail = dict(detail, detected_mono_ns=detail.get("requested_mono_ns"))
                break
            try:
                ready = pcm.wait(WAIT_SLICE_MS)
                data, n = pcm.read_into(src.CAPTURE_PERIOD) if ready else (b"", 0)
            except alsa.AlsaError as e:
                if e.errno == errno.EPIPE:
                    reason, detail = CAPTURE_OVERRUN, {"error": str(e), "detected_mono_ns": self.mono()}
                elif e.errno == errno.EAGAIN:
                    data, n = b"", 0
                    reason = None
                else:
                    reason, detail = CAPTURE_DEVICE_LOST, {"error": str(e), "errno": e.errno,
                                                          "detected_mono_ns": self.mono()}
                if reason is not None:
                    break
            now = self.mono()
            if n:
                try:
                    st = pcm.status()
                except alsa.AlsaError as e:
                    reason, detail = CAPTURE_DEVICE_LOST, {"error": str(e), "errno": e.errno,
                                                          "detected_mono_ns": self.mono()}
                    break
                read_realtime, observed_mono = self.real(), self.mono()
                offset = read_realtime - observed_mono
                if abs(offset - clock_offset) > 1_000_000_000:
                    self.emit("clock_step", generation=gen, wall_mono_delta_ns=offset - clock_offset,
                              at_mono_ns=observed_mono, at_realtime_ns=read_realtime)
                    clock_offset = offset
                htstamp = st["htstamp_ns"]
                if not htstamp or not 0 <= observed_mono - htstamp <= int(self.period_ms * 2_000_000):
                    htstamp = None
                anchor = {"sample": frames_total + n + st["avail"], "htstamp_ns": htstamp,
                          "read_return_ns": now, "realtime_ns": read_realtime, "avail": st["avail"],
                          "delay": st["delay"]}
                chunk = Chunk(gen, frames_total, n, data, anchor)
                try:
                    self.q.put_nowait(chunk)
                except queue.Full:
                    reason, detail = QUEUE_OVERFLOW, {"dropped_chunk_first_sample": frames_total,
                                                      "detected_mono_ns": self.mono(),
                                                      "dropped_frames": n, "exactness": "exact"}
                    break
                frames_total += n
                last_frames_ns = now
                last_anchor = (st["htstamp_ns"] or now, anchor["sample"])
            # producer check after every read AND on every wait slice
            snap = self.observe(self.source)
            v = src.ongoing_verdict(self.source, snap["producer"], producer_before)
            if v != src.READY:
                reason = SOURCE_LOST if v in (src.SOURCE_NOT_READY, src.SOURCE_UNREADABLE) else SOURCE_INCOMPATIBLE
                # The read just before this observation may include frames delivered
                # after the producer stopped: they are kept (they may be valid audio)
                # but labelled, never counted as confirmed program audio.
                detail = {"verdict": v, "producer": src.producer_params(snap["producer"]),
                          "previous_producer": src.producer_params(producer_before),
                          "detected_mono_ns": self.mono(),
                          "tail_uncertain_frames": n, "tail_exactness": "uncertain" if n else "exact"}
                break
            if not n and now - last_frames_ns > stall_ns:
                reason, detail = CAPTURE_STALLED, {"no_frames_ms": round((now - last_frames_ns) / 1e6, 1),
                                                   "detected_mono_ns": self.mono(),
                                                   "exactness": "unknown"}
                break
        # release immediately (no hold), then fence the generation
        self.capture_ready = False
        released = self._close(pcm)
        self._last_gen_end = (gen, last_anchor[0], frames_total)
        detail = dict(detail, released_mono_ns=released, released_realtime_ns=self.real(),
                      release_latency_ms=(round((released - detail["detected_mono_ns"]) / 1e6, 3)
                                          if "detected_mono_ns" in detail else None))
        end = GenerationEnd(gen, frames_total, reason, detail)
        with self._end_lock:
            self.generation = None
        self.terminal(end)
        self.emit("generation_end", generation=gen, frames=frames_total, reason=reason, **detail)

    def _put_end(self, end):
        """The end sentinel must reach the consumer even when the queue is full
        (overflow case): block briefly, never indefinitely."""
        deadline = self.mono() + 5_000_000_000
        while True:
            try:
                self.q.put(end, timeout=0.2)
                return
            except queue.Full:
                if self.mono() > deadline:
                    self.emit("generation_end_undelivered", generation=end.generation)
                    return


def CAPTURE_PERIOD_MS(rate):
    return src.CAPTURE_PERIOD * 1000.0 / rate
