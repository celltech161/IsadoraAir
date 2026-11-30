"""Manual command authority and frame handoff, independent of legacy Aircheck."""

from collections import deque
from dataclasses import asdict
import threading
import time
from uuid import UUID, uuid4

from aircheck.manual import capture, encoder
from aircheck.manual.config import ContinuationPolicy, FRAME_BYTES, STARTUP_BUFFER_SECONDS
from aircheck.manual.pcm import Ring

CAPTURE_CLOSE_WAIT = 0.750
WORKER_STALL = 7


class CommandConflict(ValueError):
    pass


def boot_identity():
    with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as file:
        return file.read().strip()


class Session:
    def __init__(self, recorder, cmd, recording_id, stage, arrival, config, plan):
        self.lock = recorder.lock
        self.recording_id = recording_id
        self.stage = stage
        self.plan = plan
        self.config = config
        self.generation = recorder.ring.generation
        self.source = recorder.generation
        self.boot_id = recorder.boot_id
        self.start_command = cmd
        self.stop_command = None
        self.start_request = arrival
        self.stop_request = None
        self.accepted_ns = time.monotonic_ns()
        self.start_sample = self.next_sample = recorder.ring.end
        self.start_anchor = recorder.anchor
        self.stop_anchor = None
        self.first_sample, buffered = recorder.ring.snapshot(config.rate * config.pre_roll)
        self.pre_roll = deque(buffered)
        self.live = deque()
        self.queued_frames = self.high_water = 0
        self.limit = config.rate * STARTUP_BUFFER_SECONDS
        self.stop_sample = self.stop_target = None
        self.first_output_ns = None
        self.intent_active = True
        self.continuation_eligible = False
        self.end_reason = self.aborted = None
        self.end_detail = {}
        self.eof = False
        self.process = None
        self.progress = time.monotonic()
        self.state = "starting"
        self.thread = None

    def stop(self, command, arrival, anchor):
        self.stop_command, self.stop_request = command, arrival
        self.stop_sample, self.stop_anchor = self.next_sample, anchor
        self.stop_target = self.stop_sample + self.config.post_roll * self.config.rate
        self.intent_active = self.continuation_eligible = False
        self.state = "post_roll"
        if self.stop_target == self.next_sample:
            self.end("operator_stop")

    def offer(self, chunk):
        if self.eof or self.aborted:
            return
        if chunk.first_sample != self.next_sample:
            self.fail_input("capture_sequence_gap")
            return
        frames = chunk.frames
        if self.stop_target is not None:
            frames = min(frames, self.stop_target - self.next_sample)
        if frames + self.queued_frames > self.limit:
            self.fail_input("capture_queue_overflow")
            return
        if frames:
            self.live.append(chunk.data[:frames * FRAME_BYTES])
            self.queued_frames += frames
            self.high_water = max(self.high_water, self.queued_frames)
            self.next_sample += frames
        if self.next_sample == self.stop_target:
            self.end("operator_stop")

    def end(self, reason, *, unexpected=False, detail=None):
        if self.eof:
            return
        self.continuation_eligible = unexpected and self.intent_active
        self.intent_active = False
        self.eof = True
        self.end_reason = reason
        self.end_detail = detail or {}
        self.state = "draining"

    def fail_input(self, reason, *, eligible=False):
        self.aborted = self.aborted or reason
        if not self.eof:
            self.end(reason, unexpected=eligible)

    def input_block(self):
        with self.lock:
            if self.pre_roll:
                return self.pre_roll.popleft(), False
            if self.live:
                data = self.live.popleft()
                self.queued_frames -= len(data) // FRAME_BYTES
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
        return {"schema": 1, "namespace": "manual-aircheck", "recording_id": self.recording_id,
                "root_id": self.recording_id, "predecessor_id": None, "continuation_index": 0,
                "start_command_id": self.start_command, "start_request": self.start_request,
                "start_accepted_mono_ns": self.accepted_ns, "boot_id": self.boot_id,
                "capture_generation": self.generation, "source": self.source,
                "configuration": dict(asdict(self.config), preset=self.config.preset.value),
                "encoder": self.plan.identity(), "source_file": self.stage.name,
                "first_sample": self.first_sample, "start_sample": self.start_sample,
                "start_anchor": self.start_anchor, "placement": "delivered_capture_boundary"}


