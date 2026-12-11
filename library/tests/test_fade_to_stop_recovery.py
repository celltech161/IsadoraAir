"""Recovery uses the native transport, Remote DJ lifecycle and program meter."""
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from gi.repository import Gst

from library.services import engine as engine_module, fade_to_stop_identity as identity
from library.services.fade_to_stop_policy import SilenceRecovery
from library.services.remote_dj_connection import (
    END_AUTHORIZATION_REVOKED, END_FAILED, END_SIGNALING_CLOSED, FAILURE_ICE_STATE, RemoteDJConnectionAttempt,
)
from library.tests._transport_harness import RATE, TransportHarness, patch_voicetracks, pump, wait_until
from library.tests.test_fade_to_stop_engine import airborne, command

INTERVAL = engine_module.LEVEL_INTERVAL_MS * Gst.MSECOND


class RecoveryFixture(SimpleTestCase):
    program_meter = False

    def setUp(self):
        self.h = TransportHarness(self, program_meter=self.program_meter)
        self.engine = self.h.engine
        self.engine._write_state = Mock(return_value=True)
        self.engine._remote_dj_user_has = Mock(return_value=True)
        self.engine._remote_dj_server = None
        self.engine._apply_talk_ducking = Mock()
        self.events = self.enterContext(patch("library.services.fade_to_stop.emit_event"))
        self.enterContext(patch.object(engine_module.DuckingConfig, "load",
                                     return_value=SimpleNamespace(ptt_auto_manual_enabled=True)))
        self.enterContext(patch.object(engine_module, "LEVELS_PATH", self.h.root / "levels.json"))
        self.enterContext(patch.object(engine_module, "LEVELS_TMP_PATH", self.h.root / "levels.tmp"))
        patch_voicetracks(self)
        self.h.queue({"id": 1}, {"id": 2}, {"id": 3})
        self.h.play()

    def start(self):
        self.engine._start_next_track(slot="A")
        self.assertTrue(wait_until(lambda: airborne(self.engine, "A")))

    def stop(self, *, session=None, policy=SilenceRecovery(), fade_ms=250, settle=True):
        attempt = session.connection_attempt.attempt_id if session else None
        self.engine._dispatch_engine_command(command(
            self.engine, attempt_id=attempt, fade_ms=fade_ms, silence_recovery=policy,
        ))
        stop = self.engine._fade_to_stop_active()
        self.assertIsNotNone(stop)
        if settle:
            self.assertTrue(wait_until(lambda: stop.phase == "holding"))
            self.assertEqual(stop.outcome, "completed")
        return stop

    def remote(self, name, *, keyed=False):
        session = engine_module.RemoteDJSession()
        session.connection_attempt = RemoteDJConnectionAttempt(name * 24, int(time.time() * 1000))
        session.connection_attempt.record("peer_connected")
        session.user_id = 1
        session.slot_id = 0
        session.gate_desired = keyed
        gate = Gst.ElementFactory.make("volume")
        gate.set_property("volume", float(keyed))
        selector = Gst.ElementFactory.make("input-selector")
        silence, remote = (selector.request_pad_simple("sink_%u") for _ in range(2))
        pipeline = self.engine.main_pipeline
        for element in (selector, gate):
            pipeline.add(element)
        self.assertTrue(selector.link(gate) and gate.link(self.engine.master_mixer))
        for pad in (silence, remote):
            source = Gst.ElementFactory.make("audiotestsrc")
            source.set_property("wave", "silence")
            source.set_property("is-live", True)
            pipeline.add(source)
            self.assertEqual(source.get_static_pad("src").link(pad), Gst.PadLinkReturn.OK)
            if pad == remote:
                session.elements.append(source)
            source.sync_state_with_parent()
        gate.sync_state_with_parent()
        selector.sync_state_with_parent()
        selector.set_property("active-pad", remote)
        self.addCleanup(self.engine._remote_dj_teardown_coordinator().stop)
        self.engine.dj_slots = [SimpleNamespace(
            session=session, slot_id=0, remote_gate=gate, selector=selector,
            silence_pad=silence, webrtc_pad=remote, teardown=None,
        )]
        self.engine.remote_dj_session = session
        return session, gate

    def assert_release(self, stop, reason, claims):
        self.assertIsNone(self.engine._fade_to_stop_active())
        self.assertFalse(self.engine.manual_mode)
        self.assertEqual(self.h.claims, claims)
        self.assertEqual(sum(event["outcome"] == "released" and event["reason"] == reason
                             and event["request_id"] == stop.request_id
                             for event in self.engine._fade_to_stop_state()["recent"]), 1)


