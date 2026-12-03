"""2.1-B Release A: event-anchored placement, hold-back, scheduler commands and maximum duration.

All time is synthetic or accelerated. Each PCM frame carries its own sample index,
so an accepted range is checked frame for frame.
"""

import array
import hashlib
import json
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.signing import BadSignature
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from aircheck import admin as aircheck_admin
from aircheck.manual import capture, encoder, estimate, protocol, restart
from aircheck.manual import config as manual_config
from aircheck.manual.authority import CommandConflict
from aircheck.manual.config import (Config, FRAME_BYTES, HOLD_BACK_SECONDS, PRESET_BITRATES, Preset, RING_SECONDS,
                                    STARTUP_BUFFER_SECONDS)
from aircheck.manual.configuration import LiveConfiguration, recording_settings, requested_configuration
from aircheck.manual.pcm import PlacementError, Ring
from aircheck.manual.recorder import Recorder
from aircheck.models import (ManualAircheckConfig, ManualCommandReceipt as Receipt, ManualRecording as Recording,
                            ManualRecordingLeg as Leg)
from aircheck.tests import test_manual_aircheck_m2 as m2
from aircheck.tests.test_manual_aircheck import CollectPCM, FixtureAuthority, RecorderFixture, tone, wait_for
from hardware.models import AudioPipeline

SECOND = 10**9
EPOCH = 1_700_000_000 * SECOND
RATE = 44100
PERIOD = RATE // 10


class Clock:
    """The recorder's clocks, advanced only by the audio a test feeds."""

    monotonic = staticmethod(time.monotonic)      # worker progress stays real

    def __init__(self):
        self.mono = 1000 * SECOND
        self.offset = EPOCH

    def monotonic_ns(self):
        return self.mono

    def time_ns(self):
        return self.mono + self.offset


def numbered(first, frames):
    """Stereo S16LE frames whose four bytes are the frame's own sample index."""
    data = array.array("I", range(first, first + frames))
    return data.tobytes()


class Keep(CollectPCM):
    """Collects the exact encoder input."""

    taken = {}

    def run(self):
        data = self.taken[self.session.recording_id] = bytearray()
        block = self.session.input_block

        def tee():
            part, done = block()
            if part:
                data.extend(part)
            return part, done

        self.session.input_block = tee
        return super().run()


class Gated(Keep):
    """An encoder that takes nothing until released."""

    gate = None

    def run(self):
        self.gate.wait(5)
        return super().run()


class BrokenDrain(Keep):
    """Accepts every frame, then fails while draining."""

    def run(self):
        super().run()
        raise encoder.EncoderError("fixture drain failure")


class OwnedAuthority(FixtureAuthority):
    def start(self, command, actor, arrival, manifest):
        self.opened_by = actor
        return super().start(command, actor, arrival, manifest)

    def opening_authority(self, target):
        if target == self.active:
            return self.opened_by


class PlacedFixture(RecorderFixture):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.enterContext(patch("aircheck.manual.recorder.time", self.clock))
        Keep.taken.clear()
        self.occurrence = str(uuid4())
        self.actor = protocol.scheduler_actor(self.occurrence)

    def make(self, *, pre=0, post=0, rate=RATE, pump=Keep, max_duration=240):
        self.setup_recorder(Config(rate, Preset.FLAC, pre, post, max_duration_minutes=max_duration), pump=pump)
        self.recorder.authority = OwnedAuthority()
        self.period = rate // 10
        self.recorder.generation["granted"]["period"] = self.period
        self.mono_of_zero = self.clock.mono
        return self.recorder

    def anchor(self, sample):
        return {"sample": sample, "htstamp_ns": self.clock.mono, "read_return_ns": self.clock.mono,
                "realtime_ns": self.clock.time_ns()}

    def feed(self, seconds, *, timestamps=True):
        for _ in range(round(seconds * 10)):
            session = self.recorder.active
            if session and session.thread.is_alive() and self.recorder.pump is not Gated:
                wait_for(lambda: session.eof or session.queued_frames <= session.hold_frames + self.rate)
            self.clock.mono += SECOND // 10
            data = numbered(self.position, self.period)
            end = self.position + self.period
            anchor = self.anchor(end)
            if not timestamps:
                del anchor["realtime_ns"]             # monotonic evidence only
            self.recorder.put_nowait(capture.Chunk(self.generation, self.position, self.period, data, anchor))
            self.position = end

    def utc(self, sample, offset=None):
        """The wall instant at which a sample index was heard."""
        return (self.mono_of_zero + sample * SECOND // self.rate
                + (self.clock.offset if offset is None else offset))

    def at(self, seconds, offset=None):
        return self.utc(round(seconds * self.rate), offset)

    def schedule(self, kind, target=None, *, command_id=None, actor=None, **placement):
        return self.recorder.command(command_id or str(uuid4()), kind, target, actor=actor or self.actor,
                                     placement=placement or None)

    def accepted(self, reply):
        self.assertTrue(reply["accepted"], reply)
        return reply["recording_id"]

    def drained(self):
        session = self.recorder.active
        wait_for(lambda: session.released == min(session.next_sample, session.delivered - session.hold_frames))

    def result(self, expected="staged"):
        result = self.complete()
        self.assertEqual(result["state"], expected, result)
        return result

    def assert_frames(self, recording_id, first, end):
        data = bytes(Keep.taken[recording_id])
        self.assertEqual(len(data), (end - first) * FRAME_BYTES)
        self.assertEqual(hashlib.sha256(data).hexdigest(), hashlib.sha256(numbered(first, end - first)).hexdigest())


