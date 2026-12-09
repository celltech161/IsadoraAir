"""2.1-B Release D (D1): station pre-roll/post-roll handles on Follow Program recordings.

The real Recorder, real FLAC encoder and real publication worker, driven by the
Release B harness. Every 100 ms period of station audio carries its own
constant sample value, so the published file itself says which instant its
first and last audio came from: the boundaries are checked in decoded audio,
not only in requested timestamps.
"""
import subprocess
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.test import override_settings

from aircheck.manual import capture
from aircheck.manual import config as manual_config
from aircheck.manual.config import FRAME_BYTES
from aircheck.models import (ManualAircheckConfig, ManualRecording, ManualRecordingLeg, RecordingCoverage,
                             RecordingOccurrence)
from aircheck.scheduling import coordinator as coordination
from aircheck.scheduling.views import cancel_occurrences
from aircheck.tests.scheduled_recording_support import MONDAY, ZONE
from aircheck.tests.test_manual_aircheck import wait_for
from aircheck.tests.test_scheduled_recording_coordinator import PERIOD, RATE, SECOND, Harness


class MarkedAudio(Harness):
    """Station audio whose every period is identifiable after encoding and publication."""

    def setUp(self):
        super().setUp()
        self.marks = {}                      # sample value -> UTC instant of that period's first sample
        self.counter = 0

    def handles(self, pre, post):
        ManualAircheckConfig.objects.filter(pk=1).update(pre_roll=pre, post_roll=post)

    def feed_period(self):
        session = self.r.active
        if session and session.thread.is_alive():
            wait_for(lambda: session.eof or session.queued_frames <= session.hold_frames + RATE, timeout=10)
        self.clock.mono += SECOND // 10
        end = self.position + PERIOD
        self.counter += 1
        value = self.counter
        # The period's first sample is one period before the anchor's real time.
        self.marks[value] = coordination.from_ns(self.clock.time_ns() - SECOND // 10)
        anchor = {"sample": end, "htstamp_ns": self.clock.mono, "read_return_ns": self.clock.mono,
                  "realtime_ns": self.clock.time_ns()}
        frame = value.to_bytes(2, "little", signed=True) * 2
        self.r.put_nowait(capture.Chunk(self.generation, self.position, PERIOD, frame * PERIOD, anchor))
        self.position = end

    def publish_all(self):
        for _ in range(6):
            self.worker.tick()

    def decoded_span(self, leg, *, contains=()):
        """(instant of the first audio, instant just after the last audio) read from the published file."""
        leg.refresh_from_db()
        self.assertEqual(leg.state, "published", leg.problem)
        path = Path(self.destination.binding.output) / leg.publication["name"]
        pcm = subprocess.run(["/usr/bin/ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "1", "-i",
                              str(path), "-c:a", "pcm_s16le", "-f", "s16le", "-"],
                             check=True, capture_output=True, timeout=60).stdout
        self.assertGreater(len(pcm), FRAME_BYTES)
        for when in contains:
            [mark] = [value for value, instant in self.marks.items() if instant == when]
            frame = mark.to_bytes(2, "little", signed=True) * 2
            self.assertIn(frame * PERIOD, pcm, when)
        first_value = int.from_bytes(pcm[:2], "little", signed=True)
        last_value = int.from_bytes(pcm[-FRAME_BYTES:-FRAME_BYTES + 2], "little", signed=True)
        frames = len(pcm) // FRAME_BYTES
        # Offsets inside a period: count the frames carrying the first and last value.
        lead = next(i for i in range(frames) if int.from_bytes(pcm[i * 4:i * 4 + 2], "little", signed=True)
                    != first_value) if frames > PERIOD else frames
        tail = 0
        while tail < frames and int.from_bytes(pcm[(frames - tail - 1) * 4:(frames - tail - 1) * 4 + 2],
                                               "little", signed=True) == last_value:
            tail += 1
        first = self.marks[first_value] + timedelta(seconds=(PERIOD - lead) / RATE)
        last = self.marks[last_value] + timedelta(seconds=tail / RATE)
        return first, last

    def single_program(self, *, start=30, length=60, gap=0):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning, library="off")
        self.start_recorder()
        self.airs(a[0], self.at(start), length)
        self.airs(b[0], self.at(start + length + gap), 30)
        self.until(self.concluded(self.morning))
        self.settle()
        self.publish_all()
        return self.occurrence(self.morning)

    def sent(self, action):
        return [placement for sent_action, _, _, _, placement in self.transport.sent if sent_action == action]


