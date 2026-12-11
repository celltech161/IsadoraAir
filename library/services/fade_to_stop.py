"""Fade to Stop on the engine's GLib thread, using its existing deck authority."""
from collections import deque
from dataclasses import dataclass, field
import hashlib
import math
import time

from gi.repository import GLib, Gst

from library.models import START_NEXT_FADE_MS_MAX, START_NEXT_FADE_MS_MIN
from library.services import deck_fade, fade_to_stop_identity as identity, remote_dj_gate_identity
from library.services import start_next_identity, vt_transition
from library.services.fade_to_stop_policy import SilenceRecovery
from monitoring.models import emit_event

POLL_MS = 10
ANCHOR_WAIT_SECONDS = 0.2
COMPLETION_EXTRA_SECONDS = 1.5
RESTORE_MS = 250
RECENT_LIMIT = 8
SEEN_LIMIT = 256
# The program meter reports every 50 ms. Allow GLib scheduling latency up to
# five periods, but independently reject a gap in native meter coverage.
MAX_SAMPLE_AGE_S = 0.25
METER_CONTINUITY_NS = Gst.MSECOND


@dataclass
class FadeDeck:
    log_item_id: int
    generation: int
    deck: object | None
    control: deck_fade.PadVolumeControl | None
    retirement: str | None = None


@dataclass
class Interruption:
    request_id: str
    client_request_id: str
    user_id: int
    engine_instance: str
    attempt_id: str | None
    fade_ms: int
    accepted_at: float
    started: float
    decks: dict
    silence_policy: SilenceRecovery
    owner_session: object | None = None
    phase: str = "fading"
    outcome: str | None = None
    reason: str | None = None
    pending_mode: dict | None = None
    source_id: int | None = None
    restore_until: float = 0.0
    fade_ends_at: float | None = None
    session_loss_pending: bool = False
    meter_after: float = 0.0
    meter_last: tuple[float, int] | None = None
    silent_since: float | None = None
    recovery_events: set = field(default_factory=set)


