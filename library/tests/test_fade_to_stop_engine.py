"""Fade to Stop through the existing native mixer and PostgreSQL ledger."""
from dataclasses import replace
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.test import SimpleTestCase
from django.utils import timezone
from gi.repository import Gst

from library.models import PlayEvent
from library.services import fade_to_stop_identity as identity
from library.services.fade_to_stop_policy import SilenceRecovery
from library.tests._transport_harness import (
    RATE, TransportHarness, live_decks_expected, patch_voicetracks, pump, running_seconds,
    start_next_command, wait_until,
)
from library.tests import test_start_next_accounting_2_23 as ledger


def command(engine, action=identity.STOP, *, fade_ms=250, release_manual=False, user_id=1,
            attempt_id=None, issued_at_ms=None, silence_recovery=SilenceRecovery(), **overrides):
    stop = engine._fade_to_stop_active()
    body = {
        "action": action, "engine_instance": engine._engine_session_id,
        "client_request_id": uuid4().hex, "expected": live_decks_expected(engine),
        **overrides,
    }
    if action != identity.STOP and "interruption_id" not in body:
        body["interruption_id"] = stop.request_id
    if attempt_id is not None:
        body["attempt_id"] = attempt_id
    return identity.build_command(body, user_id=user_id, issued_at_ms=issued_at_ms or int(time.time() * 1000),
                                  fade_ms=fade_ms, release_manual=release_manual, silence_recovery=silence_recovery)


def airborne(engine, slot):
    deck = engine.decks[slot]
    if deck is None or not deck.media_buffer_count:
        return False
    now = timezone.now()
    deck.log_item.played_at = now
    deck.activate_duration_segment(now, "fixture_first_audio")
    return True


