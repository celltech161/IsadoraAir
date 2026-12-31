import json
import tempfile
import time
from datetime import datetime
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from hardware.models import AudioPipeline


class AnalyzeAudioGapCommandTests(TestCase):
    def _run(self, records):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "audio-gap.jsonl"
            path.write_text(
                "".join(json.dumps(record) + "\n" for record in records),
                encoding="utf-8",
            )
            target = datetime.fromtimestamp(records[0]["wall_ts"]).astimezone()
            output = StringIO()
            call_command(
                "analyze_audio_gap", target.isoformat(), path=str(path),
                no_journal=True, stdout=output,
            )
            return output.getvalue()

    def _record(self, **overrides):
        record = {
            "schema": 3,
            "wall_ts": time.time(),
            "sample_interval_ms": 50.0,
            "pre": {
                "buffer_age_ms": 2.0,
                "buffer_delta": 10,
                "arrival_jitter_delta": 0,
                "continuity_event_delta": 0,
            },
            "queue": {"level_time_ns": 40_000_000},
            "sink": {"rendered_delta": 10},
            "alsa": {"state": "RUNNING", "delay": 7800},
            "post": {
                "age_ms": 4.0,
                "frame_age_ms": 3.0,
                "frame_interval_ms": 20.0,
                "arrival_jitter_delta": 0,
            },
        }
        for key, value in overrides.items():
            record[key] = value
        return record

    def test_raw_arrival_jitter_alone_is_advisory_not_gap_evidence(self):
        record = self._record()
        record["pre"]["arrival_jitter_delta"] = 3
        record["pre"]["last_arrival_jitter_late_by_ns"] = 15_000_000

        output = self._run([record])

        self.assertIn("pre_arrival_jitter_advisory=3", output)
        self.assertIn(
            "boundary assessment: pre-StereoTool=none, ALSA runway=none, "
            "StereoTool-adjacent ALSA=none, post-StereoTool=none", output)
        self.assertIn("no transport-level discontinuity evidence", output)
        self.assertIn("advisory scheduler context only", output)
        self.assertIn(
            "healthy transport does not exclude a short repeated, muted, "
            "time-corrected, or corrupted PCM fragment", output)

    def test_boundary_evidence_is_reported_separately(self):
        record = self._record()
        record["pre"]["continuity_event_delta"] = 1
        record["pre"]["last_continuity_pts_gap_ns"] = 10_000_000
        record["alsa"]["delay"] = 1000
        record["post"]["arrival_jitter_delta"] = 1

        output = self._run([record])

        self.assertIn(
            "boundary assessment: pre-StereoTool=EVIDENCE, ALSA runway=EVIDENCE, "
            "StereoTool-adjacent ALSA=none, post-StereoTool=ADVISORY", output)
        self.assertIn("corroborating continuity/runway evidence is present", output)

    def test_post_frame_age_not_writer_age_identifies_current_stall(self):
        healthy_frames = self._record()
        healthy_frames["post"]["age_ms"] = 500.0
        healthy_frames["post"]["frame_age_ms"] = 5.0
        output = self._run([healthy_frames])
        self.assertIn("post-StereoTool=none", output)

        stalled_frames = self._record()
        stalled_frames["post"]["age_ms"] = 5.0
        stalled_frames["post"]["frame_age_ms"] = 500.0
        output = self._run([stalled_frames])
        self.assertIn("post-StereoTool=ADVISORY", output)
        self.assertIn("no transport-level discontinuity evidence", output)

    def test_legacy_combined_latch_with_only_arrival_delay_is_advisory(self):
        record = self._record()
        record["schema"] = 1
        record["pre"] = {
            "buffer_age_ms": 2.0,
            "buffer_delta": 10,
            "transient_delta": 2,
            "last_transient_pts_gap_ns": 0,
            "last_transient_discont": False,
            "last_transient_arrival_late_by_ns": 20_000_000,
        }

        output = self._run([record])

        self.assertIn("pre_continuity=0", output)
        self.assertIn("pre_arrival_jitter_advisory=2", output)
        self.assertIn("no transport-level discontinuity evidence", output)

    def test_disabled_without_ring_reports_telemetry_unavailable(self):
        pipeline = AudioPipeline.load()
        pipeline.audio_gap_diagnostics_enabled = False
        pipeline.save(update_fields=["audio_gap_diagnostics_enabled"])
        with tempfile.TemporaryDirectory() as tmpdir:
            output = StringIO()
            call_command(
                "analyze_audio_gap", datetime.now().astimezone().isoformat(),
                path=str(Path(tmpdir) / "missing.jsonl"), no_journal=True,
                stdout=output,
            )

        self.assertIn(
            "Audio-gap diagnostics are not currently enabled or no retained "
            "diagnostic data is available.", output.getvalue())

    def test_four_boundary_summary_reports_latched_fast_procfs_evidence(self):
        record = self._record()
        record["schema"] = 4
        record["alsa_boundaries"] = {
            "A_pre_playback": {"state": "RUNNING", "delay": 7800},
            "B_pre_capture": {
                "state": "RUNNING", "samples": 10, "read_errors": 0,
                "non_running_count": 0, "pointer_reset_count": 0,
                "delay_min": 10, "delay_max": 500,
                "hw_ptr_stall_max_ms": 10.0,
                "appl_ptr_stall_max_ms": 20.0,
                "appl_ptr_observable": True,
            },
            "C_post_playback": {
                "state": "RUNNING", "samples": 10, "read_errors": 0,
                "non_running_count": 1, "pointer_reset_count": 0,
                "delay_min": 1200, "delay_max": 1800,
                "hw_ptr_stall_max_ms": 10.0,
                "appl_ptr_stall_max_ms": 25.0,
                "appl_ptr_observable": True,
            },
            "D_post_capture": {
                "state": "RUNNING", "samples": 10, "read_errors": 0,
                "non_running_count": 0, "pointer_reset_count": 0,
                "delay_min": 100, "delay_max": 200,
                "hw_ptr_stall_max_ms": 10.0,
                "appl_ptr_stall_max_ms": 50.0,
                "appl_ptr_observable": False,
            },
        }
        record["post"].update({
            "source_time_delta_ms": 40.0,
            "writer_interval_ms": 50.0,
            "source_clock_gap_ms": 10.0,
        })

        output = self._run([record])

        self.assertIn("StereoTool-adjacent ALSA boundary telemetry:", output)
        self.assertIn("B_pre_capture: none", output)
        self.assertIn("C_post_playback: EVIDENCE", output)
        self.assertIn("D_post_capture: none", output)
        self.assertIn("appl_ptr_observable=False", output)
        self.assertIn("post source-clock gap: min=10.000ms max=10.000ms", output)
        self.assertIn("StereoTool-adjacent ALSA=EVIDENCE", output)
        self.assertIn("corroborating continuity/runway evidence is present", output)