class FollowProgramHandleTests(MarkedAudio):
    def check_single(self, pre, post, *, expected_post=None):
        self.handles(pre, post)
        occurrence = self.single_program()
        self.assertEqual(occurrence.state, "completed", occurrence.outcome)
        self.assertEqual((occurrence.pre_roll, occurrence.post_roll), (pre, post))
        self.assertEqual(occurrence.actual_start, self.at(30))
        self.assertEqual(occurrence.actual_end, self.at(90))
        closing = expected_post if expected_post is not None else max(post, coordination.end_margin().total_seconds())
        [start] = self.sent("start")
        self.assertEqual(start["pre_roll"], pre)
        [(first, end)] = self.captured(occurrence)
        self.assert_near(first, self.at(30) - timedelta(seconds=pre))
        self.assert_near(end, self.at(90) + timedelta(seconds=closing))
        audio_first, audio_end = self.decoded_span(ManualRecordingLeg.objects.get())
        self.assert_near(audio_first, self.at(30) - timedelta(seconds=pre), 0.15)
        self.assert_near(audio_end, self.at(90) + timedelta(seconds=closing), 0.15)
        # The program's own window still decides completeness; the handles are reported beside it.
        self.assertEqual(occurrence.outcome["captured"]["wanted_start"], self.at(30).isoformat())
        handles = occurrence.outcome["handles"]
        self.assertEqual(handles["requested_pre_seconds"], pre)
        self.assertAlmostEqual(handles["captured_pre_seconds"], pre, delta=0.15)
        self.assertAlmostEqual(handles["requested_post_seconds"], closing, delta=0.001)
        self.assertAlmostEqual(handles["captured_post_seconds"], closing, delta=0.15)
        return occurrence

    def test_zero_handles_keep_the_release_b_boundaries_and_closing_margin(self):
        self.check_single(0, 0, expected_post=0.5)
        [stop] = self.sent("stop")
        self.assertEqual(stop["post_roll"], 0)
        self.assertEqual(stop["at_utc_ns"], coordination.ns(self.at(90) + coordination.end_margin()))

    def test_five_second_handles_reach_before_the_first_element_and_after_the_fade(self):
        self.check_single(5, 5)
        [stop] = self.sent("stop")
        self.assertEqual((stop["post_roll"], stop["at_utc_ns"]), (5, coordination.ns(self.at(90))))

    def test_maximum_fifteen_second_handles(self):
        self.check_single(15, 15)

    def test_asymmetric_handles(self):
        self.check_single(3, 0, expected_post=0.5)

    @override_settings(AIRCHECK_SCHEDULE_END_MARGIN_MS=2000)
    def test_post_roll_shorter_than_the_safety_margin_keeps_the_margin(self):
        self.check_single(1, 1, expected_post=2.0)
        [stop] = self.sent("stop")
        self.assertEqual(stop["post_roll"], 0)                       # the margin rides on the anchor, as before
        self.assertEqual(stop["at_utc_ns"], coordination.ns(self.at(92)))

    def test_early_actual_air_start_is_padded_from_actual_air(self):
        self.handles(5, 5)
        occurrence = self.single_program(start=10, length=95)       # 06:58:10, well before the 07:00 position
        self.assertEqual(occurrence.state, "completed", occurrence.outcome)
        audio_first, audio_end = self.decoded_span(ManualRecordingLeg.objects.get())
        self.assert_near(audio_first, self.at(5), 0.15)
        self.assert_near(audio_end, self.at(110), 0.15)

    def test_late_actual_air_start_and_overrun_are_padded_from_actual_air(self):
        self.handles(5, 5)
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning, library="off")
        self.start_recorder()
        self.airs(a[0], self.at(45), 40)
        self.airs(a[1], self.at(85), 80)                             # runs 45 s past the nominal 07:00 end
        self.airs(b[0], self.at(165), 20)
        self.until(self.concluded(self.morning))
        self.settle()
        self.publish_all()
        audio_first, audio_end = self.decoded_span(ManualRecordingLeg.objects.get())
        self.assert_near(audio_first, self.at(40), 0.15)
        self.assert_near(audio_end, self.at(170), 0.15)

    def test_handles_clipped_by_unavailable_ring_audio_are_reported_truthfully(self):
        self.handles(15, 5)
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning, library="off")
        self.start_recorder()
        self.airs(a[0], self.at(5), 200)
        self.airs(b[0], self.at(205), 20)
        for _ in range(155):                                         # the coordinator is down; the ring is 120 s
            self.advance(1, tick=False)
        self.until(self.concluded(self.morning))
        occurrence = self.occurrence(self.morning)
        self.assertEqual(occurrence.state, "partial")
        self.assertEqual(occurrence.outcome["handles"]["requested_pre_seconds"], 15)
        self.assertEqual(occurrence.outcome["handles"]["captured_pre_seconds"], 0)
        self.assertGreater(ManualRecordingLeg.objects.get().result["start_shortfall_frames"], 0)


