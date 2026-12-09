"""Manual command authority and frame handoff, independent of legacy Aircheck."""

from collections import OrderedDict, deque
from dataclasses import asdict, dataclass, replace
import errno
import logging
import threading
import time
from uuid import UUID, uuid4

from django.db import DatabaseError, InterfaceError, close_old_connections

from aircheck.manual import capture, dependencies, encoder, protocol, restart, storage
from aircheck.manual.authority import CommandConflict, DURATION_LIMIT, MIN_REMAINDER_NS, NORMAL_END_REASONS
from aircheck.manual.config import (Config, ContinuationPolicy, FRAME_BYTES, HOLD_BACK_SECONDS, MAX_HANDLE_SECONDS,
                                    MAX_PLACEMENT_AGE_SECONDS, MAX_STOP_LEAD_SECONDS, Preset, RING_SECONDS,
                                    STARTUP_BUFFER_SECONDS, limit_seconds)
from aircheck.manual.pcm import Anchor, Boundary, NS_PER_SECOND, PlacementError, Ring, utc_at

CAPTURE_CLOSE_WAIT = 0.750
WORKER_STALL = 7
logger = logging.getLogger(__name__)


RECEIPTS = 128


def boot_identity():
    with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as file:
        return file.read().strip()


@dataclass(frozen=True)
class Request:
    """What one Start asked for beyond the recording configuration."""

    opened_by: str = "local-service-account"
    placed: bool = False            # first sample chosen by a requested instant
    hold_back_seconds: int = 0
    name_prefix: str | None = None


@dataclass(frozen=True)
class CapturedProgress:
    """The live leg's accepted interval, dated by the recorder's sample clock."""

    first_utc_ns: int
    through_utc_ns: int
    next_sample: int
    closing_samples: dict


def outcome(boundary, early_or_late, other=None):
    """How a requested instant was honoured. ``None`` for an arrival placement."""
    if boundary is None or boundary.requested_utc_ns is None:
        return None
    if boundary.pending:
        return "unconfirmed"
    if boundary.clock_stepped:
        return "clock_stepped"
    return early_or_late or other or "placed"