class DefinitiveLossTests(RecoveryFixture):
    def test_explicit_disconnect_after_hold_with_silence_disabled_waits_for_studio_mic(self):
        self.start()
        session, gate = self.remote("a", keyed=True)
        stop = self.stop(session=session, policy=SilenceRecovery(enabled=False))
        self.engine.mic_live = True
        self.engine._remote_dj_session_stop(session.connection_attempt.attempt_id, END_SIGNALING_CLOSED)
        pump(0.1)
        self.assertEqual(gate.get_property("volume"), 0)
        self.assertIs(self.engine._fade_to_stop_active(), stop)
        self.assertIn(("deferred", "independent_live_authority"), stop.recovery_events)
        self.assertEqual(self.h.claims, [1])
        self.engine.mic_live = False
        self.engine._fade_to_stop_recovery_tick(stop)
        self.engine._fade_to_stop_recovery_tick(stop)
        self.assert_release(stop, "session_loss", [1, 2])

    def test_revocation_during_fade_is_deferred_and_exhaustion_is_owned_once(self):
        self.h.queue({"id": 1})
        self.start()
        session, gate = self.remote("a", keyed=True)
        stop = self.stop(session=session, settle=False, fade_ms=600)
        with patch("library.services.engine._close_old_connections"), patch(
            "django.contrib.auth.get_user_model",
        ) as user_model:
            user_model.return_value.objects.filter.return_value.first.return_value = None
            self.assertTrue(self.engine._remote_dj_authorization_tick())
        self.assertEqual(session.connection_attempt.end_reason, END_AUTHORIZATION_REVOKED)
        self.assertEqual(gate.get_property("volume"), 0)
        self.assertTrue(stop.session_loss_pending)
        self.assertEqual(stop.phase, "fading")
        self.assertEqual(self.h.on_log_exhausted_calls, [])
        self.assertTrue(wait_until(lambda: self.engine._fade_to_stop_active() is None))
        self.assert_release(stop, "session_loss", [1])
        self.assertEqual(len(self.h.on_log_exhausted_calls), 1)

    def test_transient_reconnect_terminal_failure_and_stale_attempt(self):
        self.start()
        session, gate = self.remote("a", keyed=True)
        stop = self.stop(session=session)
        with patch.object(engine_module.RemoteDJConfig, "load", return_value=SimpleNamespace(reconnect_grace_seconds=15)):
            self.assertTrue(self.engine._remote_dj_begin_recovery(session, reason="transport_disconnected"))
        self.assertEqual(gate.get_property("volume"), 0)
        self.engine._fade_to_stop_recovery_tick(stop)
        self.assertIs(self.engine._fade_to_stop_active(), stop)
        self.assertFalse(stop.session_loss_pending)
        self.assertTrue(self.engine._remote_dj_complete_recovery(session, trigger="transport_connected"))
        self.assertEqual(gate.get_property("volume"), 1)
        self.engine._remote_dj_fail_active_session(FAILURE_ICE_STATE, "fixture terminal failure")
        self.assertTrue(wait_until(lambda: self.engine._fade_to_stop_active() is None))
        self.assertEqual(session.connection_attempt.end_reason, END_FAILED)
        self.assert_release(stop, "session_loss", [1, 2])
        new, new_gate = self.remote("b", keyed=True)
        deck = self.engine._live_decks()[0]
        self.assertTrue(wait_until(lambda: airborne(self.engine, deck.slot)))
        replacement = self.stop(session=new)
        self.engine._remote_dj_session_stop(session.connection_attempt.attempt_id)
        self.engine._fade_to_stop_recover_session_loss(stop)
        self.engine._fade_to_stop_recover_silence(stop)
        self.assertIs(self.engine._fade_to_stop_active(), replacement)
        self.assertEqual(new_gate.get_property("volume"), 1)
        self.assertEqual(self.h.claims, [1, 2])

    def test_ordinary_manual_survives_disconnect(self):
        session, gate = self.remote("a", keyed=True)
        self.engine._set_manual_mode(True)
        self.engine._remote_dj_session_stop(session.connection_attempt.attempt_id)
        pump(0.1)
        self.assertTrue(self.engine.manual_mode)
        self.assertIsNone(self.engine._fade_to_stop_active())
        self.assertEqual(gate.get_property("volume"), 0)
        self.assertEqual(self.h.claims, [])

    def test_unconfirmed_deck_retirement_does_not_recover(self):
        self.start()
        session, _ = self.remote("a")
        stop = self.stop(session=session, settle=False)
        self.engine._remote_dj_session_stop(session.connection_attempt.attempt_id)
        self.engine._fade_to_stop_finish(stop, "unconfirmed", "fade_error")
        pump(0.1)
        self.assertIn(("unconfirmed", "deck_retirement"), stop.recovery_events)
        self.assertIs(self.engine._fade_to_stop_active(), stop)
        self.assertEqual(self.h.claims, [1])


