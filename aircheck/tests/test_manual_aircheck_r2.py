"""Recording interval regressions with explicitly delayed PCM delivery."""

import hashlib
import time
from types import SimpleNamespace
from unittest.mock import patch

from aircheck.manual import capture
from aircheck.manual.config import Config, Preset
from aircheck.tests.test_manual_aircheck import RecorderFixture


class PlacementTests(RecorderFixture):
    def command_at(self, when, action, *args):
        clock = SimpleNamespace(monotonic=time.monotonic, monotonic_ns=lambda: when, time_ns=time.time_ns)
        with patch("aircheck.manual.recorder.time", clock):
            return action(*args)

    def deliver(self, raw, timestamp, available=0, *, timestamp_valid=True):
        frames = len(raw) // 4
        end = self.position + frames
        anchor = dict(sample=end + available, htstamp_ns=timestamp if timestamp_valid else None, read_return_ns=timestamp,
                      realtime_ns=time.time_ns(), avail=available, delay=available)
        self.recorder.put_nowait(capture.Chunk(self.generation, self.position, frames, raw, anchor))
        self.position = end

    def test_r1_stop_during_delayed_delivery_keeps_the_intended_live_interval(self):
        self.setup_recorder(Config(48000, Preset.FLAC, 1, 0))
        self.recorder.generation["granted"]["period"] = 16384
        t0 = time.monotonic_ns()
        prior = b"pre!" * 48000
        self.deliver(prior, t0, available=256)

        start = self.command_at(t0 + 198_490_604, self.start)
        self.assertTrue(start["accepted"], start)
        stop = self.command_at(t0 + 613_446_053, self.stop, start["recording_id"])
        self.assertTrue(stop["accepted"], stop)
        self.assertFalse(self.recorder.status()["intent_active"])
        after = b"live" * 16384 + b"next" * 16384
        self.deliver(after[:65536], t0 + 630_000_000, available=14112)
        self.deliver(after[65536:], t0 + 700_000_000, available=1088)
        result = self.complete()

        self.assertEqual(result["state"], "staged", result)
        self.assertEqual(result["stop_sample"], 77701)
        self.assertEqual(result["input_bytes"], (48000 + 29701) * 4)
        self.assertEqual(result["pcm_sha256"], hashlib.sha256(prior + after[:29701 * 4]).hexdigest())
        self.assertIsNotNone(result["stop_placement"]["confirmed_by"])
        self.assertFalse(result["continuation_eligible"])

    def test_delayed_start_and_stop_with_zero_handles(self):
        self.setup_recorder(Config(48000, Preset.FLAC, 0, 0))
        self.recorder.generation["granted"]["period"] = 16384
        t0 = time.monotonic_ns()
        self.deliver(b"past" * 48000, t0)
        start = self.command_at(t0 + 500_000_000, self.start)
        self.assertTrue(start["accepted"], start)
        stop = self.command_at(t0 + 900_000_000, self.stop, start["recording_id"])
        self.assertTrue(stop["accepted"], stop)
        self.assertFalse(self.recorder.status()["intent_active"])
        pcm = b"old!" * 24000 + b"live" * 19200 + b"late" * 5952
        for offset, (when, available) in enumerate(((.95, 29216), (.97, 13792), (1.03, 288))):
            block = pcm[offset * 65536:(offset + 1) * 65536]
            self.deliver(block, t0 + round(when * 10**9), available)
        result = self.complete()
        self.assertEqual(result["state"], "staged", result)
        self.assertEqual((result["accepted_first_sample"], result["stop_sample"]), (72000, 91200))
        self.assertEqual((result["pre_roll_frames"], result["post_roll_frames"]), (0, 0))
        self.assertEqual(result["pcm_sha256"], hashlib.sha256(b"live" * 19200).hexdigest())
        self.assertIsNotNone(result["start_placement"]["confirmed_by"])
        self.assertIsNotNone(result["stop_placement"]["confirmed_by"])

    def test_pending_stop_is_not_complete_after_source_loss(self):
        self.setup_recorder(Config(48000, Preset.FLAC, 1, 1))
        self.recorder.generation["granted"]["period"] = 16384
        t0 = time.monotonic_ns()
        self.deliver(b"past" * 48000, t0)
        start = self.command_at(t0 + 90_000_000, self.start)
        stop = self.command_at(t0 + 550_000_000, self.stop, start["recording_id"])
        self.assertTrue(stop["accepted"], stop)
        self.assertFalse(self.recorder.status()["intent_active"])
        self.recorder.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        result = self.complete()
        self.assertEqual((result["state"], result["reason"]), ("interrupted", capture.SOURCE_LOST))
        self.assertEqual((result["accepted_end_sample"], result["post_roll_frames"]), (48000, 0))
        self.assertIsNone(result["stop_placement"]["confirmed_by"])
        self.assertFalse(result["continuation_eligible"])

    def test_projected_boundaries_apply_both_handles_once(self):
        rate = 44100
        self.setup_recorder(Config(rate, Preset.FLAC, 1, 1))
        self.recorder.generation["granted"]["period"] = 16384
        t0 = time.monotonic_ns()
        self.deliver(b"past" * rate, t0)
        start = self.command_at(t0 + 500_000_000, self.start)
        self.assertTrue(start["accepted"], start)
        stop = self.command_at(t0 + 700_000_000, self.stop, start["recording_id"])
        self.assertTrue(stop["accepted"], stop)
        pcm = b"lead" * 22050 + b"live" * 8820 + b"post" * rate + b"late" * 6950
        for offset in range(0, len(pcm), 65536):
            block = pcm[offset:offset + 65536]
            delivered = (offset + len(block)) // 4
            now = t0 + max(750_000_000, delivered * 10**9 // rate)
            available = (now - t0) * rate // 10**9 - delivered + 1
            self.deliver(block, now, available=available)
        result = self.complete()
        expected = b"past" * 22050 + b"lead" * 22050 + b"live" * 8820 + b"post" * rate
        self.assertEqual(result["state"], "staged", result)
        self.assertEqual((result["pre_roll_frames"], result["post_roll_frames"]), (rate, rate))
        self.assertEqual(result["pcm_sha256"], hashlib.sha256(expected).hexdigest())

    def test_disagreeing_hardware_anchor_interrupts_a_pending_stop(self):
        self.setup_recorder(Config(48000, Preset.FLAC, 1, 0))
        self.recorder.generation["granted"]["period"] = 16384
        t0 = time.monotonic_ns()
        self.deliver(b"past" * 48000, t0)
        start = self.command_at(t0 + 100_000_000, self.start)
        stop = self.command_at(t0 + 500_000_000, self.stop, start["recording_id"])
        self.assertTrue(stop["accepted"], stop)
        self.deliver(b"live" * 16384, t0 + 700_000_000)
        self.deliver(b"next" * 16384, t0 + 800_000_000, available=30000)
        result = self.complete()
        self.assertEqual((result["state"], result["reason"]), ("interrupted", "capture_placement_unverified"))
        self.assertEqual(result["accepted_end_sample"], 48000 + 16384)
        self.assertIsNone(result["stop_placement"]["confirmed_by"])

    def test_stop_times_out_without_confirmation_even_when_capture_is_marked_ready(self):
        self.setup_recorder(Config(48000, Preset.FLAC, 1, 0))
        self.recorder.generation["granted"]["period"] = 16384
        t0 = time.monotonic_ns()
        self.deliver(b"past" * 48000, t0)
        start = self.command_at(t0 + 100_000_000, self.start)
        stop = self.command_at(t0 + 600_000_000, self.stop, start["recording_id"])
        self.assertTrue(stop["accepted"], stop)
        with self.recorder.lock:
            deadline = self.recorder.active.stop_boundary.deadline_ns
            self.assertTrue(self.recorder.active.expire_placement(deadline))
        result = self.complete()
        self.assertEqual((result["state"], result["reason"]), ("interrupted", "capture_placement_timeout"))
        self.assertIsNone(result["stop_placement"]["confirmed_by"])

    def test_stale_start_without_hardware_timestamp_is_refused(self):
        self.setup_recorder(Config(44100, Preset.FLAC))
        self.recorder.generation["granted"]["period"] = 16384
        t0 = time.monotonic_ns()
        self.deliver(b"past" * 44100, t0, timestamp_valid=False)
        start = self.command_at(t0 + 500_000_000, self.start)
        self.assertFalse(start["accepted"])
        self.assertEqual(start["reason"], "capture_placement_unverified")
        self.assertIsNone(self.recorder.active)
        self.assertEqual(list(self.stages.path.iterdir()), [])