class Session:
    """One encoder's accepted sample range, held as one queue of native PCM.

    ``first_sample <= released <= next_sample``: frames before ``released`` were
    taken by the encoder; the rest are queued, and may still be cut. Replayed ring
    audio ends at ``replay_end``; only later frames count against the live bound.
    """

    def __init__(self, recorder, cmd, recording_id, stage, arrival, config, plan, boundary, *, continuation=None,
                 request=None, span=None):
        request = request or Request()
        span = span or {"limit_seconds": limit_seconds(config.max_duration_minutes), "offset_ns": 0}
        self.lock = recorder.lock
        self.recording_id = recording_id
        self.root_id = str(continuation.pk) if continuation else recording_id
        self.predecessor_id = str(continuation.current_leg_id) if continuation else None
        self.ordinal = continuation.interruption["ordinal"] + 1 if continuation else 0
        self.gap = continuation.interruption if continuation else None
        self.stage = stage
        self.plan = plan
        self.config = config
        self.generation = recorder.ring.generation
        self.source = recorder.generation
        self.boot_id = recorder.boot_id
        self.clock = recorder.authority.clock
        self.opened_by = request.opened_by
        self.name_prefix = request.name_prefix
        self.parameters = arrival.get("parameters")
        self.restart_admission_clock = None
        self.start_command = cmd
        self.stop_command = None
        self.start_request = arrival
        self.stop_request = None
        self.accepted_ns = time.monotonic_ns()
        self.start_boundary = boundary
        self.start_sample = boundary.sample
        self.start_anchor = boundary.anchor
        self.stop_anchor = None
        self.stop_boundary = None
        self.delivered = recorder.ring.end
        self.first_sample = max(recorder.ring.earliest, self.start_sample - config.rate * config.pre_roll)
        _, replay = recorder.ring.snapshot(max(0, self.delivered - self.first_sample))
        self.blocks = deque(replay)
        self.released = self.first_sample
        self.next_sample = self.replay_end = max(self.first_sample, self.delivered)
        self.hold_back = request.hold_back_seconds
        self.hold_frames = config.rate * self.hold_back
        self.high_water = 0
        self.limit = config.rate * STARTUP_BUFFER_SECONDS + self.hold_frames
        # A long replay delays live audio. Allow a bounded extra backlog until the
        # encoder has caught up; manual pre-roll keeps the ordinary bound.
        replayed = self.replay_end - self.first_sample
        self.catch_up_frames = (replayed // 4 if request.placed and replayed > config.rate * MAX_HANDLE_SECONDS
                                else 0)
        # Capture-time evidence for the samples still able to become the end.
        self.period = recorder.period()
        self.anchors = deque(recorder.ring.anchors)
        self.trim_anchors()
        self.stop_sample = self.stop_target = self.stop_end = self.stop_handle = None
        self.first_output_ns = None
        self.intent_active = True
        self.continuation_eligible = False
        self.end_reason = self.aborted = self.ended_clock = None
        self.end_detail = {}
        self.eof = False
        self.process = None
        self.progress = time.monotonic()
        self.state = "starting"
        self.thread = None
        self._place_span(recorder.ring.anchor_near(self.first_sample), arrival, span)
        if self.limit_sample is not None and self.next_sample >= self.limit_sample:
            self.truncate(self.limit_sample)
            self.enforce_limit()

    def _place_span(self, anchor, arrival, span):
        """Record when this leg's first sample was heard, and where its limit falls.

        A continuation (``span`` carries the earlier leg's evidence) is charged up to
        this first sample, including all the time spent preparing it. Across a reboot
        that charge rests on the sample's UTC. If the wall clock stepped since the
        sample was captured (time synchronization correcting the RTC), the later of
        the two datings is charged: a step costs remaining time, never adds it, and
        no longer refuses the leg (r0155).
        """
        rate = self.config.rate
        continuing = "previous" in span
        if anchor:
            mono_ns = anchor.mono_of(self.first_sample, rate)
            utc_ns = mono_ns + anchor.offset_ns
        else:
            # Without capture evidence a continuation is dated now, never at its earlier admission.
            now = span["now"] if continuing else arrival
            age = (self.delivered - self.first_sample) * NS_PER_SECOND // rate
            mono_ns, utc_ns = now["mono_ns"] - age, now["utc_ns"] - age
        self.first_sample_utc_ns, self.first_sample_utc = self.utc_at(self.first_sample)
        origin = {"boot_id": self.boot_id, "mono_ns": mono_ns, "utc_ns": utc_ns}
        limit = span["limit_seconds"]
        earlier = ((span.get("previous") or {}).get("origin") or {}) if continuing else {}
        if limit is not None and earlier and earlier.get("boot_id") != self.boot_id:
            now = span["now"]
            datings = (utc_ns, mono_ns + now["utc_ns"] - now["mono_ns"], self.first_sample_utc_ns)
            origin["utc_ns"] = max(utc for utc in datings if utc is not None)
        offset = (restart.consumed_ns(limit, span["previous"], span["witness"], origin) if continuing
                  else span["offset_ns"]) or 0
        established = span.get("established") if continuing and limit is not None else None
        if established:
            # Never less than was already charged before staging, carried forward monotonically.
            offset = max(offset, established["offset_ns"] + mono_ns - established["mono_ns"])
        rollover = (arrival.get("parameters") or {}).get("rollover")
        if rollover is not None and limit is not None and not continuing:
            # Charge the remaining occurrence window to this root's existing
            # sample limit. A clamped or later Start can only reduce that window.
            start_utc_ns = max(rollover["cut_utc_ns"], utc_ns, self.first_sample_utc_ns or utc_ns)
            remaining = max(0, rollover["deadline_utc_ns"] - start_utc_ns)
            offset = max(offset, limit * NS_PER_SECOND - remaining)
        self.use_span({"limit_seconds": limit, "offset_ns": offset, "origin": origin})

    def use_span(self, span):
        """Set the span and the sample limit it gives this leg."""
        limit = span["limit_seconds"]
        self.span = span
        self.limit_sample = (None if limit is None else self.first_sample
                             + max(0, limit * NS_PER_SECOND - span["offset_ns"]) * self.config.rate // NS_PER_SECOND)

    def utc_at(self, sample):
        return utc_at(self.anchors, sample, self.config.rate, self.period, capture.STALL_PERIODS)

    def trim_anchors(self):
        """Keep every observation of the newest position at or before the audio already released."""
        floor = None
        for anchor in self.anchors:
            if anchor.sample > self.released:
                break
            floor = anchor.sample
        while floor is not None and self.anchors[0].sample < floor:
            self.anchors.popleft()

    def spent(self):
        """Whether the span is too far gone for this leg to record anything."""
        limit = self.span["limit_seconds"]
        return limit is not None and limit * NS_PER_SECOND - self.span["offset_ns"] < MIN_REMAINDER_NS

    @property
    def queued_frames(self):
        return max(0, self.next_sample - max(self.released, self.replay_end))

    def truncate(self, end):
        """Drop queued frames at and after ``end``. The caller keeps end >= released."""
        while self.next_sample > end and self.blocks:
            tail = self.blocks.pop()
            frames = len(tail) // FRAME_BYTES
            excess = self.next_sample - end
            if frames > excess:
                self.blocks.append(tail[:-excess * FRAME_BYTES])
                frames = excess
            self.next_sample -= frames
        self.next_sample = min(self.next_sample, end)
        self.replay_end = min(self.replay_end, self.next_sample)

    def stop(self, command, arrival, boundary, post_roll=None):
        self.stop_command, self.stop_request = command, arrival
        self.stop_boundary = boundary
        self.stop_sample, self.stop_anchor = boundary.sample, boundary.anchor
        self.intent_active = self.continuation_eligible = False
        self.state = "post_roll"
        if self.stop_sample is None:
            self.end("capture_placement_unverified")
        else:
            handle = (self.config.post_roll if post_roll is None else post_roll) * self.config.rate
            self.stop_handle = handle
            requested = boundary.sample if boundary.requested_sample is None else boundary.requested_sample
            self.stop_end = requested + handle
            # Audio already taken by the encoder cannot be cut; that excess is reported.
            self.stop_target = max(self.stop_sample + handle, self.released)
            self.truncate(self.stop_target)
            self.finish_stop()
            self.enforce_limit()

    def finish_stop(self):
        if (self.stop_boundary is not None and self.next_sample == self.stop_target and not self.start_boundary.pending
                and not self.stop_boundary.pending):
            self.end("operator_stop")

    def enforce_limit(self):
        if not self.eof and self.limit_sample is not None and self.next_sample >= self.limit_sample:
            self.end(DURATION_LIMIT)

    def expire_placement(self, now):
        for name, boundary in (("start", self.start_boundary), ("stop", self.stop_boundary)):
            if boundary and boundary.pending and now >= boundary.deadline_ns:
                self.end("capture_placement_timeout", detail={"command": name})
                return True
        return False

    def offer(self, chunk):
        if self.eof or self.aborted:
            return
        if self.expire_placement(time.monotonic_ns()):
            return
        if chunk.first_sample != self.delivered:
            self.fail_input("capture_sequence_gap")
            return
        self.delivered += chunk.frames
        witness = Anchor.read(chunk.anchor)
        if witness and (not self.anchors or witness.mono_ns > self.anchors[-1].mono_ns):
            self.anchors.append(witness)
            self.trim_anchors()
        for name, boundary in (("start", self.start_boundary), ("stop", self.stop_boundary)):
            if boundary and not boundary.confirm(self.delivered, chunk.anchor):
                self.end("capture_placement_unverified", detail={"command": name})
                return
        if self.catch_up_frames and self.released >= self.replay_end and self.queued_frames <= self.limit:
            self.catch_up_frames = 0
        end = self.delivered
        for bound in (self.stop_target, self.limit_sample):
            if bound is not None:
                end = min(end, bound)
        frames = max(0, end - self.next_sample)
        if frames + self.queued_frames > self.limit + self.catch_up_frames:
            self.fail_input("capture_queue_overflow")
            return
        if frames:
            offset = (self.next_sample - chunk.first_sample) * FRAME_BYTES
            self.blocks.append(chunk.data[offset:offset + frames * FRAME_BYTES])
            self.next_sample += frames
            self.high_water = max(self.high_water, self.queued_frames)
        self.finish_stop()
        self.enforce_limit()

    def end(self, reason, *, unexpected=False, detail=None):
        if self.eof:
            return
        self.continuation_eligible = unexpected and self.intent_active
        self.intent_active = False
        self.eof = True
        self.end_reason = reason
        self.end_detail = detail or {}
        self.ended_clock = {"mono_ns": time.monotonic_ns(), "utc_ns": time.time_ns()}
        self.state = "draining"

    def fail_input(self, reason, *, eligible=False):
        self.aborted = self.aborted or reason
        if not self.eof:
            self.end(reason, unexpected=eligible)

    def input_block(self):
        with self.lock:
            if not self.eof:
                self.expire_placement(time.monotonic_ns())
            # Hold-back withholds recent frames; a closed input releases them all.
            ready = self.next_sample if self.eof else min(self.next_sample, self.delivered - self.hold_frames)
            if self.blocks and self.released < ready:
                data = self.blocks.popleft()
                frames = len(data) // FRAME_BYTES
                if frames > ready - self.released:
                    frames = ready - self.released
                    self.blocks.appendleft(data[frames * FRAME_BYTES:])
                    data = data[:frames * FRAME_BYTES]
                self.released += frames
                return data, False
            return None, self.eof

    def first_packet(self):
        with self.lock:
            self.first_output_ns = time.monotonic_ns()
            if self.state == "starting":
                self.state = "recording"

    def kill_child(self):
        with self.lock:
            self.fail_input("encoder_shutdown")
            child = self.process
        if child is not None and child.poll() is None:
            child.kill()

    def manifest(self):
        stage_stat = self.stage.identity()
        self.restart_admission_clock = self.clock()
        return {"restart_contract": 1, "restart_admission_clock": self.restart_admission_clock,"schema": 2, "namespace": "manual-aircheck", "recording_id": self.recording_id,
                "root_id": self.root_id, "predecessor_id": self.predecessor_id, "continuation_index": self.ordinal,
                "interruption_before": self.gap, "stage": stage_stat,
                "start_command_id": self.start_command, "start_request": self.start_request,
                "start_accepted_mono_ns": self.accepted_ns, "boot_id": self.boot_id,
                "capture_generation": self.generation, "source": self.source,
                "configuration": dict(asdict(self.config), preset=self.config.preset.value),
                "encoder": self.plan.identity(), "source_file": self.stage.name,
                "first_sample": self.first_sample, "start_sample": self.start_sample,
                "start_anchor": self.start_anchor,
                "placement": self.start_boundary.evidence()["method"],
                "start_placement_deadline_ns": self.start_boundary.deadline_ns,
                "start_boundary": self.start_boundary.evidence(), "first_sample_utc_ns": self.first_sample_utc_ns,
                "span": self.span, "hold_back_seconds": self.hold_back, "name_prefix": self.name_prefix}

    def accounting(self):
        """Requested against actual boundaries, in frames of this capture generation."""
        rate, end = self.config.rate, self.next_sample
        pre_roll = max(0, min(end, self.start_sample) - self.first_sample)
        post_roll = 0
        if self.stop_sample is not None:
            # Audio an overrun could not remove is reported separately, not as a handle.
            handled = end if self.stop_end is None else min(end, self.stop_sample + self.stop_handle)
            post_roll = max(0, handled - self.stop_sample)
        requested = self.start_boundary.requested_sample
        late = max(0, self.start_sample - requested) if requested is not None else 0
        overrun = max(0, end - self.stop_end) if self.stop_end is not None else 0
        short = max(0, self.stop_end - end) if self.stop_end is not None else 0
        span = self.span
        end_utc_ns, end_utc = self.utc_at(end)
        return {"first_sample_utc_ns": self.first_sample_utc_ns, "first_sample_utc": self.first_sample_utc,
                "end_sample_utc_ns": end_utc_ns, "end_sample_utc": end_utc,
                "pre_roll_frames": pre_roll, "post_roll_frames": post_roll,
                "handle_shortfall_frames": max(0, self.config.pre_roll * rate - pre_roll),
                "start_shortfall_frames": late, "stop_overrun_frames": overrun, "stop_shortfall_frames": short,
                "start_outcome": outcome(self.start_boundary, late and "shortfall"),
                "stop_outcome": outcome(self.stop_boundary, overrun and "overrun", short and "shortfall"),
                "hold_back_seconds": self.hold_back,
                "limit": {"seconds": span["limit_seconds"], "span_offset_ns": span["offset_ns"],
                          "span_end_ns": span["offset_ns"] + (end - self.first_sample) * NS_PER_SECOND // rate,
                          "reached": self.end_reason == DURATION_LIMIT},
                "ended_clock": self.ended_clock}


class Recorder:
    """State lock protects only bounded in-memory work. Disk never holds it."""

    def __init__(self, config, source_identity, stage, authority, *, prepare=encoder.prepare, pump=encoder.Pump):
        self.lock = threading.Lock()
        self.commands = threading.Lock()
        self.boot_id = authority.boot_id
        self.rate = config.rate
        self.source_identity = source_identity
        self.stage = stage
        self.verifier, self.pump = dependencies.Verifier(prepare), pump
        self.capture = None
        self.active = self.last = self.generation = self.anchor = None
        self.generation_id = None
        self.authority = authority
        self.authority_issue = None
        self.witness_issue = None
        self.receipts = OrderedDict()
        self.ring = Ring(config.rate * RING_SECONDS)
        self.admission_fenced = False
        self.fault = None
        self.capture_status = "source_not_ready"
        self.storage_issue = None
        self.reserve_ok = None
        self.configuration_issue = None
        self.continuation_policy = ContinuationPolicy()
        # Release B: decides whether an interrupted scheduled recording may continue
        # (None: yes; "wait": undecided; else the refusal reason). Without a
        # coordinator a scheduled recording waits out its continuation window.
        self.continuation_gate = None
        self.coordinator = None
        self.configure(config)

    def configure(self, config, *, durable_disable=True, resolved=None):
        """Apply settings for the next recording.

        A supervised caller passes ``resolved`` from ``verifier.resolve`` so that
        no dependency check runs here. Without it the check is synchronous, which
        is only appropriate before worker supervision starts.
        """
        if config.rate != self.rate:
            raise ValueError("station rate changes require capture reinitialization")
        with self.commands:
            plan, unavailable = resolved or self.verifier.check_now(config)
            if not config.enabled and durable_disable:
                self.persist_cancellation("disabled")
            with self.lock:
                self.config, self.plan, self.unavailable = config, plan, unavailable
                self.ring.resize(self.rate * RING_SECONDS)
                if not config.enabled:
                    self.ring.reset()
                    self.cancel_locked("disabled")
            if not config.enabled and self.capture:
                self.capture.request_end("disabled", generation=self.capture.generation)

    def set_configuration_issue(self, issue):
        with self.lock:
            self.configuration_issue = issue

    def apply_durable_disable(self, root_id):
        with self.commands, self.lock:
            session = self.active
            if session and session.root_id == root_id:
                session.continuation_eligible = False
                session.end("disabled")
            if self.authority.incumbent and self.authority.incumbent[0] == root_id:
                self.authority.incumbent = None

    def admit_capture(self):
        with self.lock:
            okay = self.config.enabled and not self.admission_fenced
        return okay, None if okay else "manual_admission_closed"

    # CaptureThread invokes these callbacks. They perform no external I/O.
    def capture_event(self, kind, **info):
        with self.lock:
            if kind == "generation_start":
                self.ring.reset()
                self.generation_id = info["generation"]
                self.generation = {"station": self.source_identity, **info}
                self.capture_status = "awaiting_first_pcm"
            elif kind in ("readiness_wait", "open_failed", "open_refused", "admission_wait"):
                self.capture_status = info.get("reason") or info.get("verdict") or kind

    def put_nowait(self, chunk):
        with self.lock:
            if chunk.generation != self.generation_id or not self.config.enabled or self.admission_fenced:
                return
            try:
                self.ring.append(chunk.generation, chunk.first_sample, chunk.frames, chunk.data, chunk.anchor)
            except ValueError:
                self.ring.reset()
                self.capture_status = "invalid_capture_pcm"
                if self.active:
                    self.active.fail_input("invalid_capture_pcm")
            else:
                self.anchor = chunk.anchor
                self.capture_status = "ready"
                if self.active and self.active.generation == chunk.generation:
                    self.active.offer(chunk)
                return
        if self.capture:
            self.capture.request_end("invalid_capture_pcm", generation=chunk.generation)

    def end_capture(self, end):
        with self.lock:
            if self.generation_id == end.generation:
                self.ring.reset()
                self.generation = self.generation_id = self.anchor = None
                self.capture_status = end.reason
            if self.active and self.active.generation == end.generation:
                self.active.end(end.reason, unexpected=end.reason in (
                    capture.SOURCE_LOST, capture.SOURCE_INCOMPATIBLE, capture.CAPTURE_STALLED,
                    capture.CAPTURE_OVERRUN, capture.CAPTURE_DEVICE_LOST), detail=end.detail)

    def capture_ready_locked(self):
        return (self.config.enabled and self.ring.generation is not None
                and not self.admission_fenced and self.storage_issue is None
                and (self.capture is None or self.capture.capture_ready and self.capture.generation == self.ring.generation))

    def ready_locked(self):
        return self.plan is not None and self.configuration_issue is None and self.capture_ready_locked()

    def boundary(self, arrival, *, minimum=0, continuation=False):
        requested = arrival["mono_ns"]
        if continuation:
            return Boundary(self.ring.end, self.anchor, requested, self.rate)
        period = (self.generation or {}).get("granted", {}).get("period", 0)
        return Boundary.select(self.ring.end, self.anchor, requested, self.rate, period, capture.STALL_PERIODS,
                               minimum=minimum)

    def period(self):
        return (self.generation or {}).get("granted", {}).get("period", 0)

    def place(self, at_utc_ns, arrival, *, minimum, lead_seconds):
        """Place a requested instant, or say why the evidence cannot. Lock held.

        The request is judged against the command's arrival; whether the capture
        evidence is still current is judged against the clock now, because reading
        authority or preparing storage may have taken a while since.
        """
        observed = {"mono_ns": time.monotonic_ns(), "utc_ns": time.time_ns()}
        lead = at_utc_ns - arrival["utc_ns"]
        if lead > lead_seconds * NS_PER_SECOND or -lead > MAX_PLACEMENT_AGE_SECONDS * NS_PER_SECOND:
            return None, "placement_timestamp_out_of_range"
        period = self.period()
        try:
            location = self.ring.locate(at_utc_ns, observed, self.rate, period, capture.STALL_PERIODS)
        except PlacementError as exc:
            return None, str(exc)
        sample = max(location.sample, minimum)
        # A pending projection is confirmed against the instant of the placed sample.
        mono_ns = (at_utc_ns - location.anchor.offset_ns if sample == location.sample
                   else location.anchor.mono_of(sample, self.rate))
        boundary = Boundary(sample, location.anchor.evidence(), mono_ns, self.rate, period,
                            requested_utc_ns=at_utc_ns, requested_sample=location.sample,
                            extrapolated=location.extrapolated, clock_steps=location.clock_steps,
                            offset_ns=location.anchor.offset_ns)
        if sample > self.ring.end:
            horizon = capture.STALL_PERIODS * period * NS_PER_SECOND // self.rate
            boundary.deadline_ns = max(mono_ns, observed["mono_ns"]) + horizon
        return boundary, None

    def start_boundary(self, arrival, *, continuation=False):
        """The Start boundary for a command: at arrival, or at its requested instant. Lock held."""
        parameters = arrival.get("parameters") or {}
        if parameters.get("generation") not in (None, self.ring.generation):
            return None, "capture_generation_changed"
        if "at_utc_ns" not in parameters:
            boundary = self.boundary(arrival, continuation=continuation)
            return (boundary, None) if boundary.sample is not None else (None, "capture_placement_unverified")
        boundary, reason = self.place(parameters["at_utc_ns"], arrival, minimum=self.ring.earliest,
                                      lead_seconds=MAX_STOP_LEAD_SECONDS)
        if boundary and boundary.sample - self.ring.end > boundary.period * capture.STALL_PERIODS:
            return None, "placement_start_in_future"
        return boundary, reason

    def probe_start(self, at_utc_ns):
        """Read-only: could a Start still be placed at this instant, and for how much longer?"""
        arrival = {"mono_ns": time.monotonic_ns(), "utc_ns": time.time_ns(), "parameters": {"at_utc_ns": at_utc_ns}}
        with self.lock:
            if not self.capture_ready_locked():
                return {"placeable": False, "reason": self.capture_status}
            boundary, reason = self.start_boundary(arrival)
            if boundary is None:
                return {"placeable": False, "reason": reason}
            held = self.ring.end - boundary.requested_sample
            return {"placeable": True, "capture_generation": self.ring.generation,
                    "shortfall_frames": boundary.sample - boundary.requested_sample,
                    "extrapolated": boundary.extrapolated,
                    "retention_margin_seconds": max(0.0, (self.ring.capacity - held) / self.rate)}

    def protect_cancellation(self, reason, *, target=None, evidence=None):
        with self.lock:
            session = self.active
            fallback = (session.root_id, session.recording_id) if session else None
        try:
            return self.authority.witness_cancellation(reason, target=target, evidence=evidence, fallback=fallback)
        except OSError as exc:
            with self.lock:
                self.witness_issue = str(exc)
            return False

    def witness_attempt(self, session):
        """Withhold continuation of a Start whose commit outcome is unknown.

        The transaction may have committed with its acknowledgement lost, so the
        exact attempted identity is witnessed while it is still known. The cached
        incumbent cannot name it: it is assigned only after a confirmed commit.
        """
        try:
            self.authority.witness_attempt(session.root_id, session.recording_id)
        except OSError as exc:
            with self.lock:
                self.witness_issue = str(exc)

    def authority_fault(self, exc):
        with self.lock:
            self.authority_issue = str(exc)
            self.admission_fenced = True
        self.protect_cancellation("authority_uncertain")
        with self.lock:
            self.cancel_locked("authority_uncertain")

    def persist_cancellation(self, reason):
        self.protect_cancellation(reason)
        try:
            self.authority.cancel(reason)
        except DatabaseError as exc:
            self.authority_fault(exc)

    def command(self, command_id, kind, target=None, *, actor="local-service-account", placement=None, scope=None):
        """Run one manual or scheduler command, at most once per command ID.

        Corrections D7: ``scope`` is the signed control scope of a user command under the current command
        contract ("own" or "override"); the control socket always supplies it for a user (protocol.
        authenticate refuses a user command without it). In-process trusted callers may omit it."""
        arrival = {"mono_ns": time.monotonic_ns(), "utc_ns": time.time_ns()}
        command_id = str(UUID(command_id))
        if kind not in ("start", "stop", "cancel") or (kind != "start") != (target is not None):
            raise ValueError("manual command must be Start or a targeted Stop/Cancel")
        if not actor or len(actor) > 128:
            raise ValueError("invalid manual recording authority")
        scheduled = actor.startswith(protocol.SCHEDULER_PREFIX)
        if scheduled:
            parameters = protocol.validate_scheduler(kind, actor, placement)
        elif placement is not None:
            raise ValueError("only the scheduler authority may place a recording boundary")
        else:
            parameters = None
        if parameters:
            # Part of the receipt, so a replay with other parameters is a conflict.
            arrival["parameters"] = parameters
        control = None
        if scope is not None:
            if scheduled or scope not in protocol.USER_SCOPES or (kind == "start" and scope != "own"):
                raise ValueError(protocol.INCOMPATIBLE)
            # Part of the receipt too: the same command ID with another scope is a conflict, never a re-run.
            control = arrival["control"] = {"contract": protocol.COMMAND_CONTRACT, "scope": scope}
        if target is not None:
            target = str(UUID(target))
        with self.commands:
            existing = self.receipts.get(command_id)
            if existing is not None:
                if (kind, target, actor, parameters, control) != existing[:5]:
                    raise CommandConflict("command ID already carries a different manual command or authority")
                self.receipts.move_to_end(command_id)
                return existing[5].copy()
            try:
                response = self.authority.lookup(command_id, kind, target, actor, parameters,
                                                 **({"control": control} if control is not None else {}))
                if response is None:
                    if kind == "start":
                        response = self.start(command_id, arrival, actor)
                    elif control is not None:
                        response = self.controlled_stop(command_id, target, arrival, actor, kind)
                    else:
                        response = self.stop(command_id, target, arrival, actor, kind)
            except (DatabaseError, InterfaceError) as exc:
                if control is not None and kind != "start":
                    # Corrections D7: a user Stop/Cancel the authority could not decide has no effect at all:
                    # no operator witness, no cut and no service-wide fault raised on that user's behalf (an
                    # account must not be able to end another's recording by provoking database contention).
                    # The recorder's own autonomous authority-fault handling is unchanged.
                    return {"accepted": False, "uncertain": True, "command_id": command_id,
                            "reason": "manual_recording_authority_unavailable"}
                if target and (not scheduled or self.scheduled_session(target)):
                    self.protect_cancellation("operator_stop" if kind == "stop" else "operator_cancel", target=target,
                                              evidence={"command_id": command_id, "actor": actor, "requested": arrival})
                self.authority_fault(exc)
                return {"accepted": False, "uncertain": True, "command_id": command_id,
                        "reason": "manual_recording_authority_unavailable"}
            self.receipts[command_id] = (kind, target, actor, parameters, control, response.copy())
            if len(self.receipts) > RECEIPTS:
                self.receipts.popitem(last=False)
            return response.copy()

    def scheduled_session(self, target):
        with self.lock:
            session = self.active
            return bool(session and target in (session.recording_id, session.root_id)
                        and session.opened_by.startswith(protocol.SCHEDULER_PREFIX))

    def reserve_session(self, cmd, arrival, config, plan, continuation=None, request=None):
        request = request or Request()
        span = self.authority.continuation_span(continuation) if continuation else None
        with self.lock:
            if self.active:
                return None, "manual_recording_busy"
            if (not self.config.enabled or plan is None or self.admission_fenced
                    or self.configuration_issue or self.ring.generation is None):
                return None, self.authority_issue or self.configuration_issue or self.unavailable or self.fault or self.capture_status
            boundary, reason = self.start_boundary(arrival, continuation=continuation is not None)
            if boundary is None:
                return None, reason
            generation = self.ring.generation
        recording_id = str(uuid4())
        seconds = (config.pre_roll + config.post_roll + STARTUP_BUFFER_SECONDS + 1 + request.hold_back_seconds
                   + (RING_SECONDS if request.placed else 0))
        try:
            stage = self.stage.open_recording(recording_id, plan.extension, config.rate * FRAME_BYTES * seconds)
        except OSError as exc:
            with self.lock:
                self.storage_issue = str(exc)
            return None, str(exc)
        if continuation:
            span = dict(span, now=self.authority.clock())       # after staging, and before taking the lock
        with self.lock:
            self.storage_issue = None
            if self.capture_ready_locked() and self.ring.generation == generation:
                boundary, failure = self.start_boundary(arrival, continuation=continuation is not None)
                if boundary is not None:
                    session = Session(self, cmd, recording_id, stage, arrival, config, plan, boundary,
                                      continuation=continuation, request=request, span=span)
                    if continuation and session.spent():
                        failure = DURATION_LIMIT
                    elif (arrival.get("parameters") or {}).get("rollover") and (
                            session.limit_sample is None or session.limit_sample <= session.first_sample):
                        failure = DURATION_LIMIT
                    else:
                        session.thread = threading.Thread(target=self.record, args=(session,), name="manual-encoder",
                                                          daemon=True)
                        self.active = session
                        return session, None
            else:
                failure = "source_changed_before_start"
        self.discard_reservation(recording_id, stage)
        return None, failure

    def discard_reservation(self, recording_id, stage, notes=()):
        """Remove a reservation known never to have been committed; keep anything unexpected."""
        try:
            self.stage.discard(recording_id, stage, notes)
        except OSError as exc:
            logger.warning("Unused manual recording reservation %s was left in place: %s", recording_id, exc)

    def adopt_admitted(self, session, manifest):
        """Run under the span the commit admitted; staging records the same manifest first."""
        session.stage.note("start.json", manifest, replace=True)
        with self.lock:
            session.use_span(manifest["span"])
            if session.next_sample >= session.limit_sample:
                session.truncate(session.limit_sample)
                session.enforce_limit()

    def release_unstarted(self, session):
        session.stage.close()
        with self.lock:
            self.active = None

    def launch(self, session):
        try:
            session.thread.start()
        except RuntimeError as exc:
            self.release_unstarted(session)
            self.authority.source_closed(session.recording_id,
                                         {"state": "failed", "reason": "encoder_worker_unavailable", "error": str(exc)},
                                         None)

    def start(self, cmd, arrival, actor):
        parameters = arrival.get("parameters") or {}
        # Per-command handles apply to this recording only.
        config = replace(self.config, **{key: parameters[key] for key in ("pre_roll", "post_roll") if key in parameters})
        request = Request(opened_by=actor, placed="at_utc_ns" in parameters,
                          hold_back_seconds=HOLD_BACK_SECONDS if parameters.get("hold_back") else 0,
                          name_prefix=parameters.get("name"))
        session, failure = self.reserve_session(cmd, arrival, config, self.plan, request=request)
        if not session:
            return self.authority.refuse(cmd, "start", None, actor, arrival, failure)
        try:
            manifest = session.manifest()
            session.stage.note("start.json", manifest)
            response = self.authority.start(cmd, actor, arrival, manifest)
        except OSError as exc:
            self.release_unstarted(session)
            return self.authority.refuse(cmd, "start", None, actor, arrival, str(exc))
        except CommandConflict:
            self.release_unstarted(session)
            raise
        except Exception:
            self.witness_attempt(session)
            self.release_unstarted(session)
            raise
        if response.get("leg_id") == session.recording_id:
            with self.lock:
                fenced = self.admission_fenced
            if fenced:
                self.release_unstarted(session)
                self.authority.source_closed(session.recording_id, {"state": "failed", "reason": "admission_fenced"},
                                             None)
            else:
                self.launch(session)
        else:
            self.release_unstarted(session)
        return response

    def plan_stop(self, target, arrival):
        """Resolve a Stop's requested instant before anything is cancelled. Lock held."""
        parameters = arrival.get("parameters")
        session = self.active
        if (not parameters or not session or target not in (session.recording_id, session.root_id)
                or not session.intent_active):
            return None, None
        if parameters.get("generation") not in (None, session.generation):
            return None, "capture_generation_changed"
        if "at_utc_ns" not in parameters:
            return None, None
        if self.ring.generation != session.generation:
            return None, "capture_generation_changed"
        return self.place(parameters["at_utc_ns"], arrival, minimum=session.start_sample,
                          lead_seconds=MAX_STOP_LEAD_SECONDS)

    def stop(self, cmd, target, arrival, actor, action):
        # Refuse before any cancellation witness or cut: a refused command must leave the
        # accepted evidence alone, and a manual recording is not the scheduler's.
        scheduled = actor.startswith(protocol.SCHEDULER_PREFIX)
        try:
            opened_by, known = self.authority.opening_authority(target), True
        except (DatabaseError, InterfaceError):
            if scheduled:
                raise
            known = False                      # a manual Stop still ends audio without the database
        if known and opened_by is None:
            return self.authority.refuse(cmd, action, target, actor, arrival, "manual_recording_is_not_active")
        if scheduled and not opened_by.startswith(protocol.SCHEDULER_PREFIX):
            return self.authority.refuse(cmd, action, target, actor, arrival, "scheduler_cannot_stop_manual_recording")
        with self.lock:
            placed, reason = self.plan_stop(target, arrival)
        if reason:
            return self.authority.refuse(cmd, action, target, actor, arrival, reason)
        witnessed = self.protect_cancellation("operator_stop" if action == "stop" else "operator_cancel",
                                               target=target,
                                               evidence={"command_id": cmd, "actor": actor, "requested": arrival})
        # Cut at the local boundary only if recovery can already see negative
        # evidence. When that disk write fails, cut after the database commit.
        # Corrections D1.1: an operator's Stop (or Cancel) of a scheduler-opened recording is the authorized
        # cut: it never restarts a post-roll. Ordinary Manual Stop keeps the configured handle.
        handle = 0 if known and not scheduled and opened_by.startswith(protocol.SCHEDULER_PREFIX) else None
        evidence = (self.cut_stop(cmd, target, arrival, action, placed, handle=handle) if witnessed
                    else {"placement": "after_authority_commit"})
        response = self.authority.stop(cmd, target, actor, arrival, evidence, action=action)
        if response["accepted"]:
            if not witnessed:
                self.cut_stop(cmd, target, arrival, action, placed, handle=handle)
            with self.lock:
                session = self.active
                if session and target in (session.recording_id, session.root_id) and session.stop_command is None:
                    session.stop_command, session.stop_request = cmd, arrival
                if self.last and target in (self.last["recording_id"], self.last.get("root_id")):
                    self.last = dict(self.last, continuation_eligible=False, stop_command_id=cmd, stop_request=arrival)
        else:
            # Closed by another writer between the check and the commit: not this command's end.
            with self.lock:
                session = self.active
                if session and session.stop_command == cmd:
                    session.stop_command = session.stop_request = None
        return response

    def controlled_stop(self, cmd, target, arrival, actor, action):
        """Corrections D7: an ordinary-owner or override Stop/Cancel, decided inside the serialized authority.

        The authority locks the open root, checks the stored initiating account, the signed scope and live
        scheduled coverage, and only then runs ``effects`` (cancellation witness and PCM cut) before it
        commits; a refused command leaves no witness, cut or occurrence change. Database uncertainty before
        that decision is reported as uncertain without any effect (no fall-through to an unrestricted cut and
        no service-wide fault on the user's behalf)."""
        decided, deferred = [], []

        def effects(root):
            decided.append(root.pk)
            # User commands carry no placement parameters, so plan_stop never refuses one here.
            # D1.1: cutting a scheduler-opened recording never restarts a post-roll; a manual one keeps its handle.
            handle = 0 if (root.authority or "").startswith(protocol.SCHEDULER_PREFIX) else None
            with self.lock:
                placed, _reason = self.plan_stop(target, arrival)
            witnessed = self.protect_cancellation("operator_stop" if action == "stop" else "operator_cancel",
                                                   target=target,
                                                   evidence={"command_id": cmd, "actor": actor, "requested": arrival})
            if witnessed:
                return self.cut_stop(cmd, target, arrival, action, placed, handle=handle)
            deferred.append((placed, handle))
            return {"placement": "after_authority_commit"}

        try:
            response = self.authority.stop(cmd, target, actor, arrival, {}, action=action, effects=effects)
        except (DatabaseError, InterfaceError) as exc:
            if decided:
                # Authorized, witnessed and cut, but the commit is uncertain: as for any Stop whose commit
                # fails, the existing authority-fault handling applies.
                self.authority_fault(exc)
            return {"accepted": False, "uncertain": True, "command_id": cmd,
                    "reason": "manual_recording_authority_unavailable"}
        if response["accepted"]:
            for placed, handle in deferred:
                self.cut_stop(cmd, target, arrival, action, placed, handle=handle)
            with self.lock:
                session = self.active
                if session and target in (session.recording_id, session.root_id) and session.stop_command is None:
                    session.stop_command, session.stop_request = cmd, arrival
                if self.last and target in (self.last["recording_id"], self.last.get("root_id")):
                    self.last = dict(self.last, continuation_eligible=False, stop_command_id=cmd, stop_request=arrival)
        return response

    def cut_stop(self, cmd, target, arrival, action, placed=None, *, handle=None):
        with self.lock:
            session = self.active
            if session and target in (session.recording_id, session.root_id):
                if session.intent_active:
                    if action == "stop":
                        boundary = placed or (self.boundary(arrival, minimum=session.start_sample)
                                              if self.ring.generation == session.generation
                                              else Boundary(None, None, arrival["mono_ns"], self.rate))
                        requested = (arrival.get("parameters") or {}).get("post_roll")
                        session.stop(cmd, arrival, boundary, handle if requested is None else requested)
                    else:
                        session.stop_command, session.stop_request = cmd, arrival
                        session.stop_sample, session.stop_anchor = session.next_sample, self.anchor
                        session.end("operator_cancel")
                    return {"sample": session.stop_sample, "anchor": session.stop_anchor,
                            "cut_sample": session.stop_target,
                            "placement": session.stop_boundary.evidence() if session.stop_boundary else None}
                # Already ending. Only an accepted command may name itself in the evidence.
                session.continuation_eligible = False
        return {}

    def try_continuation(self):
        with self.commands:
            with self.lock:
                if self.active or self.admission_fenced or self.configuration_issue or not self.config.enabled:
                    return
            try:
                root = self.authority.waiting()
                if root is None or self.authority.expire(root.pk):
                    return
                # Release B: a scheduled recording continues only while its occurrence
                # is still eligible, as the coordinator judges it; generic recovery
                # never resumes it on its own. Manual recordings are unaffected.
                if root.authority.startswith(protocol.SCHEDULER_PREFIX):
                    verdict = self.continuation_gate(root) if self.continuation_gate else "wait"
                    if verdict == "wait":
                        return
                    if verdict:
                        self.authority.decline(root.pk, verdict)
                        return
                with self.lock:
                    if not self.capture_ready_locked() or self.ring.generation == root.interruption.get("capture_generation"):
                        return
                previous = root.applied["configuration"]
                if previous["rate"] != self.rate or root.applied["station"] != self.source_identity:
                    self.persist_cancellation("continuation_incompatible_source")
                    return
                # The accepted limit travels with the recording; one accepted without a limit keeps none.
                config = Config(self.rate, Preset(previous["preset"]), pre_roll=0, post_roll=previous["post_roll"],
                                max_duration_minutes=previous.get("max_duration_minutes"))
                resolved = ((self.plan, None) if self.config.preset == config.preset and self.plan
                            else self.verifier.resolve(config))
                if resolved is None:
                    return  # still being verified off this thread; a later tick collects it
                plan, problem = resolved
                if problem:
                    self.persist_cancellation("continuation_encoder_unavailable")
                    return
                # The restart limit counts from here, before staging that can block.
                if not self.authority.begin_attempt(root.pk):
                    return
                arrival = {"mono_ns": time.monotonic_ns(), "utc_ns": time.time_ns()}
                request = Request(opened_by=root.authority,
                                  hold_back_seconds=root.applied.get("hold_back_seconds", 0))
                session, failure = self.reserve_session(None, arrival, config, plan, continuation=root, request=request)
                if not session:
                    if failure == DURATION_LIMIT:
                        self.persist_cancellation(failure)
                    elif self.storage_issue:
                        self.persist_cancellation("storage_unavailable")
                    return
                try:
                    manifest = session.manifest()
                    session.stage.note("start.json", manifest)
                    accepted = self.authority.continue_recording(manifest)
                except OSError:
                    self.release_unstarted(session)
                    self.persist_cancellation("storage_unavailable")
                    return
                except Exception:
                    self.release_unstarted(session)
                    raise
                if accepted:
                    if accepted["span"] != manifest["span"]:
                        try:
                            self.adopt_admitted(session, accepted)
                        except OSError as exc:
                            self.release_unstarted(session)
                            self.authority.source_closed(session.recording_id, {
                                "state": "failed", "reason": "storage_unavailable", "error": str(exc)}, None)
                            return
                    self.launch(session)
                else:
                    # The database refused it without creating a leg: nothing owns this reservation.
                    with self.lock:
                        self.active = None
                    self.discard_reservation(session.recording_id, session.stage, notes=("start.json",))
            except DatabaseError as exc:
                self.authority_fault(exc)

    def cancel_locked(self, reason):
        if self.active:
            self.active.continuation_eligible = False
            self.active.end(reason)
        if self.last:
            self.last = dict(self.last, continuation_eligible=False)

    def check_storage(self):
        try:
            self.stage.check()
        except OSError as exc:
            with self.commands:
                with self.lock:
                    self.storage_issue = str(exc)
                    self.reserve_ok = False
                self.persist_cancellation("storage_unavailable")
                with self.lock:
                    self.cancel_locked("storage_unavailable")
        else:
            with self.lock:
                self.storage_issue = None
                self.reserve_ok = True

    def record(self, session):
        error, verified, failure_reason = None, {}, "encoder_failed"
        stage = session.stage
        pump = self.pump(session.plan, stage, session)
        try:
            close_old_connections()
            verified = pump.run()
            if pump.input_bytes != (session.next_sample - session.first_sample) * FRAME_BYTES:
                raise encoder.EncoderError("accepted PCM and actual encoder input disagree")
        except (OSError, encoder.EncoderError) as exc:
            error = str(exc)
            if isinstance(exc, storage.StorageIdentityError) or getattr(exc, "errno", None) == errno.ENOSPC:
                failure_reason = "storage_unavailable"
        except Exception as exc:
            # Preserve an actionable worker failure even for an unexpected runtime exception.
            error = f"{type(exc).__name__}: {exc}"
        if error and isinstance(pump, encoder.Pump):
            verified = pump.output.evidence()
        with self.lock:
            session.progress = time.monotonic()
            error = error or session.aborted
            if error and not session.eof:
                session.fail_input(failure_reason)
            end_reason = session.end_reason or failure_reason
            status = "failed" if error or end_reason == "storage_unavailable" else (
                "staged" if end_reason in NORMAL_END_REASONS else "interrupted")
            result = dict(verified, recording_id=session.recording_id, root_id=session.root_id,
                          state=status, reason=end_reason,
                          error=error, stop_command_id=session.stop_command, stop_request=session.stop_request,
                          stop_sample=session.stop_sample, stop_anchor=session.stop_anchor,
                          input_bytes=pump.input_bytes, pcm_sha256=pump.input_sha.hexdigest(),
                          accepted_first_sample=session.first_sample, accepted_end_sample=session.next_sample,
                          start_placement=session.start_boundary.evidence(),
                          stop_placement=session.stop_boundary.evidence() if session.stop_boundary else None,
                          **session.accounting(),
                          queue_high_water_frames=session.high_water, first_output_mono_ns=session.first_output_ns,
                          validated_mono_ns=time.monotonic_ns(), encoder_exit=pump.exit_code,
                          stderr=pump.stderr.decode(errors="replace"), source_loss=session.end_detail,
                          continuation_eligible=session.continuation_eligible)
        if failure_reason == "storage_unavailable":
            with self.commands:
                self.persist_cancellation(failure_reason)
        try:
            stage.finish(result)
        except OSError as exc:
            result.update(state="failed", error=f"cannot persist staging result: {exc}", continuation_eligible=False)
        finally:
            stage.close()
        result["completed_mono_ns"] = time.monotonic_ns()
        with self.commands:
            with self.lock:
                supervisor_interruption = end_reason == capture.WORKER_UNHEALTHY
                eligible = session.continuation_eligible and not (self.authority_issue or self.storage_issue) and (
                    supervisor_interruption or not self.admission_fenced and result["state"] != "failed")
                if self.authority_issue:
                    result.update(state="interrupted", authority_uncertain=True)
                result.update(continuation_eligible=eligible, stop_command_id=session.stop_command,
                              stop_request=session.stop_request)
            interruption = None
            if eligible:
                now = self.authority.clock()
                ended = dict(session.ended_clock, boot_id=self.boot_id)
                synchronized = now.get("sync_utc_ns")
                interruption = dict(ended, boot_utc_ns=now.get("boot_utc_ns"),
                                    utc_verified=(now.get("utc_verified") is True and type(synchronized) is int
                                                  and synchronized <= ended["utc_ns"]
                                                  and restart.consistent_clock_pair(session.restart_admission_clock, ended)
                                                  and restart.consistent_clock_pair(ended, now)),
                                    capture_generation=session.generation, ordinal=session.ordinal,
                                    detail=session.end_detail, reason=end_reason, age_basis="source_interruption")
            try:
                self.authority.source_closed(session.recording_id, result, interruption)
            except DatabaseError as exc:
                self.authority_fault(exc)
                result.update(continuation_eligible=False, authority_uncertain=True)
            finally:
                close_old_connections()
                with self.lock:
                    self.last, self.active = result, None

    def status(self):
        with self.lock:
            ready = self.ready_locked()
            session = self.active
            elapsed = None
            if session:
                stop = session.stop_request or getattr(session, "ended_clock", None)
                elapsed = max(0, (stop["mono_ns"] if stop else time.monotonic_ns()) - session.accepted_ns)
            state = (session.state if session else (self.last["state"] if ready and self.last
                     else "ready" if ready else "disabled" if not self.config.enabled else "unavailable"))
            config = session.config if session else self.config
            anchors = self.ring.anchors
            ring = {"generation": self.ring.generation, "capacity_seconds": RING_SECONDS,
                    "retained_frames": self.ring.frames, "payload_bytes": self.ring.frames * FRAME_BYTES,
                    "earliest_utc_ns": anchors[0].utc_of(self.ring.earliest, self.rate) if anchors else None,
                    "latest_utc_ns": anchors[-1].utc_of(self.ring.end, self.rate) if anchors else None,
                    "timing": self.ring.timing(self.rate)}
            active_limit = None
            if session and session.span["limit_seconds"] is not None:
                active_limit = {"seconds": session.span["limit_seconds"],
                                "remaining_seconds": max(0, session.limit_sample - session.next_sample) / self.rate}
            return {"namespace": "manual-aircheck", "state": state, "ready": ready and session is None,
                    "ring": ring,
                    # Present only in a recorder that enforces the limit.
                    "duration_limit": {"configured_minutes": self.config.max_duration_minutes, "active": active_limit},
                    "hold_back": None if not session or not session.hold_back else
                    {"seconds": session.hold_back,
                     "earliest_exact_stop_utc_ns": session.utc_at(session.released)[0]},
                    "queued_frames": session.queued_frames if session else 0,
                    "capture_state": self.capture_status, "capture_ready": self.capture_ready_locked(),
                    "source_generation": self.generation_id,
                    "ring_frames": self.ring.frames, "ring_capacity_frames": self.ring.capacity,
                    "recording_id": session.root_id if session else None,
                    "leg_id": session.recording_id if session else None,
                    "accepted_elapsed_ns": elapsed,
                    "start_sample": session.start_sample if session else None,
                    "stop_sample": session.stop_sample if session else None,
                    "pre_roll_seconds": config.pre_roll,
                    "post_roll_seconds": config.post_roll,
                    "intent_active": bool(session and session.intent_active),
                    "first_output_mono_ns": session.first_output_ns if session else None,
                    "preset": config.preset.value,
                    "continuation_policy": asdict(self.continuation_policy), "last": self.last,
                    "geometry": self.generation.get("granted") if self.generation else None,
                    "storage_issue": self.storage_issue, "reserve_ok": self.reserve_ok,
                    "encoder_issue": self.unavailable if self.config.enabled and not self.plan else None,
                    "configuration_issue": self.configuration_issue,
                    "unavailable": (self.authority_issue or self.fault or self.configuration_issue
                                    or self.storage_issue or self.unavailable),
                    "cancellation_witness_issue": self.witness_issue,
                    "scheduler": self.coordinator.snapshot() if self.coordinator else None}

    def carried_capture_progress(self, root_id, leg_id, manifest, closes):
        """Snapshot confirmed PCM while the caller owns the durable recording authority.

        Durable close, continuation and owner commands serialize with the caller.
        A later capture fault cannot undo this accepted progress. Finalization
        still decides what was actually published.
        """
        with self.lock:
            session = self.active
            if (session is None or (session.root_id, session.recording_id) != (str(root_id), str(leg_id))
                    or session.generation != self.generation_id or session.generation != self.ring.generation
                    or session.generation != manifest.get("capture_generation") or session.span != manifest.get("span")
                    or self.authority_issue or not self.capture_ready_locked()
                    or not session.intent_active or session.eof or session.aborted
                    or session.start_boundary.pending or session.start_boundary.clock_stepped
                    or session.next_sample <= session.first_sample
                    or (session.limit_sample is not None and session.next_sample >= session.limit_sample)):
                return None
            first = session.first_sample_utc_ns
            first_sample, next_sample = session.first_sample, session.next_sample
            anchors, rate, period = tuple(session.anchors), session.config.rate, session.period
            window = tuple(self.ring.anchors), self.ring.earliest, self.ring.end
            arrival = {"mono_ns": time.monotonic_ns(), "utc_ns": time.time_ns()}
        through, _evidence = utc_at(anchors, next_sample, rate, period, capture.STALL_PERIODS)
        if first is None or through is None or through <= first:
            return None
        closing_samples = {}
        for close in closes:
            if not first <= close <= through:
                continue
            try:
                location = Ring.locate_from(*window, close, arrival, rate, period, capture.STALL_PERIODS)
            except PlacementError:
                continue
            if location.extrapolated:
                # An older boundary may have left the ring. Use the projection only if
                # it also agrees with this leg's separately witnessed first sample.
                if abs(location.anchor.utc_of(first_sample, rate) - first) > (
                        capture.STALL_PERIODS * period * NS_PER_SECOND // rate):
                    continue
            if first_sample <= location.sample <= next_sample:
                closing_samples[close] = location.sample
        return CapturedProgress(first, through, next_sample, closing_samples)

    def durable_status(self):
        runtime = self.status()
        try:
            durable = self.authority.status(runtime.get("recording_id"))
        except DatabaseError as exc:
            self.authority_fault(exc)
            return dict(runtime, ready=False, authority_uncertain=True, command_contract=protocol.COMMAND_CONTRACT)
        if durable["intent"] and durable["intent"]["state"] == "waiting":
            runtime.update(state="awaiting_continuation", ready=False,
                           preset=durable["intent"].get("preset") or runtime["preset"])
        return dict(runtime, durable=durable, command_contract=protocol.COMMAND_CONTRACT)

    def worker_fault(self):
        now = time.monotonic()
        capture_thread = self.capture
        if not capture_thread.is_alive() or time.monotonic_ns() - capture_thread.progress_ns > WORKER_STALL * 1e9:
            return "manual capture worker stopped or stalled"
        with self.lock:
            session = self.active
            # The limit is on one durable step, not on all the steps of a checkpoint or a close.
            if session and (now - max(session.progress, session.stage.advanced) > WORKER_STALL or
                            session.thread.ident is not None and not session.thread.is_alive()):
                return "manual encoder or storage worker stopped or stalled"

    def shutdown(self, problem=None):
        detected = time.monotonic_ns()
        with self.lock:
            self.admission_fenced, self.fault = True, problem
            session = self.active
            if session and problem:
                session.fail_input(capture.WORKER_UNHEALTHY, eligible=True)
            else:
                self.cancel_locked(capture.SHUTDOWN)
        requested = time.monotonic_ns()
        self.capture.stop(capture.WORKER_UNHEALTHY if problem else capture.SHUTDOWN)
        self.capture.join(CAPTURE_CLOSE_WAIT)
        code, closed_ns, detail = self.capture.pcm_release
        if self.capture.is_alive() and code in ("open", "opening"):
            code = "close_unverified_at_deadline"
        report = {"fault": problem, "fault_detected_mono_ns": detected, "capture_stop_requested_mono_ns": requested,
                  "capture_thread_alive": self.capture.is_alive(), "pcm_close_result": code,
                  "pcm_close_completed_mono_ns": closed_ns, "pcm_close_detail": detail}
        if session and (problem or report["capture_thread_alive"] or code == "failed"):
            session.kill_child()
        if problem is None and (session or report["capture_thread_alive"] or code == "failed"):
            self.persist_cancellation(capture.SHUTDOWN)
        return report

    def finish_orderly_shutdown(self):
        if not self.authority_issue:
            self.authority.release_waiting()