class FadeToStopNativeTests(SimpleTestCase):
    def setUp(self):
        self.h = TransportHarness(self, appsink=True)
        self.engine = self.h.engine
        self.engine._write_state = Mock(return_value=True)
        self.engine._remote_dj_user_has = Mock(return_value=True)
        patch_voicetracks(self)
        self.h.queue({"id": 1, "seconds": 8, "freq": 400}, {"id": 2, "seconds": 8, "freq": 700},
                     {"id": 3, "seconds": 8, "freq": 500})
        self.h.play()

    def start(self, slot):
        self.engine._start_next_track(slot=slot)
        self.assertTrue(wait_until(lambda: airborne(self.engine, slot), 4.0))
        return self.engine.decks[slot]

    def send(self, *args, **kwargs):
        data = command(self.engine, *args, **kwargs)
        self.engine._dispatch_engine_command(data)
        return data

    def settled(self):
        self.assertTrue(wait_until(
            lambda: self.engine._fade_to_stop_active() is None
            or self.engine._fade_to_stop_active().phase != "fading", 5.0,
        ), self.engine._fade_to_stop_state())

    def last(self):
        return self.engine._fade_to_stop_state()["recent"][0]

    def add_live_input(self):
        tone = Gst.ElementFactory.make("audiotestsrc")
        tone.set_property("freq", 900.0)
        tone.set_property("volume", 0.15)
        tone.set_property("is-live", True)
        caps = Gst.ElementFactory.make("capsfilter")
        caps.set_property("caps", Gst.Caps.from_string(f"audio/x-raw,rate={RATE},channels=2"))
        for element in (tone, caps):
            self.engine.main_pipeline.add(element)
        self.assertTrue(tone.link(caps))
        self.assertEqual(caps.get_static_pad("src").link(self.engine.master_mixer.request_pad_simple("sink_%u")),
                         Gst.PadLinkReturn.OK)
        caps.sync_state_with_parent()
        tone.sync_state_with_parent()
        return tone

    def test_two_native_decks_fade_from_relative_gain_and_independent_live_input_survives(self):
        live = self.add_live_input()
        outgoing, incoming = self.start("A"), self.start("B")
        outgoing.mixer_pad.set_property("volume", 0.75)
        incoming.mixer_pad.set_property("volume", 0.30)
        self.engine.duck_gain.set_property("volume", 0.55)
        self.engine.mic_live = True
        def live_tones_present():
            now = running_seconds(self.engine)
            return all((self.h.tone_level(now - 0.16, now - 0.03, hz) or 0) > level
                       for hz, level in ((400, 0.08), (700, 0.03), (900, 0.1)))

        self.assertTrue(wait_until(live_tones_present, 4.0), "the program and independent tones must be audible before the command")
        pump(0.25)
        before = running_seconds(self.engine)
        press = self.send(fade_ms=700)
        stop = self.engine._fade_to_stop_active()
        self.assertEqual(stop.request_id, press["request_id"])
        self.assertTrue(self.engine.manual_mode)
        self.assertFalse(self.engine._manual_from_mic)
        self.assertTrue(incoming.volume_control.owns_pad_binding())
        self.assertTrue(outgoing.volume_control.owns_pad_binding())
        controls = {slot: entry.control for slot, entry in stop.decks.items()}
        self.settled()
        pump(0.2)
        after = running_seconds(self.engine)
        self.assertEqual(stop.outcome, "completed")
        self.assertEqual(self.h.claims, [1, 2])
        self.assertEqual(self.h.occupants(), {"A": None, "B": None})
        self.assertEqual(len(self.engine.mixer.sinkpads), 0)
        self.assertTrue(all(entry.deck is None and entry.control is None for entry in stop.decks.values()))
        self.assertAlmostEqual(self.engine.duck_gain.get_property("volume"), 0.55)
        self.assertAlmostEqual(live.get_property("volume"), 0.15)
        self.assertTrue(self.engine.mic_live)
        for slot, freq, first_gain in (("A", 400, 0.75), ("B", 700, 0.30)):
            control = controls[slot]
            self.assertAlmostEqual(control.anchor_gain, first_gain, places=5)
            self.assertEqual(control.end_ns - control.anchor_ns, 700 * Gst.MSECOND)
            tone_before = self.h.tone_level(before - 0.16, before - 0.03, freq)
            tone_after = self.h.tone_level(after - 0.13, after - 0.03, freq)
            # Each mixer pad has its own timestamp offset. Require a sustained
            # ramp in the program samples, independently of that offset.
            during = [level for timestamp, level in self.h.tone_series(freq) if before <= timestamp < after]
            intermediate = [level for level in during if tone_before * 0.2 < level < tone_before * 0.8]
            print(f"FADE_AUDIO {slot} initial_gain={first_gain} before={tone_before:.4f} "
                  f"intermediate_10ms_buffers={len(intermediate)} peak={max(during):.4f} after={tone_after:.4f}")
            self.assertGreater(tone_before, 0.025)
            self.assertGreaterEqual(len(intermediate), 8)
            self.assertLess(max(during), tone_before * 1.08)
            self.assertLess(tone_after, tone_before * 0.03)
        live_before = self.h.tone_level(before - 0.16, before - 0.03, 900)
        live_after = self.h.tone_level(after - 0.13, after - 0.03, 900)
        self.assertGreater(live_before, 0.1)
        self.assertAlmostEqual(live_after, live_before, delta=0.012)
        print(f"LIVE_AUDIO before={live_before:.4f} after={live_after:.4f}")
        self.assertEqual({event[2] for event in self.h.duration_closes}, {"fade_to_stop"})
        self.send(identity.AUTO)
        self.assertEqual(self.last()["reason"], "live_mic_or_reconnecting")
        self.assertEqual(self.h.claims, [1, 2])
        self.engine.mic_live = False
        with patch("library.services.engine.DuckingConfig.load",
                   return_value=SimpleNamespace(ptt_auto_manual_enabled=True)):
            self.engine._apply_mic_mode_hold()
        self.assertTrue(self.engine.manual_mode)
        self.assertIs(self.engine._fade_to_stop_active(), stop)

    def test_auto_releases_once_and_old_callback_cannot_affect_new_interruption(self):
        self.start("A")
        first = self.send()
        original = self.engine._fade_to_stop_active()
        self.engine._dispatch_engine_command(first)
        self.engine._start_next_track()
        self.engine._dispatch_engine_command(start_next_command(self.engine))
        self.assertEqual(self.engine._start_next_state()["recent"][0]["reason"], "busy_fade_to_stop")
        self.settled()
        self.assertEqual(self.h.claims, [1])
        auto = self.send(identity.AUTO)
        self.engine._dispatch_engine_command(auto)
        self.assertEqual(self.h.claims, [1, 2])
        self.assertFalse(self.engine.manual_mode)
        live = self.engine._live_decks()[0]
        self.assertTrue(wait_until(lambda: airborne(self.engine, live.slot), 4.0))
        second = self.send()
        newer = self.engine._fade_to_stop_active()
        self.assertFalse(self.engine._fade_to_stop_poll(original))
        self.assertFalse(self.engine._fade_to_stop_poll(replace(newer)))
        self.assertFalse(self.engine._fade_to_stop_release(replace(newer), "stale_callback", resume=True))
        self.assertEqual(newer.request_id, second["request_id"])
        self.settled()
        self.assertEqual(self.h.claims, [1, 2])

    def test_manual_start_next_both_policies_and_newer_mode_decision(self):
        self.engine._set_manual_mode(True)
        self.start("A")
        self.send()
        self.settled()
        self.send(identity.START_NEXT, release_manual=False)
        self.assertTrue(self.engine.manual_mode)
        self.assertIsNone(self.engine._fade_to_stop_active())
        deck = self.engine._live_decks()[0]
        self.assertTrue(wait_until(lambda: airborne(self.engine, deck.slot), 4.0))
        self.send()
        self.settled()
        self.send(identity.START_NEXT, release_manual=True)
        self.assertFalse(self.engine.manual_mode)
        self.assertIsNone(self.engine._fade_to_stop_active())
        deck = self.engine._live_decks()[0]
        self.assertTrue(wait_until(lambda: airborne(self.engine, deck.slot), 4.0))
        self.send()
        self.send(identity.AUTO)
        self.send(identity.MANUAL, user_id=2)
        self.settled()
        self.assertIsNone(self.engine._fade_to_stop_active())
        self.assertTrue(self.engine.manual_mode)
        self.assertEqual(self.h.claims, [1, 2, 3])
        self.assertIn("superseded", {row["reason"] for row in self.engine._fade_to_stop_state()["recent"]})

    def test_natural_eos_is_not_accounted_as_fade_or_followed_by_replacement(self):
        self.h.queue({"id": 1, "seconds": 0.5}, {"id": 2, "seconds": 8})
        self.start("A")
        self.send(fade_ms=10000)
        self.settled()
        self.assertEqual(self.h.duration_closes[-1][2], "eos")
        self.assertEqual(self.last()["outcome"], "completed")
        self.assertEqual(self.h.claims, [1])

    def test_refusal_does_not_consume_prepared_paused_protected_or_mismatched_deck(self):
        self.send()
        self.assertEqual(self.last()["reason"], "nothing_playing")
        deck = self.start("A")
        self.send(engine_instance="different-engine")
        self.assertEqual(self.last()["reason"], "engine_restarted")
        self.send(issued_at_ms=int(time.time() * 1000) - 8000)
        self.assertEqual(self.last()["reason"], "stale_command")
        for invalid in (249, 10001):
            data = command(self.engine, fade_ms=invalid)
            self.assertEqual(self.engine._fade_to_stop_command(data), "malformed")
        self.send(expected={"live_decks": [{"slot": "A", "log_item_id": 1, "generation": deck.generation + 1}]})
        self.assertEqual(self.last()["reason"], "target_changed")
        for field, value, reason in (
            ("paused", True, "paused_deck"), ("gated_seek", {}, "busy_seek"),
            ("admission_state", "preparing", "deck_not_audible"),
            ("admission_state", "failed", "deck_not_audible"),
        ):
            with self.subTest(reason=reason), patch.object(deck, field, value):
                self.send()
                self.assertEqual(self.last()["reason"], reason)
        with patch.object(self.engine, "_vtt_item_role", return_value="urgent"):
            self.send()
        self.assertEqual(self.last()["reason"], "protected_program")
        self.engine._write_state.return_value = False
        self.send()
        self.assertEqual(self.last()["reason"], "restart_fence_unavailable")
        self.assertFalse(self.engine.manual_mode)
        self.assertIsNone(self.engine._fade_to_stop_active())
        self.assertEqual(self.h.claims, [1])
        self.assertEqual(deck.mixer_pad.get_property("volume"), 1.0)

    def test_exact_session_binding_and_proof_and_independent_takeover(self):
        self.start("A")
        session = SimpleNamespace(user_id=1, slot_id=0,
                                  connection_attempt=SimpleNamespace(attempt_id="a" * 32, status="connected"))
        self.engine.remote_dj_session = session
        self.engine._any_mic_live = lambda: False
        self.engine._remote_dj_user_has.return_value = False
        self.send(attempt_id="a" * 32)
        self.assertEqual(self.last()["reason"], "not_authorized")
        self.engine._remote_dj_user_has.return_value = True
        self.send(attempt_id="b" * 32)
        self.assertEqual(self.last()["reason"], "not_current_session")
        forged = command(self.engine, attempt_id="a" * 32)
        forged["fade_ms"] = 300
        self.assertEqual(self.engine._fade_to_stop_command(forged), "malformed")
        self.send(attempt_id="a" * 32)
        self.settled()
        session.connection_attempt.attempt_id = "b" * 32
        self.send(identity.AUTO, attempt_id="a" * 32)
        self.assertEqual(self.last()["reason"], "not_current_session")
        self.send(identity.AUTO, attempt_id="b" * 32)
        self.assertEqual(self.last()["reason"], "not_interruption_owner")
        self.send(identity.AUTO, user_id=2)
        self.assertFalse(self.engine.manual_mode)
        self.assertEqual(self.h.claims, [1, 2])

    def test_unconfirmed_controller_never_retired_a_non_silent_deck(self):
        deck = self.start("A")
        deck.mixer_pad.set_property("volume", 0.4)
        self.send(fade_ms=1000)
        stop = self.engine._fade_to_stop_active()
        control = stop.decks["A"].control
        with patch.object(control, "anchor_fade", return_value=False):
            stop.started -= 3
            self.assertFalse(self.engine._fade_to_stop_poll(stop))
        self.assertEqual((stop.outcome, stop.reason), ("unconfirmed", "fade_deadline"))
        self.assertEqual(self.h.claims, [1])
        self.assertFalse(self.h.duration_closes)
        self.assertAlmostEqual(deck.mixer_pad.get_property("volume"), 0.4)
        self.assertTrue(self.engine.manual_mode)

    def test_all_release_paths_use_the_existing_exhausted_log_handoff(self):
        self.h.queue({"id": 1, "seconds": 8})
        self.start("A")
        self.send()
        self.settled()
        self.send(identity.AUTO)
        self.assertEqual(self.h.on_log_exhausted_calls, ["A"])
        self.assertEqual(self.h.claims, [1])
        self.assertFalse(self.engine._manual_hold_pending)


