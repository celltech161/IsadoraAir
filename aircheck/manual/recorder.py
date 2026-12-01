"""Manual command authority and frame handoff, independent of legacy Aircheck."""

from collections import OrderedDict, deque
from dataclasses import asdict, replace
import errno
import threading
import time
from uuid import UUID, uuid4

from django.db import DatabaseError, InterfaceError, close_old_connections

from aircheck.manual import capture, dependencies, encoder, restart, storage
from aircheck.manual.authority import CommandConflict
from aircheck.manual.config import Config, ContinuationPolicy, FRAME_BYTES, Preset, STARTUP_BUFFER_SECONDS
from aircheck.manual.pcm import Boundary, Ring

CAPTURE_CLOSE_WAIT = 0.750
WORKER_STALL = 7


RECEIPTS = 128


def boot_identity():
    with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as file:
        return file.read().strip()


class Session:
    def __init__(self, recorder, cmd, recording_id, stage, arrival, config, plan, boundary, *, continuation=None):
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
        self.first_sample = max(self.delivered - recorder.ring.frames, self.start_sample - config.rate * config.pre_roll)
        _, buffered = recorder.ring.snapshot(max(0, self.delivered - self.first_sample))
        self.next_sample = max(self.first_sample, self.delivered)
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

    def stop(self, command, arrival, boundary):
        self.stop_command, self.stop_request = command, arrival
        self.stop_boundary = boundary
        self.stop_sample, self.stop_anchor = boundary.sample, boundary.anchor
        self.intent_active = self.continuation_eligible = False
        self.state = "post_roll"
        if self.stop_sample is None:
            self.end("capture_placement_unverified")
        else:
            self.stop_target = self.stop_sample + self.config.post_roll * self.config.rate
            self.finish_stop()

    def finish_stop(self):
        if (self.stop_boundary is not None and self.next_sample == self.stop_target and not self.start_boundary.pending
                and not self.stop_boundary.pending):
            self.end("operator_stop")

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
        for name, boundary in (("start", self.start_boundary), ("stop", self.stop_boundary)):
            if boundary and not boundary.confirm(self.delivered, chunk.anchor):
                self.end("capture_placement_unverified", detail={"command": name})
                return
        frames = max(0, self.delivered - self.next_sample)
        if self.stop_target is not None:
            frames = min(frames, self.stop_target - self.next_sample)
        if frames + self.queued_frames > self.limit:
            self.fail_input("capture_queue_overflow")
            return
        if frames:
            offset = (self.next_sample - chunk.first_sample) * FRAME_BYTES
            self.live.append(chunk.data[offset:offset + frames * FRAME_BYTES])
            self.queued_frames += frames
            self.high_water = max(self.high_water, self.queued_frames)
            self.next_sample += frames
        self.finish_stop()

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
                "placement": ("projected_pcm_boundary" if self.start_boundary.deadline_ns is not None
                              else "delivered_capture_boundary"),
                "start_placement_deadline_ns": self.start_boundary.deadline_ns}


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
        self.ring = Ring(config.rate * config.pre_roll)
        self.admission_fenced = False
        self.fault = None
        self.capture_status = "source_not_ready"
        self.storage_issue = None
        self.reserve_ok = None
        self.configuration_issue = None
        self.continuation_policy = ContinuationPolicy()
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
                self.ring.resize(self.rate * config.pre_roll)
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

    def command(self, command_id, kind, target=None, *, actor="local-service-account"):
        arrival = {"mono_ns": time.monotonic_ns(), "utc_ns": time.time_ns()}
        command_id = str(UUID(command_id))
        if kind not in ("start", "stop", "cancel") or (kind != "start") != (target is not None):
            raise ValueError("manual command must be Start or a targeted Stop/Cancel")
        if not actor or len(actor) > 128:
            raise ValueError("invalid manual recording authority")
        if target is not None:
            target = str(UUID(target))
        with self.commands:
            existing = self.receipts.get(command_id)
            if existing is not None:
                if (kind, target, actor) != existing[:3]:
                    raise CommandConflict("command ID already carries a different manual command or authority")
                self.receipts.move_to_end(command_id)
                return existing[3].copy()
            try:
                response = self.authority.lookup(command_id, kind, target, actor)
                if response is None:
                    if kind == "start":
                        response = self.start(command_id, arrival, actor)
                    else:
                        response = self.stop(command_id, target, arrival, actor, kind)
            except (DatabaseError, InterfaceError) as exc:
                if target:
                    self.protect_cancellation("operator_stop" if kind == "stop" else "operator_cancel", target=target,
                                              evidence={"command_id": command_id, "actor": actor, "requested": arrival})
                self.authority_fault(exc)
                return {"accepted": False, "uncertain": True, "command_id": command_id,
                        "reason": "manual_recording_authority_unavailable"}
            self.receipts[command_id] = (kind, target, actor, response.copy())
            if len(self.receipts) > RECEIPTS:
                self.receipts.popitem(last=False)
            return response.copy()

    def reserve_session(self, cmd, arrival, config, plan, continuation=None):
        with self.lock:
            if self.active:
                return None, "manual_recording_busy"
            if (not self.config.enabled or plan is None or self.admission_fenced
                    or self.configuration_issue or self.ring.generation is None):
                return None, self.authority_issue or self.configuration_issue or self.unavailable or self.fault or self.capture_status
            if self.boundary(arrival, continuation=continuation is not None).sample is None:
                return None, "capture_placement_unverified"
            generation = self.ring.generation
        recording_id = str(uuid4())
        growth = config.rate * FRAME_BYTES * (config.pre_roll + config.post_roll + STARTUP_BUFFER_SECONDS + 1)
        try:
            stage = self.stage.open_recording(recording_id, plan.extension, growth)
        except OSError as exc:
            with self.lock:
                self.storage_issue = str(exc)
            return None, str(exc)
        with self.lock:
            self.storage_issue = None
            if self.capture_ready_locked() and self.ring.generation == generation:
                boundary = self.boundary(arrival, continuation=continuation is not None)
                if boundary.sample is not None:
                    session = Session(self, cmd, recording_id, stage, arrival, config, plan, boundary,
                                      continuation=continuation)
                    session.thread = threading.Thread(target=self.record, args=(session,), name="manual-encoder", daemon=True)
                    self.active = session
                    return session, None
                failure = "capture_placement_unverified"
            else:
                failure = "source_changed_before_start"
        stage.close()
        return None, failure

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
        session, failure = self.reserve_session(cmd, arrival, self.config, self.plan)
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

    def stop(self, cmd, target, arrival, actor, action):
        witnessed = self.protect_cancellation("operator_stop" if action == "stop" else "operator_cancel",
                                               target=target,
                                               evidence={"command_id": cmd, "actor": actor, "requested": arrival})
        # Cut at the local boundary only if recovery can already see negative
        # evidence. When that disk write fails, cut after the database commit.
        evidence = (self.cut_stop(cmd, target, arrival, action) if witnessed
                    else {"placement": "after_authority_commit"})
        response = self.authority.stop(cmd, target, actor, arrival, evidence, action=action)
        if response["accepted"]:
            if not witnessed:
                self.cut_stop(cmd, target, arrival, action)
            with self.lock:
                if self.last and target in (self.last["recording_id"], self.last.get("root_id")):
                    self.last = dict(self.last, continuation_eligible=False, stop_command_id=cmd, stop_request=arrival)
        return response

    def cut_stop(self, cmd, target, arrival, action):
        with self.lock:
            session = self.active
            if session and target in (session.recording_id, session.root_id):
                if session.intent_active:
                    if action == "stop":
                        boundary = (self.boundary(arrival, minimum=session.start_sample)
                                    if self.ring.generation == session.generation
                                    else Boundary(None, None, arrival["mono_ns"], self.rate))
                        session.stop(cmd, arrival, boundary)
                    else:
                        session.stop_command, session.stop_request = cmd, arrival
                        session.stop_sample, session.stop_anchor = session.next_sample, self.anchor
                        session.end("operator_cancel")
                    return {"sample": session.stop_sample, "anchor": session.stop_anchor,
                            "placement": session.stop_boundary.evidence() if session.stop_boundary else None}
                session.continuation_eligible = False
                session.stop_command, session.stop_request = cmd, arrival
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
                with self.lock:
                    if not self.capture_ready_locked() or self.ring.generation == root.interruption.get("capture_generation"):
                        return
                previous = root.applied["configuration"]
                if previous["rate"] != self.rate or root.applied["station"] != self.source_identity:
                    self.persist_cancellation("continuation_incompatible_source")
                    return
                config = Config(self.rate, Preset(previous["preset"]), pre_roll=0, post_roll=previous["post_roll"])
                resolved = ((self.plan, None) if self.config.preset == config.preset and self.plan
                            else self.verifier.resolve(config))
                if resolved is None:
                    return  # still being verified off this thread; a later tick collects it
                plan, problem = resolved
                if problem:
                    self.persist_cancellation("continuation_encoder_unavailable")
                    return
                arrival = {"mono_ns": time.monotonic_ns(), "utc_ns": time.time_ns()}
                session, _ = self.reserve_session(None, arrival, config, plan, continuation=root)
                if not session:
                    if self.storage_issue:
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
                    self.launch(session)
                else:
                    self.release_unstarted(session)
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
                "staged" if end_reason == "operator_stop" else "interrupted")
            result = dict(verified, recording_id=session.recording_id, root_id=session.root_id,
                          state=status, reason=end_reason,
                          error=error, stop_command_id=session.stop_command, stop_request=session.stop_request,
                          stop_sample=session.stop_sample, stop_anchor=session.stop_anchor,
                          input_bytes=pump.input_bytes, pcm_sha256=pump.input_sha.hexdigest(),
                          accepted_first_sample=session.first_sample, accepted_end_sample=session.next_sample,
                          start_placement=session.start_boundary.evidence(),
                          stop_placement=session.stop_boundary.evidence() if session.stop_boundary else None,
                          pre_roll_frames=min(session.next_sample, session.start_sample) - session.first_sample,
                          post_roll_frames=(max(0, session.next_sample - session.stop_sample)
                                            if session.stop_sample is not None else 0),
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
            return {"namespace": "manual-aircheck", "state": state, "ready": ready and session is None,
                    "capture_state": self.capture_status, "capture_ready": self.capture_ready_locked(),
                    "source_generation": self.generation_id,
                    "ring_frames": self.ring.frames, "ring_capacity_frames": self.ring.capacity,
                    "recording_id": session.root_id if session else None,
                    "leg_id": session.recording_id if session else None,
                    "accepted_elapsed_ns": elapsed,
                    "start_sample": session.start_sample if session else None,
                    "stop_sample": session.stop_sample if session else None,
                    "pre_roll_seconds": (session.config if session else self.config).pre_roll,
                    "post_roll_seconds": (session.config if session else self.config).post_roll,
                    "intent_active": bool(session and session.intent_active),
                    "first_output_mono_ns": session.first_output_ns if session else None,
                    "preset": (session.config if session else self.config).preset.value,
                    "continuation_policy": asdict(self.continuation_policy), "last": self.last,
                    "geometry": self.generation.get("granted") if self.generation else None,
                    "storage_issue": self.storage_issue, "reserve_ok": self.reserve_ok,
                    "encoder_issue": self.unavailable if self.config.enabled and not self.plan else None,
                    "configuration_issue": self.configuration_issue,
                    "unavailable": (self.authority_issue or self.fault or self.configuration_issue
                                    or self.storage_issue or self.unavailable),
                    "cancellation_witness_issue": self.witness_issue}

    def durable_status(self):
        runtime = self.status()
        try:
            durable = self.authority.status(runtime.get("recording_id"))
        except DatabaseError as exc:
            self.authority_fault(exc)
            return dict(runtime, ready=False, authority_uncertain=True)
        if durable["intent"] and durable["intent"]["state"] == "waiting":
            runtime.update(state="awaiting_continuation", ready=False,
                           preset=durable["intent"].get("preset") or runtime["preset"])
        return dict(runtime, durable=durable)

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