class AdjacentProgramHandleTests(MarkedAudio):
    def three(self):
        return self.log(6, self.morning), self.log(7, self.talk), self.log(8, self.music)

    def test_overlapping_handles_combine_into_one_complete_recording(self):
        self.handles(5, 5)
        a, b, c = self.three()
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder()
        self.airs(a[0], self.at(10), 50)                             # A ends 06:59:00
        self.airs(b[0], self.at(63), 40)                             # B opens 3 s later: inside A's post-roll
        self.airs(c[0], self.at(103), 30)
        self.until(self.concluded(self.talk))
        self.settle()
        self.publish_all()
        first, second = self.occurrence(self.morning), self.occurrence(self.talk)
        self.assertEqual((first.state, second.state), ("completed", "completed"), (first.outcome, second.outcome))
        self.assertEqual(ManualRecording.objects.count(), 1)
        self.assertTrue(first.outcome["combined"] and second.outcome["combined"])
        self.assertEqual(sorted(RecordingCoverage.objects.values_list("role", flat=True)), ["associated", "opened"])
        self.assertAlmostEqual(second.outcome["handles"]["captured_pre_seconds"], 5, delta=0.15)
        self.assertEqual(len(self.sent("start")), 1)
        audio_first, audio_end = self.decoded_span(ManualRecordingLeg.objects.get())
        self.assert_near(audio_first, self.at(5), 0.15)
        self.assert_near(audio_end, self.at(108), 0.15)

    def test_separated_programs_get_their_own_padded_files(self):
        self.handles(5, 5)
        a, b, c = self.three()
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder()
        # A ends 06:59:50; its end is established once the station idles past 07:00.
        self.airs(a[0], self.at(10), 100)
        self.airs(b[0], self.at(160), 40)                            # B opens at 07:00:40
        self.airs(c[0], self.at(200), 30)
        self.until(self.concluded(self.talk))
        self.settle()
        self.publish_all()
        self.assertEqual(ManualRecording.objects.count(), 2)
        self.assertEqual([p["pre_roll"] for p in self.sent("start")], [5, 5])
        legs = list(ManualRecordingLeg.objects.order_by("started_at"))
        spans = [self.decoded_span(leg) for leg in legs]
        self.assert_near(spans[0][0], self.at(5), 0.15)
        # A's end is only established once the station idles past 07:00, so the Stop
        # (requested at A's end + 5 s) arrives after the encoder released more audio:
        # the file keeps that audio (reported as overrun), exactly as in Release B.
        [stop] = [p for p in self.sent("stop") if "at_utc_ns" in p][:1]
        self.assertEqual((stop["at_utc_ns"], stop["post_roll"]), (coordination.ns(self.at(110)), 5))
        self.assertGreaterEqual(spans[0][1], self.at(115) - timedelta(seconds=0.15))
        self.assertLess(spans[0][1], self.at(155))
        self.assert_near(spans[1][0], self.at(155), 0.15)
        self.assert_near(spans[1][1], self.at(205), 0.15)

    def test_cancel_during_the_post_roll_handle_stops_without_another_recording(self):
        self.handles(5, 15)
        a, b, c = self.three()
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        self.airs(a[0], self.at(10), 50)                             # A ends 06:59:00, post-roll to 06:59:15
        self.airs(b[0], self.at(60), 60)
        self.until(lambda: RecordingOccurrence.objects.filter(actual_end__isnull=False).exists())
        self.advance(3)
        occurrence = self.occurrence(self.morning)
        root = ManualRecording.objects.get(open=True)               # still holding the handle
        self.assertFalse(self.sent("stop"))
        cancel_occurrences([occurrence.pk], None, "operator_cancelled")
        self.assertTrue(self.r.command(str(uuid4()), "stop", str(root.pk), actor="user:7")["accepted"])
        self.settle()
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "cancelled")
        self.advance(20)
        self.assertEqual(ManualRecording.objects.count(), 1)
        self.assertFalse(ManualRecording.objects.filter(open=True).exists())