class Recorder:
    """State lock protects only bounded in-memory work. Disk never holds it."""

    def __init__(self, config, source_identity, stage, *, prepare=encoder.prepare, pump=encoder.Pump):
        self.lock = threading.Lock()
        self.commands = threading.Lock()
        self.boot_id = boot_identity()
        self.rate = config.rate
        self.source_identity = source_identity
        self.stage = stage
        self.prepare, self.pump = prepare, pump
        self.capture = None
        self.active = self.last = self.generation = self.anchor = None
        self.generation_id = None
        self.receipts = {}
        self.ring = Ring(config.rate * config.pre_roll)
        self.admission_fenced = False
        self.fault = None
        self.capture_status = "source_not_ready"
        self.storage_issue = None
        self.continuation_policy = ContinuationPolicy()
        self.configure(config)

    def configure(self, config):
        if config.rate != self.rate:
            raise ValueError("station rate changes require capture reinitialization")
        with self.commands:
            try:
                plan, unavailable = (self.prepare(config), None) if config.enabled else (None, "disabled")
            except encoder.EncoderError as exc:
                plan, unavailable = None, str(exc)
            with self.lock:
                self.config, self.plan, self.unavailable = config, plan, unavailable
                self.ring.resize(self.rate * config.pre_roll)
                if not config.enabled:
                    self.ring.reset()
                    self.cancel_locked("disabled")
            if not config.enabled and self.capture:
                self.capture.request_end("disabled", generation=self.capture.generation)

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
                self.ring.append(chunk.generation, chunk.first_sample, chunk.frames, chunk.data)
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
                self.active.end(end.reason, unexpected=end.reason not in (
                    "disabled", capture.SHUTDOWN, capture.WORKER_UNHEALTHY), detail=end.detail)

    def ready_locked(self):
        return (self.config.enabled and self.plan is not None and self.ring.generation is not None
                and not self.admission_fenced and self.storage_issue is None
                and (self.capture is None or self.capture.capture_ready and self.capture.generation == self.ring.generation))

    def command(self, command_id, kind, target=None):
        arrival = {"mono_ns": time.monotonic_ns(), "utc_ns": time.time_ns()}
        command_id = str(UUID(command_id))
        if kind not in ("start", "stop") or (kind == "stop") != (target is not None):
            raise ValueError("manual command must be Start or Stop with a recording ID")
        if target is not None:
            target = str(UUID(target))
        with self.commands:
            existing = self.receipts.get(command_id)
            if existing is not None:
                if (kind, target) != existing[:2]:
                    raise CommandConflict("command ID already carries a different manual command")
                return existing[2].copy()
            outcome = self.start(command_id, arrival) if kind == "start" else self.stop(command_id, target, arrival)
            response = dict(outcome, command_id=command_id)
            self.receipts[command_id] = (kind, target, response)
            return response.copy()

    def start(self, cmd, arrival):
        with self.lock:
            if self.active:
                return {"accepted": False, "reason": "manual_recording_busy"}
            if not self.config.enabled or self.plan is None or self.admission_fenced or self.ring.generation is None:
                return {"accepted": False, "reason": self.unavailable or self.fault or self.capture_status}
            config, plan, generation = self.config, self.plan, self.ring.generation
        recording_id = str(uuid4())
        growth = config.rate * FRAME_BYTES * (config.pre_roll + config.post_roll + STARTUP_BUFFER_SECONDS + 1)
        try:
            stage = self.stage.open_recording(recording_id, plan.extension, growth)
        except OSError as exc:
            with self.lock:
                self.storage_issue = str(exc)
            return {"accepted": False, "reason": str(exc)}
        with self.lock:
            self.storage_issue = None
            session = None
            if self.ready_locked() and self.ring.generation == generation:
                session = Session(self, cmd, recording_id, stage, arrival, config, plan)
            if session:
                self.active = session
                session.thread = threading.Thread(target=self.record, args=(session,), name="manual-encoder", daemon=True)
        if session is None:
            stage.close()
            return {"accepted": False, "reason": "source_changed_before_start"}
        try:
            session.thread.start()
        except RuntimeError as exc:
            with self.lock:
                self.active = None
            stage.close()
            return {"accepted": False, "reason": f"manual encoder worker did not start: {exc}"}
        return {"accepted": True, "recording_id": recording_id,
                "acceptance_ns": session.accepted_ns - arrival["mono_ns"]}

    def stop(self, cmd, target, arrival):
        with self.lock:
            session = self.active
            if session and target == session.recording_id:
                if session.intent_active:
                    session.stop(cmd, arrival, self.anchor)
                    return {"accepted": True, "recording_id": target,
                            "acceptance_ns": time.monotonic_ns() - arrival["mono_ns"]}
                if session.continuation_eligible:
                    session.continuation_eligible = False
                    session.stop_command, session.stop_request = cmd, arrival
                    return {"accepted": True, "recording_id": target}
            elif not session and self.last and self.last["recording_id"] == target and self.last["continuation_eligible"]:
                self.last = dict(self.last, continuation_eligible=False, stop_command_id=cmd, stop_request=arrival)
                return {"accepted": True, "recording_id": target}
            return {"accepted": False, "reason": "manual_recording_is_not_active"}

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
            with self.lock:
                self.storage_issue = str(exc)
                self.cancel_locked("storage_unavailable")
        else:
            with self.lock:
                self.storage_issue = None

    def record(self, session):
        error, verified = None, {}
        stage = session.stage
        pump = self.pump(session.plan, stage, session)
        try:
            stage.note("start.json", session.manifest())
            verified = pump.run()
            if pump.input_bytes != (session.next_sample - session.first_sample) * FRAME_BYTES:
                raise encoder.EncoderError("accepted PCM and actual encoder input disagree")
        except (OSError, encoder.EncoderError) as exc:
            error = str(exc)
        except Exception as exc:
            # Preserve an actionable worker failure even for an unexpected runtime exception.
            error = f"{type(exc).__name__}: {exc}"
        if error and isinstance(pump, encoder.Pump):
            verified = pump.output.evidence()
        with self.lock:
            session.progress = time.monotonic()
            error = error or session.aborted
            if error and not session.eof:
                session.fail_input("encoder_failed")
            end_reason = session.end_reason or "encoder_failed"
            status = "failed" if error or end_reason == "storage_unavailable" else (
                "staged" if end_reason == "operator_stop" else "interrupted")
            result = dict(verified, recording_id=session.recording_id, state=status, reason=end_reason,
                          error=error, stop_command_id=session.stop_command, stop_request=session.stop_request,
                          stop_sample=session.stop_sample, stop_anchor=session.stop_anchor,
                          input_bytes=pump.input_bytes, pcm_sha256=pump.input_sha.hexdigest(),
                          accepted_first_sample=session.first_sample, accepted_end_sample=session.next_sample,
                          pre_roll_frames=session.start_sample - session.first_sample,
                          post_roll_frames=(session.next_sample - session.stop_sample
                                            if session.stop_sample is not None else 0),
                          queue_high_water_frames=session.high_water, first_output_mono_ns=session.first_output_ns,
                          validated_mono_ns=time.monotonic_ns(), encoder_exit=pump.exit_code,
                          stderr=pump.stderr.decode(errors="replace"), source_loss=session.end_detail,
                          continuation_eligible=session.continuation_eligible)
        try:
            stage.finish(result)
        except OSError as exc:
            result.update(state="failed", error=f"cannot persist staging result: {exc}", continuation_eligible=False)
        finally:
            stage.close()
        result["completed_mono_ns"] = time.monotonic_ns()
        with self.lock:
            # A Stop may cancel a parked intent while the worker syncs its result.
            if not session.continuation_eligible:
                result.update(continuation_eligible=False, stop_command_id=session.stop_command,
                              stop_request=session.stop_request)
            self.last, self.active = result, None

    def status(self):
        with self.lock:
            ready = self.ready_locked()
            session = self.active
            state = (session.state if session else (self.last["state"] if ready and self.last
                     else "ready" if ready else "disabled" if not self.config.enabled else "unavailable"))
            return {"namespace": "manual-aircheck", "state": state, "ready": ready and session is None,
                    "capture_state": self.capture_status, "source_generation": self.generation_id,
                    "ring_frames": self.ring.frames, "ring_capacity_frames": self.ring.capacity,
                    "recording_id": session.recording_id if session else None,
                    "intent_active": bool(session and session.intent_active),
                    "first_output_mono_ns": session.first_output_ns if session else None,
                    "preset": (session.config if session else self.config).preset.value,
                    "continuation_policy": asdict(self.continuation_policy), "last": self.last,
                    "unavailable": self.fault or self.storage_issue or self.unavailable}

    def worker_fault(self):
        now = time.monotonic()
        capture_thread = self.capture
        if not capture_thread.is_alive() or time.monotonic_ns() - capture_thread.progress_ns > WORKER_STALL * 1e9:
            return "manual capture worker stopped or stalled"
        with self.lock:
            session = self.active
            if session and (now - session.progress > WORKER_STALL or
                            session.thread.ident is not None and not session.thread.is_alive()):
                return "manual encoder or storage worker stopped or stalled"

    def shutdown(self, problem=None):
        detected = time.monotonic_ns()
        with self.lock:
            self.admission_fenced, self.fault = True, problem
            session = self.active
            if session and problem:
                session.fail_input("worker_unhealthy")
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
        return report