class DeterministicMeterTests(RecoveryFixture):
    def feed(self, start, count, rms=(-60.0, -60.0), *, age=0.02, jump_wall=False):
        clock = Mock()
        for index in range(start, start + count):
            media = index * INTERVAL
            running = media + INTERVAL + round(age * Gst.SECOND)
            clock.get_time.return_value = running
            pipe = SimpleNamespace(get_clock=lambda: clock, get_base_time=lambda: 0)
            stamp = {"running-time": media, "duration": INTERVAL}
            with patch.object(self.engine, "main_pipeline", pipe), patch(
                "library.services.fade_to_stop.time.monotonic", return_value=100 + running / Gst.SECOND,
            ), patch("library.services.fade_to_stop.time.time", return_value=index % 10 if jump_wall else 1000):
                self.engine._fade_to_stop_meter(SimpleNamespace(get_value=stamp.__getitem__), rms, INTERVAL)

    def fixture_meter(self, policy=SilenceRecovery(timeout_s=5), *, settle=True, session=None):
        self.start()
        stop = self.stop(policy=policy, settle=settle, session=session)
        stop.meter_after = 100
        self.addCleanup(pump, 0.02)
        # The synthetic clock qualifies the meter algorithm. Actual
        # post-release admission is covered on the live pipeline below.
        self.admit = self.enterContext(patch.object(self.engine, "_start_next_track"))
        return stop

    def test_fade_speech_stereo_threshold_and_invalid_gaps_reset_evidence(self):
        stop = self.fixture_meter(settle=False)
        self.feed(0, 150)
        self.assertIsNone(stop.silent_since)
        self.assertTrue(wait_until(lambda: stop.phase == "holding"))
        stop.meter_after = 100
        self.feed(0, 90)
        self.feed(90, 1, (-65.0, -35.0))
        self.feed(91, 90)
        self.feed(181, 1, (-30.0, -65.0))
        self.feed(182, 90)
        self.feed(272, 1, (float("nan"), -100.0))
        self.feed(273, 90)
        self.feed(363, 1, (-100.0,))
        self.feed(364, 90)
        self.feed(454, 1, age=0.4)
        self.feed(455, 90)
        self.feed(546, 90)  # one entirely missing 50ms sample
        self.assertIs(self.engine._fade_to_stop_active(), stop)
        self.admit.assert_not_called()
        self.feed(636, 15, jump_wall=True)
        self.assert_release(stop, "silence_timeout", [1])
        self.admit.assert_called_once()

    def test_default_and_max_timeout_are_snapshotted_and_disabled_has_no_timer(self):
        stop = self.fixture_meter(policy=SilenceRecovery())
        self.feed(0, 600)
        self.admit.assert_not_called()
        self.feed(600, 3)
        self.assert_release(stop, "silence_timeout", [1])
        self.admit.assert_called_once()

    def test_maximum_policy_and_threshold_changes(self):
        stop = self.fixture_meter(policy=SilenceRecovery(timeout_s=120, threshold_dbfs=-35))
        self.feed(0, 2400, (-40.0, -40.0))
        self.admit.assert_not_called()
        self.feed(2400, 3, (-40.0, -40.0))
        self.assert_release(stop, "silence_timeout", [1])
        self.admit.assert_called_once()

    def test_disabled_watchdog_preserves_manual_hold(self):
        stop = self.fixture_meter(policy=SilenceRecovery(enabled=False, timeout_s=5, threshold_dbfs=-70))
        self.feed(0, 300, (-100.0, -100.0))
        self.assertIsNone(stop.silent_since)
        self.assertIs(self.engine._fade_to_stop_active(), stop)
        self.admit.assert_not_called()

    def test_reconnect_race_then_operator_release_wins(self):
        session, _ = self.remote("a")
        stop = self.fixture_meter(session=session)
        self.feed(0, 98)
        self.assertTrue(session.connection_attempt.mark_reconnecting())
        self.feed(98, 150)
        self.assertIsNone(stop.silent_since)
        self.assertTrue(session.connection_attempt.mark_recovered())
        stop.meter_after = 100  # synthetic monotonic domain
        self.feed(248, 98)
        self.admit.assert_not_called()
        self.engine._dispatch_engine_command(command(self.engine, identity.AUTO))
        self.feed(346, 20)
        self.engine._fade_to_stop_recover_silence(stop)
        self.assert_release(stop, "explicit_auto", [1])
        self.admit.assert_called_once()

    def test_studio_mic_and_unconfirmed_mute_each_prevent_auto(self):
        session, gate = self.remote("a", keyed=True)
        stop = self.fixture_meter(session=session)
        self.engine.mic_live = True
        self.feed(0, 103)
        self.assertIn(("deferred", "independent_live_authority"), stop.recovery_events)
        self.assertTrue(self.engine.mic_live)
        self.assertEqual(gate.get_property("volume"), 1)
        self.admit.assert_not_called()
        self.engine.mic_live = False
        with patch.object(self.engine, "_remote_dj_force_gate_off", return_value=True) as mute:
            self.feed(103, 105)
            mute.assert_called_once()
            self.assertEqual(gate.get_property("volume"), 1)
            self.assertTrue(session.gate_desired)
            self.assertIn(("unconfirmed", "remote_mic_mute"), stop.recovery_events)
            self.assertIs(self.engine._fade_to_stop_active(), stop)
            self.admit.assert_not_called()