class PlacementTests(PlacedFixture):
    def test_manual_commands_keep_their_handles_whatever_the_ring_holds(self):
        self.make(pre=5, post=2)
        self.feed(30)
        recording = self.accepted(self.start())
        self.feed(3)
        self.accepted(self.stop(recording))
        self.feed(3)
        result = self.result()
        s = RATE
        self.assert_frames(recording, 25 * s, 35 * s)
        self.assertEqual((result["pre_roll_frames"], result["post_roll_frames"]), (5 * s, 2 * s))
        self.assertEqual((result["start_outcome"], result["stop_outcome"], result["hold_back_seconds"]),
                         (None, None, 0))
        self.assertEqual(result["start_placement"]["method"], "delivered_capture_boundary")

    def test_retroactive_start_inside_the_ring_is_exact_and_uses_its_own_handle(self):
        self.make(pre=7)
        self.feed(100)
        recording = self.accepted(self.schedule("start", at_utc_ns=self.at(40), pre_roll=2, post_roll=0))
        self.accepted(self.schedule("stop", recording))
        result = self.result()
        self.assert_frames(recording, 38 * RATE, 100 * RATE)
        self.assertEqual((result["start_outcome"], result["start_shortfall_frames"], result["pre_roll_frames"]),
                         ("placed", 0, 2 * RATE))
        evidence = result["start_placement"]
        self.assertEqual(evidence["method"], "timestamp_placed_pcm_boundary")
        self.assertEqual((evidence["requested_sample"], evidence["requested_utc_ns"], evidence["extrapolated"]),
                         (40 * RATE, self.at(40), False))
        self.assertEqual(result["first_sample_utc_ns"], self.at(38))

    def test_retroactive_start_outside_the_ring_reports_its_shortfall(self):
        self.make()
        self.feed(150)
        probe = self.recorder.probe_start(self.at(10))
        self.assertEqual((probe["placeable"], probe["shortfall_frames"], probe["retention_margin_seconds"]),
                         (True, 20 * RATE, 0.0))
        recording = self.accepted(self.schedule("start", at_utc_ns=self.at(10), pre_roll=0, post_roll=0))
        self.accepted(self.schedule("stop", recording))
        result = self.result()
        self.assert_frames(recording, 30 * RATE, 150 * RATE)
        self.assertEqual((result["start_outcome"], result["start_shortfall_frames"]), ("shortfall", 20 * RATE))
        self.assertTrue(result["start_placement"]["extrapolated"])

    def test_capture_generation_mismatch_is_refused_without_side_effects(self):
        self.make()
        self.feed(10)
        reply = self.schedule("start", at_utc_ns=self.at(5), generation=str(uuid4()))
        self.assertEqual((reply["accepted"], reply["reason"]), (False, "capture_generation_changed"))
        self.assertIsNone(self.recorder.active)
        recording = self.accepted(self.schedule("start", at_utc_ns=self.at(5), generation=self.generation))
        reply = self.schedule("stop", recording, at_utc_ns=self.at(8), generation=str(uuid4()))
        self.assertEqual((reply["accepted"], reply["reason"]), (False, "capture_generation_changed"))
        self.assertTrue(self.recorder.active.intent_active)

    def test_unverifiable_timestamps_are_refused_rather_than_approximated(self):
        self.make()
        self.feed(10)
        for at, reason in ((self.at(10) + 61 * SECOND, "placement_timestamp_out_of_range"),
                           (self.at(10) - 26 * 3600 * SECOND, "placement_timestamp_out_of_range"),
                           (self.at(20), "placement_start_in_future")):
            reply = self.schedule("start", at_utc_ns=at)
            self.assertEqual((reply["accepted"], reply["reason"]), (False, reason))
        self.clock.mono += 5 * SECOND                       # no audio: the anchors are stale
        reply = self.schedule("start", at_utc_ns=self.at(5))
        self.assertEqual(reply["reason"], "capture_timestamp_stale")
        self.assertIsNone(self.recorder.active)

    def test_audio_without_wall_clock_evidence_cannot_be_placed(self):
        self.make()
        self.feed(10, timestamps=False)
        reply = self.schedule("start", at_utc_ns=self.at(5))
        self.assertEqual((reply["accepted"], reply["reason"]), (False, "capture_timestamp_unavailable"))
        self.accepted(self.start())                         # an arrival Start does not need it

    def test_forward_clock_step_projects_history_with_its_own_offset(self):
        self.make()
        self.feed(30)
        before = self.clock.offset
        self.clock.offset += 10 * SECOND
        self.feed(30)
        reply = self.schedule("start", at_utc_ns=self.at(32, before))   # inside the jumped interval
        self.assertEqual(reply["reason"], "capture_clock_step")
        recording = self.accepted(self.schedule("start", at_utc_ns=self.at(20, before), pre_roll=0, post_roll=0))
        self.accepted(self.schedule("stop", recording))
        result = self.result()
        self.assertEqual(result["accepted_first_sample"], 20 * RATE)    # the newest offset would give 10 s
        self.assertEqual(result["start_placement"]["clock_steps_in_ring"], 1)

    def test_backward_and_unsettled_clock_steps_are_refused(self):
        self.make()
        self.feed(10)
        self.clock.offset -= 2 * SECOND
        reply = self.schedule("start", at_utc_ns=self.at(5))
        self.assertEqual(reply["reason"], "capture_clock_step_unsettled")
        self.feed(5)
        reply = self.schedule("start", at_utc_ns=self.at(12))
        self.assertEqual(reply["reason"], "capture_clock_stepped_backward")

    def test_clock_step_while_a_future_stop_is_pending_is_reported(self):
        self.make()
        self.feed(5)
        recording = self.accepted(self.schedule("start", at_utc_ns=self.at(2), pre_roll=0))
        self.accepted(self.schedule("stop", recording, at_utc_ns=self.at(7), post_roll=0))
        self.clock.offset += SECOND
        self.feed(3)
        result = self.result()
        self.assertEqual(result["stop_outcome"], "clock_stepped")
        self.assert_frames(recording, 2 * RATE, 7 * RATE)

    def test_inconsistent_neighbouring_anchors_are_refused(self):
        ring = Ring(RATE * 10)
        for index, jitter in enumerate((0, SECOND, 0)):
            mono = (index + 1) * SECOND + jitter // 2
            ring.append("g", index * RATE, RATE, bytes(RATE * FRAME_BYTES),
                        {"sample": (index + 1) * RATE, "htstamp_ns": mono, "read_return_ns": mono,
                         "realtime_ns": mono + EPOCH})
        arrival = {"mono_ns": 3 * SECOND, "utc_ns": 3 * SECOND + EPOCH}
        with self.assertRaisesRegex(PlacementError, "capture_timestamp_inconsistent"):
            ring.locate(EPOCH + 2 * SECOND, arrival, RATE, PERIOD, 3)
        with self.assertRaisesRegex(PlacementError, "capture_geometry_unknown"):
            ring.locate(EPOCH + 2 * SECOND, arrival, RATE, 0, 3)

    def test_future_stop_ends_on_the_requested_sample_after_confirmation(self):
        self.make()
        self.feed(10)
        recording = self.accepted(self.schedule("start", at_utc_ns=self.at(5), pre_roll=0))
        self.accepted(self.schedule("stop", recording, at_utc_ns=self.at(15), post_roll=1))
        self.assertTrue(self.recorder.active.stop_boundary.pending)
        self.feed(8)
        result = self.result()
        self.assert_frames(recording, 5 * RATE, 16 * RATE)
        self.assertEqual((result["stop_outcome"], result["stop_overrun_frames"], result["post_roll_frames"]),
                         ("placed", 0, RATE))
        self.assertIsNotNone(result["stop_placement"]["confirmed_by"])

    def test_bounded_retroactive_stop_cuts_exactly_within_hold_back(self):
        self.make()
        self.feed(10)
        recording = self.accepted(self.schedule("start", at_utc_ns=self.at(5), pre_roll=0, hold_back=True))
        self.feed(10)
        self.drained()
        session = self.recorder.active
        self.assertEqual(session.next_sample - session.released, HOLD_BACK_SECONDS * RATE)
        self.assertEqual(self.recorder.status()["hold_back"]["earliest_exact_stop_utc_ns"], self.at(17))
        self.accepted(self.schedule("stop", recording, at_utc_ns=self.at(18), post_roll=0))
        result = self.result()
        self.assert_frames(recording, 5 * RATE, 18 * RATE)
        self.assertEqual((result["stop_outcome"], result["stop_overrun_frames"], result["hold_back_seconds"]),
                         ("placed", 0, HOLD_BACK_SECONDS))

    def test_stop_older_than_hold_back_reports_the_overrun(self):
        for hold, kept in ((True, 17), (False, 20)):
            with self.subTest(hold_back=hold):
                self.make()
                self.feed(10)
                recording = self.accepted(self.schedule("start", at_utc_ns=self.at(5), pre_roll=0, hold_back=hold))
                self.feed(10)
                self.drained()
                self.accepted(self.schedule("stop", recording, at_utc_ns=self.at(10), post_roll=0))
                result = self.result()
                self.assert_frames(recording, 5 * RATE, kept * RATE)
                self.assertEqual((result["stop_outcome"], result["stop_overrun_frames"]),
                                 ("overrun", (kept - 10) * RATE))
                self.assertEqual(result["post_roll_frames"], 0)

    def test_stop_before_the_start_is_clamped_to_the_start(self):
        self.make()
        self.feed(10)
        recording = self.accepted(self.schedule("start", at_utc_ns=self.at(8), pre_roll=0, hold_back=True))
        self.accepted(self.schedule("stop", recording, at_utc_ns=self.at(2), post_roll=1))
        self.feed(2)
        result = self.result()
        self.assertGreaterEqual(result["accepted_end_sample"], result["accepted_first_sample"])
        self.assertEqual(result["stop_placement"]["requested_sample"], 2 * RATE)

    def test_sequential_handoff_accounts_for_every_frame(self):
        self.make()
        self.feed(60)
        first = self.accepted(self.schedule("start", at_utc_ns=self.at(20), pre_roll=0, hold_back=True))
        busy = self.schedule("start", at_utc_ns=self.at(59), actor=protocol.scheduler_actor(uuid4()))
        self.assertEqual((busy["accepted"], busy["reason"]), (False, "manual_recording_busy"))
        self.accepted(self.schedule("stop", first, at_utc_ns=self.at(59), post_roll=0))
        a = self.result()
        second = self.accepted(self.schedule("start", at_utc_ns=self.at(59), pre_roll=0, post_roll=0))
        self.accepted(self.schedule("stop", second))
        b = self.result()
        self.assertEqual(a["accepted_end_sample"], b["accepted_first_sample"])
        self.assert_frames(first, 20 * RATE, 59 * RATE)
        self.assert_frames(second, 59 * RATE, 60 * RATE)

    def test_overlapping_opening_of_the_next_program_is_recovered_from_memory(self):
        self.make()
        self.feed(10)
        first = self.accepted(self.schedule("start", at_utc_ns=self.at(5), pre_roll=0, post_roll=0))
        self.feed(80)                                        # A runs on past B's opening at 50 s
        probe = self.recorder.probe_start(self.at(50))
        self.assertEqual((probe["shortfall_frames"], probe["retention_margin_seconds"]), (0, RING_SECONDS - 40.0))
        self.accepted(self.schedule("stop", first))
        self.result()
        second = self.accepted(self.schedule("start", at_utc_ns=self.at(50), pre_roll=0, post_roll=0))
        self.accepted(self.schedule("stop", second))
        result = self.result()
        self.assertEqual(result["start_shortfall_frames"], 0)
        self.assert_frames(first, 5 * RATE, 90 * RATE)
        self.assert_frames(second, 50 * RATE, 90 * RATE)

    def test_per_command_handles_do_not_change_later_recordings(self):
        self.make(pre=3, post=4)
        self.feed(20)
        first = self.accepted(self.schedule("start", pre_roll=1, post_roll=0))
        self.accepted(self.schedule("stop", first))
        self.assertEqual(self.result()["pre_roll_frames"], RATE)
        second = self.accepted(self.start())
        self.assertEqual((self.recorder.active.config.pre_roll, self.recorder.active.config.post_roll), (3, 4))
        self.accepted(self.stop(second))
        self.feed(5)
        self.assertEqual(self.result()["post_roll_frames"], 4 * RATE)