class ContinuationAndLimitHandleTests(MarkedAudio):
    def test_restart_after_an_operator_stop_is_not_padded_again(self):
        self.handles(5, 5)
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning, library="off")
        self.start_recorder()
        manual = self.r.command(str(uuid4()), "start", actor="user:7")
        self.airs(a[0], self.at(20), 100)
        self.airs(b[0], self.at(120), 20)
        self.until(lambda: RecordingCoverage.objects.filter(role="manual").exists())
        self.advance(20)
        self.assertTrue(self.r.command(str(uuid4()), "stop", manual["recording_id"], actor="user:7")["accepted"])
        self.until(self.concluded(self.morning))
        self.settle()
        starts = self.sent("start")
        self.assertTrue(starts)
        self.assertEqual({start["pre_roll"] for start in starts}, {0})   # the remainder resumes where the manual ended

    def test_duration_rollover_legs_are_never_pre_padded(self):
        self.handles(5, 5)
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))
        first, second, following = self.log(6, self.morning), self.log(7, self.talk), self.log(8, self.music)
        self.rule("rotation", rotation=self.morning, library="off")
        self.rule("rotation", rotation=self.talk, library="on")
        self.start_recorder(max_minutes=30)
        self.airs(first[0], self.at(10), 30)                         # A: 06:58:10 - 06:58:40
        self.airs(second[0], self.at(20), 40)                        # B joins A's root at 06:58:20
        self.airs(following[0], self.at(60), 20)
        self.until(lambda: RecordingCoverage.objects.filter(role="associated", occurrence__content_id=self.talk.pk)
                   .exists())
        self.advance(int((self.at(35) - self.clock.now()).total_seconds()))
        # The encoder drains on real time. Let the recorder commit the cut while B still airs on fixture time.
        wait_for(lambda: ManualRecording.objects.filter(cancelled__reason="duration_limit").exists(), timeout=10)
        self.coordinator.tick()
        self.until(self.concluded(self.talk))
        self.settle()
        starts = self.sent("start")
        self.assertEqual(starts[0]["pre_roll"], 5)
        rollovers = [start for start in starts if "rollover" in start]
        self.assertTrue(rollovers, starts)
        self.assertEqual({start["pre_roll"] for start in rollovers}, {0})
        original = ManualRecording.objects.order_by("requested_at").first()
        self.assertEqual(original.cancelled["reason"], "duration_limit")
        # The physical limit counts the opening handle: 30 s from the padded first sample.
        opened, cut = self.captured(self.occurrence(self.morning))[0]
        self.assert_near(opened, self.at(5))
        self.assert_near(cut, self.at(35))

    def test_duration_limit_still_ends_a_single_padded_program(self):
        self.handles(5, 5)
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder(max_minutes=30)
        self.airs(a[0], self.at(10), 80)
        self.airs(b[0], self.at(90), 10)
        self.until(self.concluded(self.morning))
        occurrence = self.occurrence(self.morning)
        self.assertEqual(occurrence.state, "partial")
        self.assertTrue(occurrence.outcome["limit_reached"])
        self.assertEqual(ManualRecording.objects.count(), 1)
        [(opened, cut)] = self.captured(occurrence)
        self.assert_near(cut - opened, timedelta(seconds=30), 0.15)


class UnchangedModesTests(MarkedAudio):
    def clock_rule(self, start, end, **fields):
        return self.rule("clock", mode="clock", clock_start=start.astimezone(ZONE).time(),
                         clock_end=end.astimezone(ZONE).time(), date=MONDAY, **fields)

    def test_follow_clock_window_is_unchanged(self):
        self.handles(2, 3)
        self.clock_rule(self.at(60), self.at(120))
        self.start_recorder()
        self.until(self.concluded(mode="clock"))
        self.settle()
        self.publish_all()
        occurrence = self.occurrence(mode="clock")
        self.assertNotIn("handles", occurrence.outcome)
        [start] = self.sent("start")
        self.assertEqual((start["pre_roll"], start["post_roll"]), (2, 3))
        audio_first, audio_end = self.decoded_span(ManualRecordingLeg.objects.get())
        self.assert_near(audio_first, self.at(58), 0.15)
        self.assert_near(audio_end, self.at(123), 0.15)

    def test_manual_recording_sends_no_scheduler_placement(self):
        self.handles(5, 5)
        self.start_recorder()
        manual = self.r.command(str(uuid4()), "start", actor="user:7")
        self.advance(10)
        self.assertTrue(self.r.command(str(uuid4()), "stop", manual["recording_id"], actor="user:7")["accepted"])
        self.settle()
        self.assertEqual(self.transport.sent, [])
        leg = ManualRecordingLeg.objects.get()
        self.assertEqual(leg.manifest["start_request"].get("parameters") or {}, {})