class FadeToStopTransport:
    def _fade_to_stop_active(self):
        return getattr(self, "_fade_to_stop_interruption", None)

    def _fade_to_stop_deck(self, deck):
        stop = self._fade_to_stop_active()
        entry = stop.decks.get(deck.slot) if stop else None
        if (entry is not None and entry.generation == deck.generation and entry.log_item_id == deck.log_item.id
                and (entry.deck is None or entry.deck is deck)):
            return entry
        return None

    def _fade_to_stop_remember(self, command, outcome, reason=None, **extra):
        recent = self.__dict__.setdefault("_fade_to_stop_recent", deque(maxlen=RECENT_LIMIT))
        recent.appendleft({
            "request_id": command["request_id"],
            "client_request_id": command["client_request_id"],
            "action": command["command"],
            "outcome": outcome,
            "reason": reason,
            "finished_at": time.time(),
            **extra,
        })

    def _fade_to_stop_authorized(self, command):
        user_id, attempt_id = command["user_id"], command["attempt_id"]
        if attempt_id is not None:
            session = getattr(self, "remote_dj_session", None)
            attempt = getattr(session, "connection_attempt", None)
            if (session is None or session.user_id != user_id or session.slot_id is None
                    or attempt is None or attempt.attempt_id != attempt_id or attempt.status != "connected"):
                return "not_current_session"
        if not all(self._remote_dj_user_has(user_id, cap) for cap in identity.capabilities(attempt_id)):
            return "not_authorized"
        return None

    def _fade_to_stop_live_ids(self):
        return tuple(sorted((d.slot, d.log_item.id, d.generation) for d in self._live_decks()))

    def _fade_to_stop_availability(self):
        if not getattr(self, "running", False):
            return "engine_offline"
        if not deck_fade.fade_supported():
            return "fade_unsupported"
        if self._fade_to_stop_active() is not None:
            return "interruption_active"
        if getattr(self, "_start_next_active", None) is not None or self._start_next_restore_in_progress():
            return "busy_start_next"
        if getattr(self, "_fade_to_stop_reload_pending", False):
            return "busy_reload"
        if self.__dict__.get("_vtt_held_occurrence") or any(r.committed or any(r.fires()) for r in self._vtt_records()):
            return "busy_voice_transition"
        decks = [d for d in self.decks.values() if d is not None]
        if not decks:
            return "nothing_playing"
        for deck in decks:
            if getattr(deck, "paused", False):
                return "paused_deck"
            if getattr(deck, "gated_seek", None) is not None:
                return "busy_seek"
            if (not getattr(deck, "duration_segment_active", False) or not self._deck_is_live(deck)
                    or deck.completion_claimed or deck.mixer_pad is None
                    or deck.admission_state not in (None, "audible") or deck.first_audio_fenced
                    or deck.log_item.played_at is None or not deck.media_buffer_count or not deck.program_gate_open()):
                return "deck_not_audible"
            if self._vtt_item_role(deck.log_item) != vt_transition.ItemRole.ORDINARY:
                return "protected_program"
        return None

    def _fade_to_stop_command(self, command):
        if not identity.valid_command(command, min_fade_ms=START_NEXT_FADE_MS_MIN,
                                      max_fade_ms=START_NEXT_FADE_MS_MAX):
            return "malformed"
        reject = self._fade_to_stop_remember
        if command["engine_instance"] != getattr(self, "_engine_session_id", None):
            reject(command, "refused", "engine_restarted")
            return
        now_ms = time.time() * 1000
        age = now_ms - command["issued_at_ms"]
        if not -remote_dj_gate_identity.MAX_FUTURE_SKEW_MS <= age <= remote_dj_gate_identity.MAX_COMMAND_AGE_MS:
            reject(command, "refused", "stale_command")
            return
        now = time.monotonic()
        seen = self.__dict__.setdefault("_fade_to_stop_seen", {})
        if command["request_id"] in seen:
            return
        if len(seen) >= SEEN_LIMIT:
            oldest = next(iter(seen))
            if seen[oldest] > now:
                reject(command, "refused", "busy_commands")
                return
            del seen[oldest]
        seen[command["request_id"]] = now + (
            remote_dj_gate_identity.MAX_COMMAND_AGE_MS + remote_dj_gate_identity.MAX_FUTURE_SKEW_MS
        ) / 1000.0
        reason = self._fade_to_stop_authorized(command)
        if reason is None and start_next_identity.parse_expected_live_decks(command["expected"]) != self._fade_to_stop_live_ids():
            reason = "target_changed"
        if reason is not None:
            reject(command, "refused", reason)
        elif command["command"] == identity.STOP:
            self._fade_to_stop_begin(command)
        else:
            self._fade_to_stop_control(command)

    def _fade_to_stop_begin(self, command):
        reason = self._fade_to_stop_availability()
        if reason is not None:
            self._fade_to_stop_remember(command, "refused", reason)
            return
        decks = {}
        live = self._live_decks()
        for deck in live:
            control = deck.volume_control
            pad = deck.mixer_pad
            if pad.get_control_binding("volume") is not None and (
                control is None or control.pad is not pad or not control.owns_pad_binding()
            ):
                self._fade_to_stop_remember(command, "refused", "fade_unsupported")
                return
        try:
            for deck in live:
                decks[deck.slot] = FadeDeck(deck.log_item.id, deck.generation, deck, self._deck_volume_control(deck))
        except deck_fade.ControlConflict:
            # An unused new binding keeps the pad's existing gain.
            self._fade_to_stop_remember(command, "refused", "fade_unsupported")
            return
        stop = Interruption(
            command["request_id"], command["client_request_id"], command["user_id"], command["engine_instance"],
            command["attempt_id"], command["fade_ms"], time.time(), time.monotonic(), decks,
            SilenceRecovery.parse(command["silence_recovery"]),
            owner_session=self.remote_dj_session if command["attempt_id"] else None,
        )
        previous = self.manual_mode, self._manual_from_mic, self._manual_hold_pending, self._next_triggered
        self._fade_to_stop_interruption = stop
        self.manual_mode = self._manual_hold_pending = self._next_triggered = True
        self._manual_from_mic = False
        # Publish the no-resume fence before starting any curve. A refusal
        # restores the prior mode and leaves the gain untouched.
        if not self._write_state():
            self._fade_to_stop_interruption = None
            self.manual_mode, self._manual_from_mic, self._manual_hold_pending, self._next_triggered = previous
            self._fade_to_stop_remember(command, "refused", "restart_fence_unavailable")
            return
        try:
            self._vtt_abort("fade_to_stop")
            for entry in decks.values():
                entry.control.arm()
            stop.started = time.monotonic()
            stop.source_id = GLib.timeout_add(POLL_MS, self._fade_to_stop_poll, stop)
        except Exception as exc:
            print(f"  Fade to Stop could not arm: {type(exc).__name__}")
            self._fade_to_stop_finish(stop, "unconfirmed", "fade_error")

    def _fade_to_stop_control(self, command):
        stop = self._fade_to_stop_active()
        if stop is None or stop.request_id != command["interruption_id"]:
            self._fade_to_stop_remember(command, "refused", "interruption_changed")
        elif command["attempt_id"] is not None and (
            (command["attempt_id"], command["user_id"]) != (stop.attempt_id, stop.user_id)
            or self.remote_dj_session is not stop.owner_session
        ):
            self._fade_to_stop_remember(command, "refused", "not_interruption_owner")
        elif command["command"] == identity.START_NEXT:
            self._start_next_command({**command, "command": "start_next", "issued_at": command["issued_at_ms"] / 1000.0},
                                     fade_to_stop=stop)
        elif stop.phase == "fading":
            if stop.pending_mode is not None:
                self._fade_to_stop_remember(stop.pending_mode, "cancelled", "superseded")
            stop.pending_mode = command
        else:
            self._fade_to_stop_apply_mode(stop, command)

    def _fade_to_stop_apply_mode(self, stop, command):
        reason = self._fade_to_stop_authorized(command)
        auto = command["command"] == identity.AUTO
        if auto and reason is None and (self._any_mic_live() or self._remote_dj_reconnecting()):
            reason = "live_mic_or_reconnecting"
        release_reason = "explicit_auto" if auto else "manual_reasserted"
        if reason is None and not self._fade_to_stop_release(
                stop, release_reason, resume=auto, superseded=command["user_id"] != stop.user_id):
            reason = "interruption_busy"
        self._fade_to_stop_remember(command, "refused" if reason else "completed", reason,
                                    interruption_id=stop.request_id)

    def _fade_to_stop_release(self, stop, reason, *, resume, superseded=False):
        """Settle the exact hold through the existing transport authority."""
        if stop is None or self._fade_to_stop_active() is not stop or not self._fade_to_stop_can_release(stop):
            return False
        if resume and (self._any_mic_live() or self._remote_dj_reconnecting()):
            return False
        self._fade_to_stop_interruption = None
        self._fade_to_stop_record(stop, "released", reason)
        self._fade_to_stop_recovery_event(stop, "superseded" if superseded else "released", reason)
        # Start Next already owns the newly started occurrence. Explicit
        # Auto uses the existing withheld handoff, including log exhaustion.
        if resume:
            self._manual_hold_pending = not self._live_decks()
            self._set_manual_mode(False)
        return True

    @staticmethod
    def _fade_to_stop_can_release(stop):
        return (stop.phase == "holding" and time.monotonic() >= stop.restore_until
                and not any(d.retirement in {"retiring", "isolation_failed"} for d in stop.decks.values()))

    def _fade_to_stop_recovery_event(self, stop, disposition, reason):
        event = (disposition, reason)
        if event in stop.recovery_events:
            return
        stop.recovery_events.add(event)
        detail = {"request_id": stop.request_id, "disposition": disposition, "reason": reason,
                  "owner_scope": "remote_dj" if stop.attempt_id else "studio"}
        print(f"  Fade to Stop [{stop.request_id}]: {disposition} ({reason})")

        def record():
            emit_event(
                category="engine", title="Fade to Stop " + {
                    "released": {
                        "session_loss": "recovered after session loss",
                        "silence_timeout": "recovered after silence",
                    }.get(reason, "released by operator"),
                    "superseded": "superseded by operator",
                    "deferred": "recovery deferred",
                    "unconfirmed": "recovery unconfirmed",
                }[disposition],
                level="warning" if disposition == "unconfirmed" else "info", detail=detail,
                dedupe_key=f"engine|fade_to_stop|{stop.request_id}|{disposition}|{reason}",
            )
            return False

        # Persist only meaningful transitions, away from meter processing.
        GLib.idle_add(record)

    def _fade_to_stop_reset_meter(self):
        stop = self._fade_to_stop_active()
        if stop is not None:
            stop.meter_after = time.monotonic()
            stop.meter_last = stop.silent_since = None

    def _fade_to_stop_recovery_ready(self, stop):
        return (
            getattr(self, "running", False) and self._fade_to_stop_active() is stop
            and self.manual_mode and stop.outcome == "completed"
            and self._fade_to_stop_can_release(stop)
            and getattr(self, "_start_next_active", None) is None
        )

    def _fade_to_stop_session_finalized(self, session, attempt_id, slot):
        stop = self._fade_to_stop_active()
        if (stop is None or not getattr(self, "running", False) or stop.attempt_id != attempt_id
                or stop.owner_session is not session or stop.user_id != session.user_id
                or self.remote_dj_session is not None):
            return
        try:
            # The selector is asked to switch before detaching the branch.
            # Its active pad can lag that write on the streaming thread.
            # The closed gate and unlinked remote input prove isolation now.
            isolated = (slot is not None and slot.session is session and slot.remote_gate.get_property("volume") == 0.0
                        and slot.webrtc_pad.get_peer() is None)
        except Exception:
            isolated = False
        if not isolated:
            self._fade_to_stop_recovery_event(stop, "unconfirmed", "session_isolation")
            return
        stop.owner_session = None
        stop.session_loss_pending = True
        # Let the existing teardown path schedule native cleanup first.
        GLib.idle_add(self._fade_to_stop_recover_session_loss, stop)

    def _fade_to_stop_recover_session_loss(self, stop):
        if self._fade_to_stop_active() is not stop or not stop.session_loss_pending:
            return False
        if stop.outcome == "unconfirmed":
            self._fade_to_stop_recovery_event(stop, "unconfirmed", "deck_retirement")
        if self._fade_to_stop_recovery_ready(stop):
            if self._any_mic_live() or self._remote_dj_reconnecting():
                self._fade_to_stop_recovery_event(stop, "deferred", "independent_live_authority")
            else:
                self._fade_to_stop_release(stop, "session_loss", resume=True)
        return False

    def _fade_to_stop_recovery_tick(self, stop):
        if stop.session_loss_pending:
            self._fade_to_stop_recover_session_loss(stop)
        elif self._fade_to_stop_recovery_ready(stop) and stop.silence_policy.enabled:
            last = stop.meter_last[0] if stop.meter_last else stop.meter_after
            if time.monotonic() - last > MAX_SAMPLE_AGE_S and not self._remote_dj_reconnecting():
                self._fade_to_stop_recovery_event(stop, "unconfirmed", "meter_evidence")

    def _fade_to_stop_meter(self, structure, rms, interval_ns):
        stop = self._fade_to_stop_active()
        if (stop is None or stop.session_loss_pending or not stop.silence_policy.enabled
                or not self._fade_to_stop_recovery_ready(stop) or self._remote_dj_reconnecting()):
            if stop is not None and stop.meter_last is not None:
                self._fade_to_stop_reset_meter()
            return
        now = time.monotonic()
        try:
            start = structure.get_value("running-time")
            duration = structure.get_value("duration")
            clock = self.main_pipeline.get_clock()
            running = clock.get_time() - self.main_pipeline.get_base_time()
            end = start + duration
            age = (running - end) / Gst.SECOND
            valid = (
                len(rms) == 2 and all(type(value) in (float, int) and math.isfinite(value) for value in rms)
                and 0 <= start < Gst.CLOCK_TIME_NONE and interval_ns // 2 <= duration <= interval_ns * 3 // 2
                and -interval_ns / Gst.SECOND <= age <= MAX_SAMPLE_AGE_S
            )
        except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
            valid = False
        if not valid:
            stop.meter_last = stop.silent_since = None
            self._fade_to_stop_recovery_event(stop, "unconfirmed", "meter_evidence")
            return
        if now - age - duration / Gst.SECOND < stop.meter_after:
            return
        previous = stop.meter_last
        if previous is None or abs(start - previous[1]) > METER_CONTINUITY_NS or now - previous[0] > MAX_SAMPLE_AGE_S:
            if previous is not None:
                self._fade_to_stop_recovery_event(stop, "unconfirmed", "meter_evidence")
            stop.silent_since = None
        stop.meter_last = now, end
        if max(rms) >= stop.silence_policy.threshold_dbfs:
            stop.silent_since = None
            return
        if stop.silent_since is None:
            stop.silent_since = now, end
        first_time, first_end = stop.silent_since
        timeout = stop.silence_policy.timeout_s
        if now - first_time >= timeout and end - first_end >= timeout * Gst.SECOND:
            stop.silent_since = None
            self._fade_to_stop_recover_silence(stop)

    def _fade_to_stop_recover_silence(self, stop):
        if not self._fade_to_stop_recovery_ready(stop) or self._remote_dj_reconnecting():
            return
        session = self.remote_dj_session
        if self.mic_live or (self._remote_dj_gate_open() and session is not stop.owner_session):
            self._fade_to_stop_recovery_event(stop, "deferred", "independent_live_authority")
            return
        if stop.attempt_id:
            attempt = getattr(session, "connection_attempt", None)
            if (session is None or session is not stop.owner_session or session.user_id != stop.user_id
                    or attempt is None or attempt.attempt_id != stop.attempt_id or attempt.status != "connected"
                    or session.slot_id is None):
                self._fade_to_stop_recovery_event(stop, "unconfirmed", "remote_mic_identity")
                return
            try:
                slot = self.dj_slots[session.slot_id]
                if slot.session is not session:
                    raise ValueError("Remote Mic slot changed")
                if slot.remote_gate.get_property("volume") != 0.0 or session.gate_desired:
                    if not self._remote_dj_user_may_gate(stop.user_id):
                        self._fade_to_stop_recovery_event(stop, "unconfirmed", "remote_mic_authority")
                        return
                    self._remote_dj_force_gate_off(
                        session, stop.attempt_id, reason="fade_to_stop_silence", user_id=stop.user_id,
                    )
                if (self.remote_dj_session is not session or slot.session is not session
                        or slot.remote_gate.get_property("volume") != 0.0 or session.gate_desired):
                    raise ValueError("Remote Mic is not muted")
            except Exception:
                self._fade_to_stop_recovery_event(stop, "unconfirmed", "remote_mic_mute")
                return
        self._fade_to_stop_release(stop, "silence_timeout", resume=True)

    def _fade_to_stop_poll(self, stop):
        if stop is None or self._fade_to_stop_active() is not stop or stop.phase != "fading":
            return False
        elapsed = time.monotonic() - stop.started
        try:
            for entry in stop.decks.values():
                if entry.retirement is not None:
                    continue
                deck, control = entry.deck, entry.control
                if (self.decks.get(deck.slot) is not deck or deck.generation != entry.generation
                        or deck.mixer_pad is not control.pad):
                    self._fade_to_stop_finish(stop, "unconfirmed", "deck_replaced")
                    return False
                if deck.completion_claimed:
                    # EOS or a native error already owns the generation. Its
                    # callback uses the same retirement path.
                    continue
                if control.anchor_ns is None:
                    if control.anchor_fade(stop.fade_ms * Gst.MSECOND,
                                           fallback_to_clock=elapsed >= ANCHOR_WAIT_SECONDS):
                        stop.fade_ends_at = time.time() + stop.fade_ms / 1000.0
                if control.at_silence() and deck.claim_completion("fade_to_stop"):
                    self._fade_to_stop_retire(stop, entry)
            if stop.phase == "fading" and elapsed >= stop.fade_ms / 1000 + COMPLETION_EXTRA_SECONDS:
                self._fade_to_stop_finish(stop, "unconfirmed", "fade_deadline")
        except Exception as exc:
            print(f"  Fade to Stop lifecycle failed: {type(exc).__name__}")
            self._fade_to_stop_finish(stop, "unconfirmed", "fade_error")
        return stop.phase == "fading"

    def _fade_to_stop_retire(self, stop, entry):
        entry.retirement = "retiring"

        def retired():
            if self._fade_to_stop_active() is not stop or stop.phase != "fading":
                return
            deck = entry.deck
            if self.decks.get(deck.slot) is deck or not deck.detached_from_mixer:
                entry.retirement = "isolation_failed"
            elif getattr(deck, "terminal_duration_persisted", None) is False:
                entry.retirement = "accounting_unconfirmed"
            else:
                entry.retirement = deck.completion_reason or "retired"
            if all(d.retirement not in (None, "retiring") for d in stop.decks.values()):
                reasons = {d.retirement for d in stop.decks.values()}
                if reasons <= {"fade_to_stop", "eos", "eos_deferred"}:
                    self._fade_to_stop_finish(stop, "completed")
                else:
                    self._fade_to_stop_finish(stop, "unconfirmed", "deck_retirement_failed")

        self._retire_deck_respecting_gated_seek(entry.deck, on_retired=retired)

    def _fade_to_stop_clear_timer(self, stop):
        if stop.source_id is not None:
            source = GLib.MainContext.default().find_source_by_id(stop.source_id)
            if source is not None and not source.is_destroyed():
                source.destroy()
            stop.source_id = None

    def _fade_to_stop_finish(self, stop, outcome, reason=None):
        if self._fade_to_stop_active() is not stop or stop.phase != "fading":
            return
        self._fade_to_stop_clear_timer(stop)
        stop.phase = "holding"
        stop.meter_after = time.monotonic()
        stop.outcome, stop.reason = outcome, reason
        self._next_triggered = False
        if outcome != "completed":
            for entry in stop.decks.values():
                if (self.decks.get(entry.deck.slot) is entry.deck and entry.deck.generation == entry.generation
                        and entry.deck.mixer_pad is entry.control.pad and entry.control.anchor_gain is not None):
                    try:
                        if entry.control.ramp_to_gain(RESTORE_MS * Gst.MSECOND, entry.control.anchor_gain):
                            stop.restore_until = time.monotonic() + RESTORE_MS / 1000
                        else:
                            entry.retirement = "isolation_failed"
                    except Exception as exc:
                        print(f"  Fade to Stop could not restore pad gain: {type(exc).__name__}")
                        entry.retirement = "isolation_failed"
        # A long Manual hold needs only evidence identities. In particular it
        # must not retain a detached mixer pad and its controller or decoder.
        for entry in stop.decks.values():
            entry.deck = None
            entry.control = None
        self._fade_to_stop_record(stop, outcome, reason)
        pending, stop.pending_mode = stop.pending_mode, None
        if pending is not None:
            self._fade_to_stop_apply_mode(stop, pending)
        self._fade_to_stop_recover_session_loss(stop)

    def _fade_to_stop_record(self, stop, outcome, reason):
        self._fade_to_stop_remember(
            {"request_id": stop.request_id, "client_request_id": stop.client_request_id, "command": identity.STOP},
            outcome, reason, decks=[
                {"slot": slot, "log_item_id": entry.log_item_id, "generation": entry.generation,
                 "termination": entry.retirement}
                for slot, entry in stop.decks.items()
            ],
        )

    def _fade_to_stop_shutdown(self):
        stop = self._fade_to_stop_active()
        if stop is not None:
            self._fade_to_stop_clear_timer(stop)
            if stop.pending_mode is not None:
                self._fade_to_stop_remember(stop.pending_mode, "cancelled", "engine_stopped")
                stop.pending_mode = None
            stop.phase = "cancelled"
            self._fade_to_stop_record(stop, "cancelled", "engine_stopped")

    def _fade_to_stop_state(self):
        stop = self._fade_to_stop_active()
        reason = self._fade_to_stop_availability()
        return {
            "version": 1,
            "available": reason is None,
            "reason": reason,
            "active": None if stop is None else {
                "request_id": stop.request_id, "client_request_id": stop.client_request_id,
                "engine_instance": stop.engine_instance,
                "phase": stop.phase, "owner_scope": "remote_dj" if stop.attempt_id else "studio",
                "owner_browser_key": hashlib.sha256(stop.attempt_id.encode()).hexdigest()[:32]
                if stop.attempt_id else None,
                "outcome": stop.outcome, "reason": stop.reason,
                "fade_ms": stop.fade_ms, "accepted_at": stop.accepted_at,
                "fade_ends_at": stop.fade_ends_at,
                "pending_mode": stop.pending_mode["command"] if stop.pending_mode else None,
                "pending_request_id": stop.pending_mode["request_id"] if stop.pending_mode else None,
            },
            "recent": list(getattr(self, "_fade_to_stop_recent", ())),
        }
