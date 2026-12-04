"""2.1-B Release A remediation: duration accounting, endpoint evidence, placement
revalidation and accepted Stop evidence, after the independent review of c982203.

All time is synthetic or accelerated. Durable cases use the disposable PostgreSQL
database and private staging; nothing needs a device or the station.
"""

import os
import threading
import time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.db import DatabaseError
from django.test import SimpleTestCase

from aircheck.manual import capture, encoder, maintenance, protocol, restart, storage
from aircheck.manual import config as manual_config
from aircheck.manual.authority import Authority, CommandConflict
from aircheck.manual.config import Config, Preset
from aircheck.manual.pcm import Anchor, utc_at
from aircheck.manual.recorder import Recorder, Session
from aircheck.models import (ManualCommandReceipt as Receipt, ManualRecording as Recording,
                            ManualRecordingLeg as Leg)
from aircheck.tests import test_manual_aircheck_m2 as m2
from aircheck.tests.test_manual_aircheck import wait_for
from aircheck.tests.test_manual_aircheck_release_a import (EPOCH, Keep, PERIOD, PlacedFixture, RATE, SECOND,
                                                           numbered)


class EndpointMappingTests(SimpleTestCase):
    """utc_at: a sample is dated only by evidence about that stretch of audio."""

    STEP = 2 * SECOND

    def anchor(self, sample, offset=EPOCH):
        return Anchor(sample, 100 * SECOND + sample * SECOND // RATE, offset)

    def map(self, anchors, sample):
        return utc_at(anchors, sample, RATE, PERIOD, capture.STALL_PERIODS)

    def true_utc(self, sample, offset=EPOCH):
        return 100 * SECOND + sample * SECOND // RATE + offset

    def test_each_side_of_a_forward_or_backward_step_keeps_its_own_offset(self):
        for step in (self.STEP, -self.STEP):
            anchors = [self.anchor(PERIOD), self.anchor(2 * PERIOD), self.anchor(3 * PERIOD, EPOCH + step),
                       self.anchor(4 * PERIOD, EPOCH + step)]
            with self.subTest(step=step):
                for sample, offset in ((PERIOD, EPOCH), (PERIOD + 100, EPOCH), (2 * PERIOD, EPOCH),
                                       (3 * PERIOD, EPOCH + step), (3 * PERIOD + 100, EPOCH + step)):
                    utc, evidence = self.map(anchors, sample)
                    self.assertAlmostEqual(utc, self.true_utc(sample, offset), delta=2, msg=sample)
                    self.assertEqual(evidence["status"], "witnessed")
                utc, evidence = self.map(anchors, 2 * PERIOD + 1)      # somewhere in here the clock moved
                self.assertEqual((utc, evidence["status"], evidence["reason"]),
                                 (None, "ambiguous", "capture_clock_step"))

    def test_missing_or_distant_evidence_is_reported_not_replaced(self):
        self.assertEqual(self.map([], PERIOD)[1]["status"], "unavailable")
        anchors = [self.anchor(PERIOD)]
        for sample in (PERIOD + 4 * PERIOD, 0 - 3 * PERIOD):
            utc, evidence = self.map(anchors, sample)
            self.assertEqual((utc, evidence["reason"]), (None, "capture_timestamp_gap"))
        self.assertIsNotNone(self.map(anchors, PERIOD + 3 * PERIOD)[0])

    def test_a_position_reported_twice_across_a_step_is_ambiguous(self):
        position = 2 * PERIOD
        first = self.anchor(position)
        again = Anchor(position, first.mono_ns + 8_000_000, EPOCH + self.STEP)
        utc, evidence = self.map([first, again], position)
        self.assertEqual((utc, evidence["status"], evidence["reason"]), (None, "ambiguous", "capture_clock_step"))
        neighbours = [self.anchor(PERIOD), first, again, self.anchor(3 * PERIOD, EPOCH + self.STEP)]
        self.assertEqual(self.map(neighbours, position - 100)[0], first.utc_of(position - 100, RATE))
        later = self.map(neighbours, position + 100)[0]
        self.assertAlmostEqual(later, self.true_utc(position + 100, EPOCH + self.STEP), delta=10_000_000)
        same_clock = Anchor(position, first.mono_ns + 8_000_000, EPOCH)
        self.assertEqual(self.map([first, same_clock], position)[0], first.utc_ns)
        far_apart = Anchor(position, first.mono_ns + SECOND, EPOCH)
        self.assertEqual(self.map([first, far_apart], position)[1]["reason"], "capture_timestamp_inconsistent")

    def test_neighbours_that_disagree_about_a_sample_are_ambiguous(self):
        skewed = Anchor(2 * PERIOD, 100 * SECOND + 3 * SECOND, EPOCH)
        utc, evidence = self.map([self.anchor(PERIOD), skewed], PERIOD + 10)
        self.assertEqual((utc, evidence["reason"]), (None, "capture_timestamp_inconsistent"))


class AnchorRetentionTests(PlacedFixture):
    def test_pruning_keeps_both_observations_of_the_released_position(self):
        self.make()
        self.feed(1)
        start = self.start()
        self.assertTrue(start["accepted"], start)
        session = self.recorder.active
        position = self.position + PERIOD
        for offset in (0, 2 * SECOND):
            self.clock.offset = EPOCH + offset
            self.clock.mono += SECOND // 100
            anchor = dict(self.anchor(position))
            self.recorder.put_nowait(capture.Chunk(self.generation, self.position, PERIOD,
                                                   numbered(self.position, PERIOD), anchor))
            self.position += PERIOD
        wait_for(lambda: session.released >= position)
        session.trim_anchors()
        self.assertEqual([a.offset_ns for a in session.anchors if a.sample == position], [EPOCH, EPOCH + 2 * SECOND])
        self.assertEqual(session.utc_at(position)[1]["status"], "ambiguous")
        self.feed(2)
        wait_for(lambda: session.released >= self.position)
        session.trim_anchors()
        self.assertEqual(len(session.anchors), 1)                # and nothing accumulates afterwards
        self.assertTrue(self.stop(start["recording_id"])["accepted"])
        self.result()


class EndpointRecorderTests(PlacedFixture):
    def started(self, at=1, *, post=0, fed=3, **make):
        self.make(**make)
        self.feed(fed)
        return self.accepted(self.schedule("start", at_utc_ns=self.at(at, EPOCH), hold_back=True))

    def stop_at(self, recording, at, offset=EPOCH):
        self.accepted(self.schedule("stop", recording, at_utc_ns=self.at(at, offset)))

    def check(self, result, first, end, offset):
        self.assert_frames(result["recording_id"], first, end)
        self.assertEqual(result["accepted_end_sample"], end)
        self.assertEqual(result["end_sample_utc_ns"], None if offset is None else self.utc(end, offset))
        self.assertEqual(result["end_sample_utc"]["sample"], end)

    def test_a_historical_stop_is_not_redated_by_a_later_forward_step(self):
        recording = self.started()
        self.feed(2)
        self.clock.offset += 2 * SECOND
        self.feed(1)
        self.stop_at(recording, 4)
        result = self.result()
        self.check(result, RATE, 4 * RATE, EPOCH)
        self.assertEqual(result["first_sample_utc_ns"], self.utc(RATE, EPOCH))
        self.assertEqual(result["stop_placement"]["requested_utc_ns"], self.utc(4 * RATE, EPOCH))

    def test_a_future_stop_after_a_step_is_dated_in_its_own_segment(self):
        for step in (2 * SECOND, -2 * SECOND):
            with self.subTest(step=step):
                self.clock.offset = EPOCH
                self.position = 0
                recording = self.started()
                self.stop_at(recording, 6)
                self.feed(1)
                self.clock.offset += step
                self.feed(4)
                result = self.result()
                self.check(result, RATE, 6 * RATE, EPOCH + step)
                self.assertTrue(result["stop_placement"]["clock_stepped_while_pending"])

    def test_the_limit_inside_the_stepped_period_has_no_wall_time_but_exact_audio(self):
        with patch.object(manual_config, "SECONDS_PER_MINUTE", 1):
            self.make(max_duration=30)
            self.feed(3)
            first = RATE + PERIOD // 2
            recording = self.accepted(self.schedule("start", at_utc_ns=self.utc(first), hold_back=True))
            self.feed(28)                                   # through sample 31.0 s
            self.clock.offset += 2 * SECOND
            self.feed(1)
            result = self.result()
        self.check(result, first, first + 30 * RATE, None)
        self.assertEqual((result["end_sample_utc"]["status"], result["end_sample_utc"]["reason"]),
                         ("ambiguous", "capture_clock_step"))
        self.assertEqual(result["reason"], "duration_limit")
        self.assertEqual(result["recording_id"], recording)

    def test_interrupted_capture_is_dated_by_its_last_audio(self):
        recording = self.started()
        self.feed(1)
        self.clock.mono += 9 * SECOND                        # the loss is noticed long after
        self.recorder.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        result = self.complete()
        self.assertEqual(result["recording_id"], recording)
        self.assertEqual(result["end_sample_utc_ns"], self.utc(result["accepted_end_sample"], EPOCH))

    def test_without_wall_clock_evidence_the_end_is_unavailable_and_the_audio_unaffected(self):
        self.make()
        self.feed(2, timestamps=False)
        start = self.start()
        self.assertTrue(start["accepted"], start)
        first = self.recorder.active.first_sample
        self.feed(2, timestamps=False)
        self.assertTrue(self.stop(start["recording_id"])["accepted"])
        result = self.result()
        self.check(result, first, 4 * RATE, None)
        self.assertEqual(result["end_sample_utc"]["status"], "unavailable")
        self.assertIsNone(result["first_sample_utc_ns"])


class PlacementRevalidationTests(PlacedFixture):
    def reservations(self):
        return sorted(os.listdir(self.stages.path))

    def during_staging(self, action):
        original = self.stages.open_recording

        def slow(*args):
            action()
            return original(*args)

        return patch.object(self.stages, "open_recording", side_effect=slow)

    def request(self, at=1, command_id=None):
        return self.schedule("start", command_id=command_id, at_utc_ns=self.at(at, EPOCH), hold_back=True)

    def test_healthy_capture_during_slow_staging_keeps_a_retained_start(self):
        self.make()
        self.feed(3)
        with self.during_staging(lambda: self.feed(4)):
            recording = self.accepted(self.request())
        self.assertEqual((self.recorder.active.first_sample, self.recorder.active.start_sample), (RATE, RATE))
        self.assertEqual(self.recorder.active.parameters["at_utc_ns"], self.at(1, EPOCH))
        self.accepted(self.schedule("stop", recording, at_utc_ns=self.at(6, EPOCH)))
        result = self.result()
        self.assert_frames(recording, RATE, 6 * RATE)
        self.assertEqual(result["start_shortfall_frames"], 0)

    def test_audio_evicted_during_staging_is_reported_as_a_shortfall(self):
        self.make()
        self.recorder.ring.resize(5 * RATE)
        self.feed(3)
        with self.during_staging(lambda: self.feed(5)):
            self.accepted(self.request())
        session = self.recorder.active
        self.assertEqual(session.first_sample, 3 * RATE)
        self.assertEqual(session.accounting()["start_shortfall_frames"], 2 * RATE)
        self.recorder.command(str(uuid4()), "cancel", session.root_id, actor="user:1")
        self.complete()

    def refused_without_trace(self, action, reason):
        command = str(uuid4())
        params = {"at_utc_ns": self.at(1, EPOCH), "hold_back": True}
        with self.during_staging(action):
            reply = self.schedule("start", command_id=command, **params)
        self.assertEqual((reply["accepted"], reply["reason"]), (False, reason), reply)
        self.assertIsNone(self.recorder.active)
        self.assertEqual(self.reservations(), [])
        with patch.object(self.stages, "open_recording", side_effect=AssertionError("replay must not stage")):
            self.assertEqual(self.schedule("start", command_id=command, **params), reply)

    def test_a_stalled_capture_is_still_stale(self):
        self.make()
        self.feed(3)
        self.refused_without_trace(lambda: setattr(self.clock, "mono", self.clock.mono + 5 * SECOND),
                                   "capture_timestamp_stale")

    def test_a_new_generation_during_staging_is_refused(self):
        self.make()
        self.feed(3)

        def regenerate():
            self.recorder.capture_event("generation_start", generation=str(uuid4()),
                                        granted={"rate": RATE, "period": self.period})

        self.refused_without_trace(regenerate, "source_changed_before_start")

    def test_clock_steps_during_staging_are_refused_when_ambiguous(self):
        for step, fed, reason in ((-2 * SECOND, 1, "capture_clock_stepped_backward"),
                                  (2 * SECOND, 0, "capture_clock_step_unsettled")):
            with self.subTest(reason):
                self.clock.offset, self.position = EPOCH, 0
                self.make()
                self.feed(3)

                def stepped():
                    self.clock.offset += step
                    self.feed(fed)

                self.refused_without_trace(stepped, reason)

    def test_storage_failure_leaves_nothing_and_replays(self):
        self.make()
        self.feed(3)

        def fail():
            raise OSError("fixture storage")

        self.refused_without_trace(fail, "fixture storage")

    def test_a_projected_start_gets_its_confirmation_deadline_after_staging(self):
        self.make()
        self.feed(3)
        before, horizon = self.clock.mono, capture.STALL_PERIODS * SECOND // 10
        with self.during_staging(lambda: setattr(self.clock, "mono", before + SECOND // 4)):
            self.accepted(self.request(at=3.1))
        session = self.recorder.active
        self.assertEqual(session.start_boundary.deadline_ns, before + SECOND // 4 + horizon)
        self.clock.mono = before
        self.feed(1)
        self.assertEqual(session.end_reason, None)
        self.recorder.command(str(uuid4()), "cancel", session.root_id, actor="user:1")
        self.complete()

    def test_only_the_untouched_reservation_is_ever_removed(self):
        for label, spoil in (("audio", lambda stage, path: stage.append(b"audio")),
                             ("extra file", lambda stage, path: (path / "result.json").write_text("{}")),
                             ("unlisted note", lambda stage, path: stage.note("start.json", {}))):
            with self.subTest(label):
                name = str(uuid4())
                stage = self.stages.open_recording(name, "flac", 0)
                path = Path(self.stages.path) / name
                spoil(stage, path)
                kept = sorted(os.listdir(path))
                with self.assertRaises(storage.StorageIdentityError):
                    self.stages.discard(name, stage)
                self.assertEqual(sorted(os.listdir(path)), kept)
        name = str(uuid4())
        stage = self.stages.open_recording(name, "flac", 0)
        stage.note("start.json", {})
        self.stages.discard(name, stage, ("start.json",))
        self.assertFalse((Path(self.stages.path) / name).exists())


BOOTED = SECOND // 2


class Clock:
    """Synthetic boot, monotonic and wall clocks shared by recorder and authority."""

    monotonic = staticmethod(time.monotonic)

    def __init__(self):
        self.boot, self.mono, self.offset = "boot-a", 1000 * SECOND, EPOCH

    def monotonic_ns(self):
        return self.mono

    def time_ns(self):
        return self.mono + self.offset

    def clock(self):
        return {"boot_id": self.boot, "mono_ns": self.mono, "utc_ns": self.time_ns(), "boot_utc_ns": self.offset,
                "utc_verified": True, "sync_utc_ns": self.offset + 1}


class Durable(m2.M2Tests):
    """Recorder, durable authority and private staging on one synthetic clock; 30 s limit."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))
        self.clock = Clock()
        self.enterContext(patch("aircheck.manual.recorder.time", self.clock))
        self.boot()

    def boot(self):
        self.authority = Authority(self.clock.boot, staging=self.staging, station_zone="America/Chicago",
                                   destination=self.destination.binding.scope(), clock=self.clock.clock)
        self.r = Recorder(Config(RATE, Preset.FLAC, 0, 0, max_duration_minutes=30), {"pcm": "isolated"},
                          self.staging, self.authority, pump=Keep)
        self.rate = RATE
        self.new_generation()

    def new_generation(self):
        self.generation, self.position = str(uuid4()), 0
        self.r.capture_event("generation_start", generation=self.generation,
                             granted={"rate": RATE, "period": PERIOD})
        self.origin_mono = self.clock.mono
        self.play(1)

    def play(self, seconds):
        for _ in range(round(seconds * 10)):
            session = self.r.active
            if session and session.thread and session.thread.is_alive():
                wait_for(lambda: session.eof or session.queued_frames <= session.hold_frames + RATE)
            self.clock.mono += SECOND // 10
            end = self.position + PERIOD
            self.r.put_nowait(capture.Chunk(self.generation, self.position, PERIOD, numbered(self.position, PERIOD), {
                "sample": end, "htstamp_ns": self.clock.mono, "read_return_ns": self.clock.mono,
                "realtime_ns": self.clock.time_ns(), "realtime_mono_ns": self.clock.mono}))
            self.position = end

    def utc(self, sample):
        return self.origin_mono + sample * SECOND // RATE + self.clock.offset

    def finished(self):
        return wait_for(lambda: self.r.last if self.r.active is None else None)

    def start(self, **options):
        reply = self.r.command(str(uuid4()), "start", **options)
        self.assertTrue(reply["accepted"], reply)
        return reply["recording_id"]

    def interrupt(self):
        self.r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        return self.finished()

    def idle(self, seconds):
        self.clock.mono += round(seconds * SECOND)

    def resume(self):
        self.new_generation()
        self.r.try_continuation()
        return self.r.active

    def reboot(self, downtime, *, utc_shift=0):
        """A power loss: monotonic time restarts and the new boot's UTC may be off by ``utc_shift``."""
        wall = self.clock.time_ns() + round((downtime + utc_shift) * SECOND)
        self.clock.boot = f"boot-{uuid4().hex[:6]}"
        self.clock.mono = BOOTED          # the interruption must predate this boot
        self.clock.offset = wall - self.clock.mono
        self.boot()
        self.authority.initialize()

    def legs(self, root):
        return list(Leg.objects.filter(recording_id=root).order_by("ordinal"))

    def directories(self):
        return sorted(name for name in os.listdir(self.staging.binding.root) if not name.startswith("."))

    def closed(self, root, reason):
        row = Recording.objects.get(pk=root)
        self.assertEqual((row.open, row.cancelled.get("reason")), (False, reason))

    def slow_staging(self, seconds):
        original = self.staging.open_recording

        def slow(*args):
            self.play(seconds)
            return original(*args)

        return patch.object(self.staging, "open_recording", side_effect=slow)


class ContinuationDurationTests(Durable):
    def first_leg(self, played=5):
        root = self.start()
        origin = self.r.active.span["origin"]["mono_ns"]
        self.play(played)
        self.interrupt()
        return root, origin

    def check_leg(self, session, offset_ns):
        leg = Leg.objects.get(pk=session.recording_id)
        self.assertEqual(session.span["offset_ns"], offset_ns)
        self.assertEqual(leg.manifest["span"]["offset_ns"], offset_ns)
        self.assertEqual(session.limit_sample - session.first_sample, (30 * SECOND - offset_ns) * RATE // SECOND)

    def run_to_limit(self, root, session):
        remaining = session.limit_sample - session.first_sample
        self.play(remaining / RATE + 1)
        result = self.finished()
        self.assertEqual((result["reason"], result["accepted_end_sample"] - result["accepted_first_sample"],
                          result["input_bytes"]), ("duration_limit", remaining, remaining * 4))
        self.closed(root, "duration_limit")
        return remaining

    def test_slow_staging_is_charged_and_the_limit_cannot_be_exceeded(self):
        root, origin = self.first_leg()
        self.idle(14)
        self.new_generation()
        with self.slow_staging(4):
            self.r.try_continuation()
        session = self.r.active
        offset = session.span["origin"]["mono_ns"] - origin
        self.assertEqual(offset, 24 * SECOND)
        self.check_leg(session, offset)
        remaining = self.run_to_limit(root, session)
        self.assertEqual(offset + remaining * SECOND // RATE, 30 * SECOND)

    def test_a_continuation_close_to_the_limit_gets_exactly_what_is_left(self):
        root, origin = self.first_leg()
        self.idle(22.5)
        session = self.resume()
        self.check_leg(session, session.span["origin"]["mono_ns"] - origin)
        self.assertEqual(self.run_to_limit(root, session), RATE * 3 // 2)

    def test_staging_that_uses_up_the_remainder_is_refused_cleanly(self):
        root, _ = self.first_leg()
        self.idle(21)
        self.new_generation()
        before = self.directories()
        unreached = AssertionError("a spent leg is refused before any manifest or commit")
        with self.slow_staging(4), patch.object(self.authority, "continue_recording", side_effect=unreached):
            self.r.try_continuation()
        self.assertIsNone(self.r.active)
        self.closed(root, "duration_limit")
        self.assertEqual((len(self.legs(root)), self.directories()), (1, before))
        self.r.try_continuation()
        self.assertEqual((len(self.legs(root)), self.directories()), (1, before))

    def test_each_further_continuation_adds_to_the_span(self):
        root, origin = self.first_leg()
        offsets = [0]
        for _ in range(3):
            self.idle(2)
            session = self.resume()
            self.check_leg(session, session.span["origin"]["mono_ns"] - origin)   # same boot: monotonic, exact
            offsets.append(session.span["offset_ns"])
            self.play(1)
            self.interrupt()
        self.assertEqual(offsets, sorted(set(offsets)))
        self.assertEqual(len(self.legs(root)), 4)

    def test_expiry_between_the_first_sample_and_the_commit_is_refused_cleanly(self):
        root, _ = self.first_leg()
        original = self.authority.continue_recording

        def delayed(manifest):
            self.clock.mono += 30 * SECOND
            return original(manifest)

        self.new_generation()
        before = self.directories()
        with patch.object(self.authority, "continue_recording", side_effect=delayed):
            self.r.try_continuation()
        self.assertIsNone(self.r.active)
        self.closed(root, "duration_limit")
        self.assertEqual((len(self.legs(root)), self.directories()), (1, before))

    def test_a_manifest_whose_offset_is_not_the_proven_one_is_not_admitted(self):
        for change in ({"offset_ns": 0}, {"limit_seconds": 60}, {"origin": None}):
            with self.subTest(change):
                root, _ = self.first_leg()
                manifest = Session.manifest

                def altered(session):
                    result = manifest(session)
                    return dict(result, span=dict(result["span"], **change))

                with patch.object(Session, "manifest", altered):
                    self.assertIsNone(self.resume())
                self.closed(root, "continuation_duration_unproven")
                self.assertEqual(len(self.legs(root)), 1)
                self.new_generation()

    def test_an_unproven_earlier_span_grants_nothing(self):
        root, _ = self.first_leg()
        leg = self.legs(root)[0]
        Leg.objects.filter(pk=leg.pk).update(manifest={k: v for k, v in leg.manifest.items() if k != "span"})
        self.assertIsNone(self.resume())
        self.closed(root, "duration_limit")

    def test_an_interrupted_durable_admission_keeps_its_uncertain_reservation(self):
        root, _ = self.first_leg()
        self.new_generation()
        before = self.directories()
        with patch.object(self.authority, "continue_recording", side_effect=DatabaseError("fixture lost commit")):
            self.r.try_continuation()
        self.assertIsNone(self.r.active)
        self.assertIsNotNone(self.r.authority_issue)
        self.assertEqual(len(self.legs(root)), 1)
        self.assertEqual(len(self.directories()), len(before) + 1)      # outcome unknown: never deleted

    def test_a_failed_staging_directory_is_not_left_behind(self):
        before = self.directories()
        with patch.object(storage, "Stage", side_effect=OSError("fixture source")):
            reply = self.r.command(str(uuid4()), "start")
        self.assertEqual((reply["accepted"], reply["reason"]), (False, "fixture source"))
        self.assertEqual(self.directories(), before)


class RebootDurationTests(Durable):
    def interrupted(self, played=5):
        root = self.start()
        first = self.r.active.span["origin"]["utc_ns"]
        self.play(played)
        self.interrupt()
        return root, first

    def test_accepted_clock_skew_never_returns_spent_time(self):
        for shift in (-4, 4):
            with self.subTest(shift=shift):
                root, _ = self.interrupted()
                true_start = self.clock.mono - 5 * SECOND
                before = self.clock.mono
                self.reboot(10, utc_shift=shift)
                session = self.resume()
                actual = (before - true_start) + 10 * SECOND + (self.clock.mono - BOOTED)
                offset = session.span["offset_ns"]
                self.assertGreaterEqual(offset, actual)
                self.assertEqual(offset, actual + shift * SECOND + restart.CLOCK_TOLERANCE_NS)
                self.assertEqual(Leg.objects.get(pk=session.recording_id).manifest["span"]["offset_ns"], offset)
                self.r.command(str(uuid4()), "stop", root)
                self.finished()

    def test_a_step_before_the_interruption_is_reported_not_refused(self):
        # r0155 recovery policy: before, an unverified interruption UTC refused the continuation.
        root = self.start()
        true_start = self.clock.mono
        self.play(2)
        self.clock.offset += 6 * SECOND
        self.play(2)
        before = self.clock.mono
        self.interrupt()
        self.reboot(5)
        session = self.resume()
        self.assertIsNotNone(session)
        manifest = Leg.objects.get(pk=session.recording_id).manifest
        self.assertIs(manifest["interruption_before"]["utc_verified"], False)
        actual = (before - true_start) + 5 * SECOND + (self.clock.mono - BOOTED)
        self.assertEqual(session.span["offset_ns"], actual + restart.CLOCK_TOLERANCE_NS)
        self.r.command(str(uuid4()), "stop", root)
        self.finished()

    def test_near_the_limit_the_allowance_closes_the_recording(self):
        root, _ = self.interrupted()
        self.reboot(19)                                 # 25 s really spent; 30 s cannot be ruled out
        self.assertIsNone(self.resume())
        self.closed(root, "duration_limit")
        self.assertEqual(len(self.legs(root)), 1)

    def test_each_reboot_is_charged_once_and_same_boot_legs_not_at_all(self):
        root, _ = self.interrupted(played=2)
        self.reboot(1)                                   # then 2 s of new audio before the leg
        second = self.resume()
        first_crossing = second.span["offset_ns"]
        origin = second.span["origin"]["mono_ns"]
        self.assertEqual(first_crossing, (2 + 1 + 2) * SECOND + restart.CLOCK_TOLERANCE_NS)
        self.play(2)
        self.interrupt()
        self.idle(1)
        third = self.resume()                            # same boot: monotonic, no new allowance
        self.assertEqual(third.span["offset_ns"], first_crossing + third.span["origin"]["mono_ns"] - origin)
        spent, origin = third.span["offset_ns"], third.span["origin"]["mono_ns"]
        self.play(1)
        inside = self.clock.mono - origin
        self.interrupt()
        self.reboot(1)
        fourth = self.resume()
        self.assertEqual(fourth.span["offset_ns"],
                         spent + inside + (1 + 2) * SECOND + restart.CLOCK_TOLERANCE_NS)
        self.r.command(str(uuid4()), "stop", root)
        self.finished()


class UntrustedRebootTests(Durable):
    """Across a reboot the span rests on UTC. Uncertain capture dating is charged, not refused (r0155).

    Before r0155 the first sample's UTC had to agree with the wall clock within
    50 ms or no continuation started. Now the later of its datings is charged, so
    a disagreement costs remaining time and never returns any; a dating that
    spends the limit preserves the earlier leg instead.
    """

    def interrupted_then_rebooted(self):
        self.new_generation()
        self.r.pump = encoder.Pump                       # a real source, so it can be published
        root = self.start()
        self.true_start = self.clock.mono
        self.play(3)
        self.before = self.clock.mono
        self.interrupt()
        self.reboot(10)
        self.assertEqual(Recording.objects.get(pk=root).state, "waiting")
        return root

    def capture(self, *anchors):
        """A new generation of two periods whose anchors are (hardware periods, wall correction) or None."""
        self.generation, self.position = str(uuid4()), 0
        self.r.capture_event("generation_start", generation=self.generation,
                             granted={"rate": RATE, "period": PERIOD})
        for anchor in anchors:
            self.clock.mono += SECOND // 10
            raw = {}
            if anchor:
                periods, correction = anchor
                raw = {"sample": int(periods * PERIOD), "htstamp_ns": self.clock.mono,
                       "realtime_mono_ns": self.clock.mono,
                       "realtime_ns": self.clock.time_ns() + correction * SECOND}
            self.r.put_nowait(capture.Chunk(self.generation, self.position, PERIOD,
                                            numbered(self.position, PERIOD), raw))
            self.position += PERIOD

    def check_continued(self, root, overcharge=0, heard_early_ns=0):
        """Continued, charged the real time to its first sample (as the anchors place it), plus ``overcharge`` s."""
        self.r.try_continuation()
        session = self.r.active
        self.assertIsNotNone(session)
        heard = self.clock.mono - heard_early_ns
        actual = (self.before - self.true_start) + 10 * SECOND + (heard - BOOTED)
        self.assertEqual(session.span["offset_ns"], actual + overcharge * SECOND + restart.CLOCK_TOLERANCE_NS)
        self.r.command(str(uuid4()), "stop", root)
        self.finished()
        self.assertEqual(len(self.legs(root)), 2)

    def check_refused_and_preserved(self, root, reason):
        before = self.directories()
        self.r.try_continuation()
        self.assertIsNone(self.r.active)
        self.closed(root, reason)
        self.assertEqual((len(self.legs(root)), self.directories()), (1, before))
        worker = maintenance.Worker(self.authority, self.staging, self.destination)
        for _ in range(4):
            worker.tick()
        leg = self.legs(root)[0]
        self.assertEqual((leg.state, leg.recovered), ("published", True), leg.problem)
        self.assertGreaterEqual(leg.publication["frames"], 3 * RATE)

    def test_a_correction_between_the_neighbouring_reads(self):
        root = self.interrupted_then_rebooted()
        self.capture((1.5, -8), (3, 0))
        # The nearest anchor (1.5 periods, read 0.1 s before now) dates the ring end (2 periods) 50 ms ago.
        self.check_continued(root, heard_early_ns=PERIOD * SECOND // RATE // 2)

    def test_no_wall_clock_evidence_at_all(self):
        root = self.interrupted_then_rebooted()
        self.capture(None, None)
        self.check_continued(root)                       # dated by the wall clock now

    def test_a_correction_since_the_newest_read(self):
        for correction in (-8, -3600, 8):                # the anchors agree with each other, not with now
            with self.subTest(correction=correction):
                root = self.interrupted_then_rebooted()
                self.capture((1, correction), (2, correction))
                self.check_continued(root, overcharge=max(correction, 0))

    def test_a_dating_that_spends_the_limit_preserves_the_earlier_leg(self):
        root = self.interrupted_then_rebooted()
        self.capture((1, 3600), (2, 3600))               # capture says an hour later than the clock now
        self.check_refused_and_preserved(root, "duration_limit")

    def test_a_same_boot_continuation_does_not_depend_on_utc(self):
        root = self.start()
        self.play(3)
        self.interrupt()
        self.capture((1.5, -8), (3, 0))
        self.r.try_continuation()
        self.assertIsNotNone(self.r.active)
        self.assertEqual(self.r.active.first_sample_utc["status"], "ambiguous")
        self.assertLess(self.r.active.span["offset_ns"], 5 * SECOND)
        self.r.command(str(uuid4()), "stop", root)
        self.finished()


class AcceptedStopEvidenceTests(Durable):
    def terminal(self, root, accepted, result):
        leg = Leg.objects.get(pk=root)
        for evidence in (result, leg.result):
            self.assertEqual(evidence["stop_command_id"], accepted)
        row = Recording.objects.get(pk=root)
        self.assertEqual(row.cancelled["command_id"], accepted)
        self.assertEqual(self.staging.cancellation(root)["evidence"]["command_id"], accepted)

    def refused(self, root, **options):
        command = str(uuid4())
        reply = self.r.command(command, "stop", root, **options)
        self.assertEqual((reply["accepted"], reply["reason"]), (False, "manual_recording_is_not_active"), reply)
        self.assertEqual(Receipt.objects.get(pk=command).response, reply)
        self.assertEqual(self.r.command(command, "stop", root, **options), reply)
        return command

    def test_a_manual_post_roll_keeps_the_accepted_stop(self):
        self.r.configure(Config(RATE, Preset.FLAC, 0, 3, max_duration_minutes=30))
        root = self.start(actor="user:1")
        self.play(1)
        accepted = str(uuid4())
        reply = self.r.command(accepted, "stop", root, actor="user:1")
        self.assertTrue(reply["accepted"], reply)
        request, stop_sample = self.r.active.stop_request, self.r.active.stop_sample
        self.play(1)
        later = self.refused(root, actor="user:2")
        self.refused(root, actor=protocol.scheduler_actor(uuid4()))
        self.assertEqual((self.r.active.stop_command, self.r.active.stop_request, self.r.active.stop_sample),
                         (accepted, request, stop_sample))
        self.assertEqual(self.r.command(accepted, "stop", root, actor="user:1"), reply)
        with self.assertRaises(CommandConflict):
            self.r.command(accepted, "stop", root, actor="user:2")
        with self.assertRaises(CommandConflict):
            self.r.command(later, "stop", root, actor="user:1")
        self.play(3)
        result = self.finished()
        self.assertEqual(result["post_roll_frames"], 3 * RATE)
        self.terminal(root, accepted, result)

    def test_a_scheduler_stop_future_or_historical_survives_later_commands(self):
        for name, delta in (("future", 3), ("historical", -1)):
            with self.subTest(name):
                actor = protocol.scheduler_actor(uuid4())
                root = self.start(actor=actor, placement={"hold_back": True, "post_roll": 0,
                                                          "at_utc_ns": self.utc(self.position)})
                self.play(3)
                at = self.utc(self.position + delta * RATE)
                accepted = str(uuid4())
                reply = self.r.command(accepted, "stop", root, actor=actor, placement={"at_utc_ns": at})
                self.assertTrue(reply["accepted"], reply)
                if self.r.active:
                    self.refused(root, actor="user:9")
                    self.refused(root, actor=actor, placement={"at_utc_ns": at + SECOND})
                self.play(4)
                result = self.finished()
                self.refused(root, actor="user:9")
                self.assertEqual(self.r.last["stop_command_id"], accepted)
                self.assertEqual(result["stop_placement"]["requested_utc_ns"], at)
                self.terminal(root, accepted, result)

    def test_a_refused_stop_writes_no_witness_when_none_could_be_written_before(self):
        self.r.configure(Config(RATE, Preset.FLAC, 0, 3, max_duration_minutes=30))
        root = self.start()
        accepted = str(uuid4())
        with patch.object(self.staging, "record_cancellation", side_effect=OSError("fixture disk")):
            self.assertTrue(self.r.command(accepted, "stop", root)["accepted"])
        self.assertEqual(self.r.active.stop_command, accepted)
        self.refused(root)
        self.assertIsNone(self.staging.cancellation(root))
        self.play(4)
        self.assertEqual(self.finished()["stop_command_id"], accepted)

    def test_a_stop_that_loses_to_the_duration_limit_names_nothing(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        class Held(Keep):
            def run(self):
                gate.wait(5)
                return super().run()

        self.r.pump = Held
        root = self.start()
        self.r.active.limit = 40 * RATE                           # let the held encoder's queue reach the limit
        for _ in range(310):
            self.clock.mono += SECOND // 10
            self.r.put_nowait(capture.Chunk(self.generation, self.position, PERIOD, numbered(self.position, PERIOD), {}))
            self.position += PERIOD
        self.assertEqual(self.r.active.end_reason, "duration_limit")
        Recording.objects.filter(pk=root).update(open=False, state="ended", cancelled={"reason": "duration_limit"})
        self.refused(root)
        self.assertIsNone(self.r.active.stop_command)
        self.assertIsNone(self.staging.cancellation(root))
        gate.set()
        self.assertIsNone(self.finished()["stop_command_id"])

    def test_a_commit_refused_after_the_cut_does_not_name_the_command(self):
        self.r.configure(Config(RATE, Preset.FLAC, 0, 3, max_duration_minutes=30))
        root = self.start()
        with patch.object(self.authority, "stop", return_value={"accepted": False, "reason": "closed elsewhere"}):
            self.assertFalse(self.r.command(str(uuid4()), "stop", root)["accepted"])
        self.assertIsNone(self.r.active.stop_command)
        self.play(4)
        self.assertIsNone(self.finished()["stop_command_id"])

    def test_a_manual_stop_still_ends_audio_when_the_database_is_unreachable(self):
        root = self.start()
        self.play(1)
        down = DatabaseError("fixture down")
        with patch.object(self.authority, "opening_authority", side_effect=down), \
             patch.object(self.authority, "stop", side_effect=down):
            reply = self.r.command(str(uuid4()), "stop", root)
        self.assertEqual((reply["accepted"], reply["uncertain"]), (False, True))
        self.finished()
        self.assertIsNotNone(self.staging.cancellation(root))


# Reuse the M2 fixtures without running the M2 tests a second time.
for _class in (Durable, ContinuationDurationTests, RebootDurationTests, UntrustedRebootTests,
               AcceptedStopEvidenceTests):
    for _name in dir(m2.M2Tests):
        if _name.startswith("test_") and _name not in vars(_class):
            setattr(_class, _name, None)