class BlockwiseEncoderAudioTests(TestCase):
    """The encoder's audio arrives in blocks of about a second. Shape and jitter as measured in normal operation."""

    BLOCK = 1.12
    _record = AnalyzeAudioGapCommandTests._record

    def _delivery(self, seconds=40, *, lost_at=None, lost=0.0, silent_at=None, silent=0.0, restarted_at=None):
        """50 ms samples of telemetry that is written every 250 ms. ``lost``: seconds of audio that never came, so that all
        later audio is behind. ``silent``: nothing arrives for so long, and then all of it at once."""
        base, records = 1_800_000_000.0, []
        arrivals = []
        for number in range(int(seconds / self.BLOCK) + 2):
            source = (number + 1) * self.BLOCK
            arrival = source + (0.0, 0.04, 0.02, 0.08, 0.03)[number % 5]
            if silent_at is not None and silent_at <= arrival < silent_at + silent:
                arrival = silent_at + silent
            arrivals.append((arrival, source))
        written = None
        for step in range(int(seconds / 0.05)):
            now = step * 0.05
            if step % 5 == 0:
                come = [(arrival, source) for arrival, source in arrivals if arrival <= now]
                arrival, source = come[-1] if come else (0.0, 0.0)
                if lost_at is not None and now >= lost_at:
                    source -= lost
                written = {"probe": 2, "pid": 2 if restarted_at is not None and now >= restarted_at else 1, "generation": 1,
                           "timestamp": base + now, "source_time": 500 + source, "last": base + arrival,
                           "source_clock_gap_ms": 250.0 if step % 25 else -870.0, "arrival_jitter_delta": 1}
            post = {**written, "frame_age_ms": (base + now - written["last"]) * 1000, "frame_interval_ms": 0.5,
                    "age_ms": (base + now - written["timestamp"]) * 1000}
            if step % 5:
                post["source_clock_gap_ms"], post["arrival_jitter_delta"] = None, 0
            records.append(self._record(wall_ts=base + now, post=post))
        return records

    def _around(self, records, at=20.0, window=15):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "audio-gap.jsonl"
            path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            output = StringIO()
            call_command("analyze_audio_gap", datetime.fromtimestamp(1_800_000_000.0 + at).astimezone().isoformat(),
                         path=str(path), window=window, no_journal=True, stdout=output)
        text = output.getvalue()
        return text, [line for line in text.split("notable/nearest samples:")[1].splitlines() if " dt=" in line]

    def test_ordinary_blocks_are_not_notable(self):
        text, listed = self._around(self._delivery())
        self.assertLessEqual(len(listed), 7, text)                   # only the 0.15 s around the time asked for
        self.assertIn("post-StereoTool=none", text)
        self.assertNotIn("fell behind", text)
        self.assertRegex(text, r"post_arrival_jitter_advisory=[1-9]")   # still counted, as context

    def test_audio_that_stops_coming_is_listed(self):
        text, listed = self._around(self._delivery(silent_at=18, silent=4))
        self.assertIn("post-StereoTool=ADVISORY", text)
        self.assertIn("stood still or fell behind", text)
        self.assertGreater(len(listed), 20)

    def test_a_short_loss_shows_as_audio_that_stays_behind(self):
        text, _ = self._around(self._delivery(lost_at=22, lost=0.45))
        self.assertEqual(text.count("encoder audio fell behind by"), 1, text)
        self.assertRegex(text, r"fell behind by [3-5]\d\d ms")
        self.assertIn("post-StereoTool=ADVISORY", text)

    def test_the_context_outside_a_narrow_window_is_used(self):
        text, _ = self._around(self._delivery(lost_at=20, lost=0.45), at=20, window=1)
        self.assertIn("encoder audio fell behind by", text)

    def test_an_encoder_that_started_again_is_not_compared_with_itself_before(self):
        text, _ = self._around(self._delivery(lost_at=22, lost=9.0, restarted_at=22))
        self.assertNotIn("fell behind", text)

    def test_other_evidence_is_listed_next_to_ordinary_blocks(self):
        records = self._delivery()
        records[300]["alsa"] = {"state": "RUNNING", "delay": 900}
        records[340]["pre"] = {**records[340]["pre"], "continuity_event_delta": 1}
        text, listed = self._around(records)
        self.assertIn("ALSA runway=EVIDENCE", text)
        self.assertTrue(any("alsa_delay=900" in line for line in listed))
        self.assertTrue(any("pre_continuity=1" in line for line in listed))

    def test_a_long_list_keeps_what_is_nearest_to_the_time(self):
        records = self._delivery()
        for record in records:
            record["alsa"] = {"state": "RUNNING", "delay": 900}
        text, listed = self._around(records)
        self.assertEqual(len(listed), 80)
        self.assertIn("80 of ", text)
        middle = datetime.fromtimestamp(1_800_000_020.0).astimezone().isoformat(timespec="milliseconds")
        self.assertTrue(any(middle in line for line in listed))