class NativeProgramMeterTests(RecoveryFixture):
    program_meter = True

    def right_only_bed(self):
        tone = Gst.ElementFactory.make("audiotestsrc")
        tone.set_property("is-live", True)
        tone.set_property("volume", 0.1)
        caps = Gst.ElementFactory.make("capsfilter")
        caps.set_property("caps", Gst.Caps.from_string(f"audio/x-raw,rate={RATE},channels=1"))
        pan = Gst.ElementFactory.make("audiopanorama")
        pan.set_property("method", "simple")
        pan.set_property("panorama", 1.0)
        for element in (tone, caps, pan):
            self.engine.main_pipeline.add(element)
        self.assertTrue(tone.link(caps) and caps.link(pan))
        pan.get_static_pad("src").link(self.engine.fx_submix.request_pad_simple("sink_%u"))
        for element in (pan, caps, tone):
            self.assertTrue(element.sync_state_with_parent())
        return tone

    def test_actual_stereo_bed_resets_timing_then_keyed_owner_is_muted_before_next_item(self):
        samples = []
        native_meter = self.engine._fade_to_stop_meter

        def observe(structure, rms, interval_ns):
            samples.append((time.monotonic(), rms))
            return native_meter(structure, rms, interval_ns)

        self.engine._fade_to_stop_meter = observe
        tone = self.right_only_bed()
        self.start()
        session, gate = self.remote("a", keyed=True)
        stop = self.stop(session=session, policy=SilenceRecovery(timeout_s=5))
        self.assertTrue(wait_until(lambda: any(left < -80 and right > -40 for _, (left, right) in samples)))
        pump(5.25)
        self.assertEqual(self.h.claims, [1])
        self.assertEqual(gate.get_property("volume"), 1.0)
        self.assertIsNone(stop.silent_since)
        mic_at_admission = []
        normal = self.engine._start_next_track

        def witness(*args, **kwargs):
            mic_at_admission.append((gate.get_property("volume"), session.gate_desired))
            return normal(*args, **kwargs)

        self.engine._start_next_track = witness
        mute_at = time.monotonic()
        tone.set_property("volume", 0.0)
        self.assertTrue(wait_until(lambda: self.engine._fade_to_stop_active() is None, 7.5),
                        {"last": stop.meter_last, "after": stop.meter_after, "events": stop.recovery_events})
        elapsed = time.monotonic() - mute_at
        self.assertGreaterEqual(elapsed, 5.0)
        self.assert_release(stop, "silence_timeout", [1, 2])
        self.assertEqual(mic_at_admission, [(0.0, False)])
        self.assertEqual(session.gate_forced["reason"], "fade_to_stop_silence")
        self.assertEqual(session.gate_generation, 2)
        self.assertIs(self.engine.remote_dj_session, session)
        stereo = next(rms for _, rms in samples if rms[0] < -80 and rms[1] > -40)
        digital_silence = next(rms for _, rms in samples if max(rms) < -80)
        print(f"NATIVE_RECOVERY right_only_rms_dbfs={stereo} silence_rms_dbfs={digital_silence} "
              f"elapsed_to_auto_s={elapsed:.3f} remote_gate_at_admission={mic_at_admission} claims={self.h.claims}")