class BoundsTests(PlacedFixture):
    def test_ring_payload_is_bounded_at_both_native_rates(self):
        for rate, expected in ((44100, 21_168_000), (48000, 23_040_000)):
            ring = Ring(rate * RING_SECONDS)
            block = bytes(16384 * FRAME_BYTES)
            for index in range(RING_SECONDS * rate // 16384 * 3):
                mono = (index + 1) * 16384 * SECOND // rate
                ring.append("g", index * 16384, 16384, block,
                            {"sample": (index + 1) * 16384, "htstamp_ns": mono, "read_return_ns": mono,
                             "realtime_ns": mono + EPOCH})
            self.assertEqual(sum(map(len, ring.blocks)), expected)
            self.assertLessEqual(len(ring.anchors), RING_SECONDS * rate // 16384 + 1)

    def test_a_stalled_encoder_cannot_grow_the_queue_without_bound(self):
        for placed in (False, True):
            with self.subTest(replay=placed):
                Gated.gate = threading.Event()
                self.addCleanup(Gated.gate.set)
                self.make(pre=5, pump=Gated)
                self.feed(130)
                if placed:
                    self.accepted(self.schedule("start", at_utc_ns=self.at(10), pre_roll=0, hold_back=True))
                else:
                    self.accepted(self.start())
                session = self.recorder.active
                replay = (120 if placed else 5) * RATE
                self.assertEqual(session.replay_end - session.first_sample, replay)
                live = STARTUP_BUFFER_SECONDS * RATE + (HOLD_BACK_SECONDS * RATE + replay // 4 if placed else 0)
                self.feed(live / RATE + 2)
                self.assertEqual(session.aborted, "capture_queue_overflow")
                self.assertLessEqual(session.queued_frames, live)
                queued = sum(map(len, session.blocks))
                self.assertLessEqual(queued, (replay + live) * FRAME_BYTES)
                Gated.gate.set()
                self.assertEqual(self.result("failed")["error"], "capture_queue_overflow")

    def test_drain_failure_is_not_concealed_by_a_normal_stop_or_the_limit(self):
        for limited in (False, True):
            with self.subTest(limit=limited), patch.object(manual_config, "SECONDS_PER_MINUTE", 1):
                self.make(pump=BrokenDrain, max_duration=30)
                self.feed(2)
                recording = self.accepted(self.start())
                if limited:
                    self.feed(31)
                else:
                    self.feed(2)
                    self.accepted(self.stop(recording))
                result = self.result("failed")
                self.assertEqual(result["reason"], "duration_limit" if limited else "operator_stop")
                self.assertIn("fixture drain failure", result["error"])


class HeldEncoderTests(RecorderFixture):
    """The real pump and codecs when hold-back delays their input."""

    def held_start(self):
        reply = self.recorder.command(str(uuid4()), "start", actor=protocol.scheduler_actor(uuid4()),
                                      placement={"hold_back": True, "pre_roll": 1, "post_roll": 0})
        self.assertTrue(reply["accepted"], reply)
        return reply["recording_id"]

    def test_output_is_timed_from_the_first_input_not_from_encoder_start(self):
        python = encoder.inspect_executable(sys.executable, ["--version"], "Python ")
        plan = encoder.Plan(Preset.FLAC, RATE, python, ("-c", "import sys; sys.stdin.buffer.read()"),
                            "flac", "flac", None)
        with patch.object(encoder, "TRANSPORT_TIMEOUT", .5):
            self.setup_recorder(Config(RATE, Preset.FLAC), real=True, prepare=lambda c: plan)
            self.pcm(bytes(RATE * FRAME_BYTES))
            target = self.held_start()
            time.sleep(1)                                   # longer than the output timeout, with no input
            self.assertIsNotNone(self.recorder.active, self.recorder.last)
            self.stop(target)
            result = self.complete()
        self.assertNotIn("without timely encoded output", result["error"])
        self.assertEqual(result["input_bytes"], RATE * FRAME_BYTES)

    def test_every_preset_encodes_paced_audio_through_hold_back(self):
        period = RATE // 10
        for preset in Preset:
            with self.subTest(preset=preset):
                self.setup_recorder(Config(RATE, preset), real=True)
                self.pcm(bytes(period * FRAME_BYTES))
                target = self.held_start()
                for _ in range(55):                         # real time: longer than the hold-back
                    time.sleep(.1)
                    self.pcm(tone(RATE, period, 730))
                self.assertIsNotNone(self.recorder.active, self.recorder.last)
                self.stop(target)
                result = self.complete()
                self.assertEqual(result["state"], "staged", result)
                self.assertEqual(result["input_bytes"], 56 * period * FRAME_BYTES)


class DurationLimitTests(PlacedFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))   # 30 "minutes" are 30 s

    def test_limit_counts_the_pre_roll_and_ends_on_an_exact_sample(self):
        self.make(pre=5, post=15, max_duration=30)
        self.feed(10)
        recording = self.accepted(self.start())
        self.feed(40)
        result = self.result()
        self.assert_frames(recording, 5 * RATE, 35 * RATE)
        self.assertEqual((result["reason"], result["limit"]["reached"], result["limit"]["seconds"],
                          result["limit"]["span_end_ns"]), ("duration_limit", True, 30, 30 * SECOND))
        self.assertFalse(result["continuation_eligible"])

    def test_post_roll_cannot_extend_past_the_limit(self):
        self.make(pre=5, post=15, max_duration=30)
        self.feed(10)
        recording = self.accepted(self.start())
        self.feed(22)
        self.accepted(self.stop(recording))
        self.feed(20)
        result = self.result()
        self.assert_frames(recording, 5 * RATE, 35 * RATE)
        self.assertEqual((result["reason"], result["post_roll_frames"]), ("duration_limit", 3 * RATE))

    def test_replayed_audio_counts_against_the_limit_with_hold_back(self):
        self.make(max_duration=30)
        self.feed(100)
        recording = self.accepted(self.schedule("start", at_utc_ns=self.at(20), pre_roll=0, hold_back=True))
        result = self.result()
        self.assert_frames(recording, 20 * RATE, 50 * RATE)
        self.assertEqual(result["reason"], "duration_limit")

    def test_changing_the_setting_affects_only_later_recordings(self):
        self.make(max_duration=30)
        self.feed(2)
        recording = self.accepted(self.start())
        self.recorder.configure(replace(self.recorder.config, max_duration_minutes=60))
        status = self.recorder.status()["duration_limit"]
        self.assertEqual((status["configured_minutes"], status["active"]["seconds"]), (60, 30))
        self.feed(31)
        self.assertEqual(self.result()["limit"]["seconds"], 30)
        self.assert_frames(recording, 2 * RATE, 32 * RATE)
        self.accepted(self.start())
        self.assertEqual(self.recorder.active.limit_sample - self.recorder.active.first_sample, 60 * RATE)

    def test_limit_values_are_validated(self):
        for minutes in (29, 45, 1470, 30.0, True):
            with self.assertRaises(ValueError):
                Config(RATE, max_duration_minutes=minutes)
        self.assertEqual(Config(RATE).max_duration_minutes, 240)
        self.assertEqual(Config(RATE, max_duration_minutes=1440).max_duration_minutes, 1440)


class SpanAcrossRestartTests(SimpleTestCase):
    """Elapsed span of a recording whose leg began before a restart or a reboot."""

    def witness(self, boot, mono, utc):
        return {"boot_id": boot, "mono_ns": mono * SECOND, "utc_ns": EPOCH + utc * SECOND}

    def test_same_boot_uses_the_monotonic_clock(self):
        span = {"offset_ns": 7 * SECOND, "origin": self.witness("a", 100, 100)}
        elapsed = restart.span_elapsed_ns(span, self.witness("a", 150, 150), self.witness("a", 160, 9999))
        self.assertEqual(elapsed, (7 + 60) * SECOND)

    def test_across_a_reboot_the_downtime_is_added_in_utc(self):
        span = {"offset_ns": 7 * SECOND, "origin": self.witness("a", 100, 100)}
        # 50 s inside the first boot, even though its wall clock was stepped; then 300 s of UTC,
        # which is only known to within the 5 s the clock check accepts.
        elapsed = restart.span_elapsed_ns(span, self.witness("a", 150, 500), self.witness("b", 5, 800))
        self.assertEqual(elapsed, (7 + 50 + 300 + 5) * SECOND)
        # A clock that appears to run backwards across the reboot never shortens the span.
        elapsed = restart.span_elapsed_ns(span, self.witness("a", 150, 500), self.witness("b", 5, 400))
        self.assertEqual(elapsed, (7 + 50 + 5) * SECOND)


class SchedulerCommandTests(PlacedFixture):
    def command(self, **changes):
        values = dict(action="start", command_id=str(uuid4()), target=None, actor=self.actor,
                      placement={"at_utc_ns": EPOCH, "pre_roll": 5, "post_roll": 5, "hold_back": True,
                                 "name": "program-1", "generation": str(uuid4())})
        values.update(changes)
        return protocol.signed_command(**values)

    def test_signed_scheduler_command_round_trip_and_size(self):
        longest = self.command(placement={"at_utc_ns": 2**63 - 1, "pre_roll": 15, "post_roll": 15, "hold_back": False,
                                          "name": "n" * 87, "generation": str(uuid4())})
        self.assertEqual(protocol.authenticate(longest)["placement"]["name"], "n" * 87)
        self.assertLess(len(json.dumps(longest, separators=(",", ":"))) + 1, protocol.MAX_REQUEST)

    def test_tampering_with_a_signed_command_is_rejected(self):
        envelope = self.command()["command"]
        for forged in (envelope[:-1] + ("A" if envelope[-1] != "A" else "B"), "x" + envelope):
            with self.assertRaises(BadSignature):
                protocol.authenticate({"command": forged})
        with self.assertRaises(ValueError):
            protocol.authenticate({"command": envelope, "placement": {"at_utc_ns": EPOCH}})
        with self.assertRaises(ValueError):
            protocol.authenticate({"action": "start", "actor": self.actor})

    def test_only_the_scheduler_may_place_boundaries_and_only_start_or_stop(self):
        bad = [dict(actor="user:1"), dict(actor="scheduler:not-a-uuid"), dict(actor="root"),
               dict(action="cancel", target=str(uuid4()), placement=None),
               dict(action="stop", target=str(uuid4()), placement={"hold_back": True}),
               dict(placement={"at_utc_ns": True}), dict(placement={"at_utc_ns": float(EPOCH)}),
               dict(placement={"pre_roll": 16}), dict(placement={"post_roll": -1}), dict(placement={"name": "../x"}),
               dict(placement={"name": "n" * 88}), dict(placement={"max_duration_minutes": 1440}),
               dict(placement={"generation": "g"}), dict(placement=[])]
        for changes in bad:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                protocol.authenticate(self.command(**changes))
        self.make()
        self.feed(2)
        for actor in ("user:1", "local-service-account"):
            with self.assertRaises(ValueError):
                self.recorder.command(str(uuid4()), "start", actor=actor, placement={"at_utc_ns": self.at(1)})
        self.assertIsNone(self.recorder.active)

    def test_reusing_a_command_id_with_other_parameters_conflicts(self):
        self.make()
        self.feed(10)
        command = str(uuid4())
        placement = {"at_utc_ns": self.at(5), "pre_roll": 1, "name": "show-a"}
        first = self.schedule("start", command_id=command, **placement)
        self.accepted(first)
        self.assertEqual(self.schedule("start", command_id=command, **placement), first)
        for changes in ({"at_utc_ns": self.at(6)}, {"pre_roll": 2}, {"name": "show-b"}, {"hold_back": True}):
            with self.subTest(changes=changes), self.assertRaises(CommandConflict):
                self.schedule("start", command_id=command, **dict(placement, **changes))
        with self.assertRaises(CommandConflict):
            self.schedule("start", command_id=command, actor=protocol.scheduler_actor(uuid4()), **placement)
        with self.assertRaises(CommandConflict):
            self.start(command)

    def test_scheduler_respects_manual_ownership_and_one_open_intent(self):
        self.make()
        self.feed(10)
        manual = self.accepted(self.start())
        reply = self.schedule("start", at_utc_ns=self.at(5))
        self.assertEqual(reply["reason"], "manual_recording_busy")
        reply = self.schedule("stop", manual)
        self.assertEqual((reply["accepted"], reply["reason"]), (False, "scheduler_cannot_stop_manual_recording"))
        self.assertTrue(self.recorder.active.intent_active)
        self.feed(1)
        self.accepted(self.stop(manual))
        self.result()
        scheduled = self.accepted(self.schedule("start", pre_roll=0, post_roll=0))
        self.feed(1)
        self.accepted(self.stop(scheduled))                  # an operator may always stop it
        self.result()

    def test_scheduler_start_respects_storage_refusal(self):
        self.make()
        self.feed(10)
        with patch.object(self.stages, "open_recording", side_effect=OSError("fixture reserve")):
            reply = self.schedule("start", at_utc_ns=self.at(5))
        self.assertEqual((reply["accepted"], reply["reason"]), (False, "fixture reserve"))
        self.assertIsNone(self.recorder.active)


class ReleaseAAuthorityTests(m2.M2Tests):
    """Durable behaviour on disposable PostgreSQL; the M2 fixtures without the M2 tests."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))
        self.shift = 0

    def shifted_clock(self):
        witness = restart.sample_clock(self.authority.boot_id)
        return dict(witness, mono_ns=witness["mono_ns"] + self.shift, utc_ns=witness["utc_ns"] + self.shift)

    def limited(self, *, pump=None, minutes=30):
        r = Recorder(Config(RATE, Preset.FLAC, 1, 0, max_duration_minutes=minutes), {"pcm": "isolated"},
                     self.staging, self.authority, **({"pump": pump} if pump else {}))
        self.r, self.rate = r, RATE
        self.new_generation()
        return r

    def new_generation(self):
        self.generation, self.position = str(uuid4()), 0
        self.r.capture_event("generation_start", generation=self.generation, granted={"rate": RATE})
        self.feed(bytes(RATE * FRAME_BYTES))

    def play(self, seconds):
        for _ in range(seconds):
            self.feed(bytes(RATE * FRAME_BYTES))

    def finished(self):
        return wait_for(lambda: self.r.last if self.r.active is None else None)

    def interrupt(self):
        self.r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        return self.finished()

    def published(self, leg_id):
        for _ in range(4):
            self.worker.tick()
        leg = Leg.objects.get(pk=leg_id)
        self.assertEqual(leg.state, "published", leg.problem)
        return leg

    def test_limit_is_a_durable_outcome_and_publishes_normally(self):
        r = self.limited()
        start = r.command(str(uuid4()), "start")
        root = Recording.objects.get(pk=start["recording_id"])
        self.assertEqual((root.applied["max_seconds"], root.applied["configuration"]["max_duration_minutes"]), (30, 30))
        self.play(31)
        self.assertEqual(self.finished()["state"], "staged")
        root.refresh_from_db()
        self.assertFalse(root.open)
        self.assertEqual((root.cancelled["reason"], root.cancelled["authority"]), ("duration_limit", "recorder"))
        leg = self.published(start["leg_id"])
        self.assertFalse(leg.recovered)
        self.assertEqual(leg.publication["frames"], 30 * RATE)

    def test_a_fault_at_the_limit_stays_a_recovery_recording(self):
        r = self.limited(pump=BrokenDrain)
        start = r.command(str(uuid4()), "start")
        self.play(31)
        self.assertEqual(self.finished()["state"], "failed")
        leg = Leg.objects.get(pk=start["leg_id"])
        self.assertTrue(leg.recovered)
        self.assertEqual(leg.state, "recovery")

    def test_limit_survives_a_lost_database_close(self):
        r = self.limited()
        start = r.command(str(uuid4()), "start")
        with patch.object(self.authority, "source_closed"):
            self.play(31)
            self.finished()
        self.assertTrue(Recording.objects.get(pk=start["recording_id"]).open)
        self.recover()
        root = Recording.objects.get(pk=start["recording_id"])
        self.assertEqual((root.open, root.cancelled["reason"]), (False, "duration_limit"))
        self.assertFalse(self.published(start["leg_id"]).recovered)

    def waiting_recording(self, played=5):
        self.authority = self.new_authority(clock=self.shifted_clock)
        r = self.limited()
        start = r.command(str(uuid4()), "start")
        self.play(played)
        self.interrupt()
        return start

    def test_continuation_neither_resets_nor_extends_the_limit(self):
        start = self.waiting_recording()
        self.r.configure(Config(RATE, Preset.FLAC, 1, 0, max_duration_minutes=60))
        self.shift = 20 * SECOND
        self.new_generation()
        self.r.try_continuation()
        session = self.r.active
        self.assertEqual(session.config.max_duration_minutes, 30)
        self.assertGreaterEqual(session.span["offset_ns"], 20 * SECOND)
        self.assertLess(session.span["offset_ns"], 28 * SECOND)
        remaining = (30 * SECOND - session.span["offset_ns"]) * RATE // SECOND
        self.assertEqual(session.limit_sample - session.first_sample, remaining)
        self.play(12)
        result = self.finished()
        self.assertEqual((result["reason"], result["encoded_frames"]), ("duration_limit", remaining))
        root = Recording.objects.get(pk=start["recording_id"])
        self.assertEqual((root.open, root.cancelled["reason"]), (False, "duration_limit"))

    def test_continuation_across_a_recorder_restart_keeps_the_span(self):
        start = self.waiting_recording()
        self.r.admission_fenced = True
        self.r.finish_orderly_shutdown()
        self.shift = 20 * SECOND
        self.recover(clock=self.shifted_clock)
        self.limited(minutes=60)
        self.r.try_continuation()
        leg = Leg.objects.get(pk=self.r.active.recording_id)
        self.assertEqual((leg.ordinal, str(leg.recording_id)), (1, start["recording_id"]))
        self.assertEqual(leg.manifest["span"]["limit_seconds"], 30)
        self.assertGreaterEqual(leg.manifest["span"]["offset_ns"], 20 * SECOND)
        self.assertTrue(self.r.command(str(uuid4()), "stop", start["recording_id"])["accepted"])
        self.finished()

    def test_an_interruption_that_outlasts_the_limit_closes_the_recording(self):
        start = self.waiting_recording()
        self.shift = 40 * SECOND
        self.new_generation()
        self.r.try_continuation()
        self.assertIsNone(self.r.active)
        root = Recording.objects.get(pk=start["recording_id"])
        self.assertEqual((root.open, root.cancelled["reason"]), (False, "duration_limit"))
        self.assertEqual(Leg.objects.filter(recording=root).count(), 1)

    def test_a_recording_accepted_without_a_limit_is_not_given_one(self):
        start = self.waiting_recording()
        root = Recording.objects.get(pk=start["recording_id"])
        applied = dict(root.applied, configuration=dict(root.applied["configuration"]))
        del applied["max_seconds"], applied["configuration"]["max_duration_minutes"], applied["hold_back_seconds"]
        Recording.objects.filter(pk=root.pk).update(applied=applied)
        self.shift = 40 * SECOND
        self.new_generation()
        self.r.try_continuation()
        self.assertIsNone(self.r.active.limit_sample)
        self.assertIsNone(self.r.active.config.max_duration_minutes)
        self.assertIsNone(self.r.status()["duration_limit"]["active"])
        self.assertTrue(self.r.command(str(uuid4()), "stop", start["recording_id"])["accepted"])
        self.finished()

    def test_scheduler_receipts_and_ownership_are_durable(self):
        r = self.limited()
        actor, command = protocol.scheduler_actor(uuid4()), str(uuid4())
        placement = {"pre_roll": 0, "post_roll": 0, "name": "morning-show"}
        start = r.command(command, "start", actor=actor, placement=placement)
        self.assertTrue(start["accepted"], start)
        root = Recording.objects.get(pk=start["recording_id"])
        self.assertEqual(root.authority, actor)
        self.assertEqual(root.name, f"morning-show-{root.pk.hex}")
        self.assertEqual(Receipt.objects.get(pk=command).requested["parameters"], placement)
        later = self.limited()                               # a fresh receipt cache
        self.assertEqual(later.command(command, "start", actor=actor, placement=placement), start)
        for changes in ({"pre_roll": 1}, {"name": "other"}):
            with self.assertRaises(CommandConflict):
                self.limited().command(command, "start", actor=actor, placement=dict(placement, **changes))
        with self.assertRaises(CommandConflict):
            self.limited().command(command, "start", actor=actor)

    def test_scheduler_cannot_stop_a_durable_manual_recording(self):
        r = self.limited()
        start = r.command(str(uuid4()), "start", actor="user:7")
        reply = r.command(str(uuid4()), "stop", start["recording_id"], actor=protocol.scheduler_actor(uuid4()))
        self.assertEqual((reply["accepted"], reply["reason"]), (False, "scheduler_cannot_stop_manual_recording"))
        self.assertTrue(Recording.objects.get(pk=start["recording_id"]).open)
        self.assertTrue(r.command(str(uuid4()), "stop", start["recording_id"], actor="user:7")["accepted"])
        self.finished()


# Reuse the M2 fixtures without running the M2 tests a second time.
for _name in dir(m2.M2Tests):
    if _name.startswith("test_"):
        setattr(ReleaseAAuthorityTests, _name, None)


@override_settings(SECURE_SSL_REDIRECT=False)
class MaximumDurationSettingTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("duration_admin", "a@example.invalid", "fixture"))

    def page(self, status=None, **kwargs):
        effect = {"side_effect": OSError("no recorder")} if status is None else {"return_value": status}
        with patch.object(aircheck_admin, "request_recorder", **effect):
            return self.client.get(reverse("admin:aircheck_manualaircheckconfig_add"), **kwargs)

    def test_default_validation_and_snapshot(self):
        self.assertEqual(requested_configuration().max_duration_minutes, 240)
        for minutes in (0, 15, 45, 1470):
            with self.subTest(minutes=minutes), self.assertRaises(ValidationError) as caught:
                ManualAircheckConfig(max_duration_minutes=minutes).full_clean()
            self.assertIn("max_duration_minutes", caught.exception.message_dict)
        for minutes in (30, 1440):
            config = ManualAircheckConfig(max_duration_minutes=minutes)
            config.full_clean()
            self.assertEqual(recording_settings(config, RATE).max_duration_minutes, minutes)

    def test_a_changed_limit_waits_for_the_recorder_before_the_next_start(self):
        AudioPipeline.objects.create(sample_rate=RATE)
        config = ManualAircheckConfig.objects.create(enabled=True, staging_mount="UUID=fixture")
        live = LiveConfiguration(config, RATE)
        changed = requested_configuration()
        changed.max_duration_minutes = 60
        changed.save()
        self.assertEqual(live.guard(continuing=False), "manual_configuration_reconciling")
        self.assertIsNone(live.guard(continuing=True))

    def test_slider_and_estimates(self):
        content = self.page().content.decode()
        for fragment in ('type="range"', 'name="max_duration_minutes"', 'min="30"', 'max="1440"', 'step="30"',
                         'value="240"', "aircheck/admin_max_duration.js", "4 h (240 minutes)", "About 115.2 MB"):
            self.assertIn(fragment, content)
        for preset, bitrate in PRESET_BITRATES.items():
            self.assertIn(f"{bitrate // 1000} kbps", estimate.describe(60, preset.value, RATE))
        self.assertIn("About 144.0 MB", estimate.describe(60, "mp3-320", RATE))
        flac = estimate.describe(240, "flac", RATE)
        self.assertIn("2.54 GB", flac)
        self.assertIn("not a FLAC size or a guaranteed maximum", flac)
        self.assertIn("2.76 GB", estimate.describe(240, "flac", 48000))
        self.assertIn("needs the station sample rate", estimate.describe(240, "flac", None))

    def test_admin_never_claims_more_than_the_running_recorder_reports(self):
        self.assertContains(self.page(), "cannot be confirmed")
        self.assertContains(self.page({"state": "ready"}), "does not enforce a maximum duration")
        report = {"duration_limit": {"configured_minutes": 240, "active": None}}
        self.assertContains(self.page(report), "applies 240 minutes to a new recording")
        self.assertIn("has not been applied",
                      self.enforcement(report, saved=60))
        self.assertIn("accepted without a maximum duration",
                      self.enforcement(dict(report, recording_id="r"), saved=240))
        active = {"duration_limit": {"configured_minutes": 60, "active": {"seconds": 14400}}, "recording_id": "r"}
        self.assertIn("ends at 240 minutes", self.enforcement(active, saved=60))

    def enforcement(self, report, *, saved):
        with patch.object(aircheck_admin, "request_recorder", return_value=report):
            return aircheck_admin.recorder_enforcement(saved)