class FadeToStopLedgerTests(ledger.PlaybackAccountingFixture):
    occurrences = ledger.StartNextLedgerTests.occurrences
    aired = ledger.StartNextLedgerTests.aired
    segments = ledger.StartNextLedgerTests.segments

    def test_real_ledger_preserves_aired_rows_and_the_next_unclaimed_occurrence(self):
        self.h = TransportHarness(self)
        self.engine = self.h.engine
        for name in ("_claim_playback_occurrence", "_schedule_occurrence_air_start_from_probe",
                     "_persist_deck_duration", "_schedule_continuation_segment_start"):
            self.engine.__dict__.pop(name)
        one, two, three = self.occurrences(3)
        self.h.play()
        for slot, item in (("A", one), ("B", two)):
            self.engine._start_next_track(slot=slot)
            self.assertTrue(wait_until(lambda: self.aired(item), 5.0))
        self.engine._write_state = Mock(return_value=True)
        self.engine._remote_dj_user_has = Mock(return_value=True)
        self.engine._dispatch_engine_command(command(self.engine))
        self.assertTrue(wait_until(lambda: self.engine._fade_to_stop_active().phase == "holding", 4.0))
        self.assertEqual(self.engine._fade_to_stop_active().outcome, "completed")
        self.assertEqual(PlayEvent.objects.count(), 2)
        for item in (one, two):
            item.refresh_from_db()
            self.assertIsNotNone(item.played_at)
            self.assertEqual(item.track.play_count, 1)
            segment = self.segments(item)[-1]
            self.assertEqual((segment.termination_reason, segment.evidence_state), ("fade_to_stop", "complete"))
            self.assertGreater(segment.confirmed_duration_seconds, 0)
            self.assertIsNotNone(segment.ended_at)
        three.refresh_from_db()
        self.assertIsNone(three.playback_claimed_at)
        self.engine._dispatch_engine_command(command(self.engine, identity.AUTO))
        self.assertTrue(wait_until(lambda: self.aired(three), 5.0))
        self.assertEqual(PlayEvent.objects.count(), 3)

    def test_exact_restart_fence_has_no_modern_or_legacy_resume_candidate(self):
        from library.services.engine import PlaybackEngine

        engine = object.__new__(PlaybackEngine)
        interrupted = {"slot": "A", "track_id": 1, "log_item_id": 7, "generation": 2,
                       "actually_playing": True, "resume_excluded": True, "position": 23.0}
        decks = {"A": interrupted, "B": None}
        self.assertIsNone(engine._build_resume_state(decks, captured_at=time.time(), transport="PLAYING"))
        self.assertEqual(engine._legacy_resume_candidate({"decks": decks}), (None, []))
