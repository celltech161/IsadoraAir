"""2.1-B Release B: the coordinator driving the real recorder.

Each scenario runs the real Recorder, the durable Authority on disposable
PostgreSQL, the real FLAC encoder process and the real publication worker.
Station audio is fed in 100 ms periods on a virtual clock that both the
recorder and the coordinator read, and the engine's play evidence
(LogItem.played_at, PlayEvent) is written at the virtual instants it would be.
"""
import threading
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.db import DatabaseError
from django.test import TestCase

from aircheck.manual import capture, maintenance
from aircheck.manual import config as manual_config
from aircheck.manual.config import FRAME_BYTES, Config, Preset
from aircheck.manual.recorder import Recorder
from aircheck.models import (ManualAircheckConfig, ManualRecording, ManualRecordingLeg, RecordingCoverage,
                             RecordingOccurrence, RecordingRule)
from aircheck.scheduling import coordinator as coordination
from aircheck.scheduling.coordinator import Coordinator, coverage_report
from aircheck.tests import test_manual_aircheck_m2 as m2
from aircheck.tests.test_manual_aircheck import wait_for
from aircheck.tests.scheduled_recording_support import MONDAY, ZONE, local
from library.models import LogItem, PlayEvent, PlayEventSegment, PlaylistLog, Rotation
from monitoring.models import SystemEvent

UTC = dt_timezone.utc
SECOND = 10**9
RATE = 44100
PERIOD = RATE // 10
BASE = local(MONDAY, 6, 58)


class VirtualClock:
    """The recorder's clocks, advanced only by the audio fed."""

    monotonic = staticmethod(__import__("time").monotonic)       # worker progress stays real

    def __init__(self, start):
        self.mono = 5000 * SECOND
        self.offset = int(start.timestamp()) * SECOND - self.mono

    def monotonic_ns(self):
        return self.mono

    def time_ns(self):
        return self.mono + self.offset

    def now(self):
        return datetime.fromtimestamp(self.time_ns() / SECOND, tz=UTC)


class InProcess:
    """The scheduler command path without the socket (the socket is tested separately)."""

    def __init__(self, recorder):
        self.recorder = recorder
        self.sent = []
        self.lose_reply = 0

    def command(self, action, command, target, actor, placement):
        self.sent.append((action, command, target, actor, placement))
        reply = self.recorder.command(command, action, target, actor=actor, placement=placement)
        if self.lose_reply:
            self.lose_reply -= 1
            raise OSError("fixture: reply lost after the recorder accepted")
        return reply

    def probe(self, at_utc_ns):
        return self.recorder.probe_start(at_utc_ns)


class Harness(m2.M2Tests):
    # Station pre-roll/post-roll. Release D applies them to Follow Program too;
    # scenarios written for Release B's program boundaries pin them at zero,
    # where Release D keeps the Release B behaviour exactly.
    HANDLES = (2, 3)

    def setUp(self):
        super().setUp()
        self.clock = VirtualClock(BASE)
        self.enterContext(patch("aircheck.manual.recorder.time", self.clock))
        pre_roll, post_roll = self.HANDLES
        ManualAircheckConfig.objects.bulk_create([ManualAircheckConfig(pk=1, enabled=True, preset="flac",
                                                                       pre_roll=pre_roll, post_roll=post_roll)])
        self.morning = Rotation.objects.create(name="Morning Show")
        self.talk = Rotation.objects.create(name="Talk Hour")
        self.music = Rotation.objects.create(name="Music")
        self.script = []
        self.logs = {}

    # --------------------------------------------------------------- station
    def start_recorder(self, *, max_minutes=240, register=False):
        self.authority = self.new_authority(register)
        self.r = Recorder(Config(RATE, Preset.FLAC, 0, 0, max_duration_minutes=max_minutes), {"pcm": "isolated"},
                          self.staging, self.authority)
        self.rate = RATE
        self.new_generation()
        self.transport = InProcess(self.r)
        self.coordinator = Coordinator(self.transport, zone=ZONE, now=self.clock.now)
        self.r.coordinator, self.r.continuation_gate = self.coordinator, self.coordinator.continuation_gate
        self.coordinator.capture_progress = getattr(self.r, "carried_capture_progress", None)
        self.worker = maintenance.Worker(self.authority, self.staging, self.destination)
        self.addCleanup(self.stop_encoder)
        self.advance(3, tick=False)

    def stop_encoder(self):
        session = self.r.active
        if session:
            with self.r.lock:
                session.fail_input("test cleanup")
            session.thread.join(5)

    def new_generation(self):
        self.generation, self.position = str(uuid4()), 0
        self.r.capture_event("generation_start", generation=self.generation, granted={"rate": RATE, "period": PERIOD})

    def feed_period(self):
        session = self.r.active
        if session and session.thread.is_alive():
            wait_for(lambda: session.eof or session.queued_frames <= session.hold_frames + RATE, timeout=10)
        self.clock.mono += SECOND // 10
        end = self.position + PERIOD
        anchor = {"sample": end, "htstamp_ns": self.clock.mono, "read_return_ns": self.clock.mono,
                  "realtime_ns": self.clock.time_ns()}
        self.r.put_nowait(capture.Chunk(self.generation, self.position, PERIOD, bytes(PERIOD * FRAME_BYTES), anchor))
        self.position = end

    def advance(self, seconds, *, tick=True):
        for _ in range(int(seconds)):
            for _ in range(10):
                self.feed_period()
            now = self.clock.now()
            while self.script and self.script[0][0] <= now:
                self.script.pop(0)[1]()
            if tick:
                self.coordinator.tick()

    def until(self, predicate, limit=400):
        for _ in range(limit):
            if predicate():
                return
            self.advance(1)
        rows = [(o.label, o.mode, o.state, o.outcome, o.actual_start, o.actual_end)
                for o in RecordingOccurrence.objects.all()]
        raise AssertionError(f"scenario did not reach the expected state: {rows} "
                             f"coverage={list(RecordingCoverage.objects.values_list('role', 'ended_at', 'end_reason'))} "
                             f"fault={self.coordinator.fault}")

    def settle(self):
        """Let the last recording drain, then let the coordinator conclude."""
        if self.r.active:
            self.until(lambda: self.r.active is None)
        wait_for(lambda: not ManualRecordingLeg.objects.filter(state="writing", result={}).exists(), timeout=10)
        self.advance(2)

    # ------------------------------------------------------------- programs
    def log(self, hour, content, count=3):
        plan = [{"minute": 0, "kind": "rotation", "id": content.pk, "name": content.name, "block_id": None,
                 "origin": "weekly", "elapsed": False}]
        log = PlaylistLog.objects.create(date=MONDAY, hour=hour, status="approved", segment_plan=plan)
        items = [LogItem.objects.create(playlist_log=log, position=i, scheduled_time=local(MONDAY, hour, i),
                                        track_title=f"{content.name} {i}", segment_minute=0) for i in range(count)]
        self.logs[hour] = items
        return items

    def airs(self, item, at, length):
        """Script the engine: the element starts at ``at`` and ends after ``length`` seconds."""
        def begin():
            LogItem.objects.filter(pk=item.pk).update(played_at=at)
            PlayEvent.objects.create(log_item_id_snapshot=item.pk, started_at=at, duration_evidence_state="active")

        def end():
            PlayEvent.objects.filter(log_item_id_snapshot=item.pk).update(
                ended_at=at + timedelta(seconds=length), duration_evidence_state="complete")
        self.script.extend([(at, begin), (at + timedelta(seconds=length), end)])
        self.script.sort(key=lambda entry: entry[0])

    def rule(self, kind, **fields):
        rule = RecordingRule(uuid=uuid4(), kind=kind, **fields)
        rule.full_clean()
        rule.save()
        return rule

    def at(self, seconds):
        return BASE + timedelta(seconds=seconds)

    # ------------------------------------------------------------- evidence
    def occurrence(self, content=None, *, mode="program"):
        rows = RecordingOccurrence.objects.filter(mode=mode)
        if content is not None:
            rows = rows.filter(content_id=content.pk)
        return rows.get()

    def state(self, content=None, *, mode="program"):
        rows = RecordingOccurrence.objects.filter(mode=mode)
        if content is not None:
            rows = rows.filter(content_id=content.pk)
        row = rows.first()
        return row.state if row else None

    def concluded(self, content=None, *, mode="program"):
        return lambda: self.state(content, mode=mode) in ("completed", "partial", "missed", "cancelled")

    def captured(self, occurrence):
        """[(first, end)] of every leg of every recording that covered it, from the recorder's own evidence."""
        roots = RecordingCoverage.objects.filter(occurrence=occurrence).values_list("recording_id", flat=True)
        spans = []
        for leg in ManualRecordingLeg.objects.filter(recording_id__in=roots).order_by("started_at"):
            spans.append((coordination.from_ns(leg.result["first_sample_utc_ns"]),
                          coordination.from_ns(leg.result["end_sample_utc_ns"])))
        return spans

    def assert_near(self, actual, expected, seconds=0.25):
        self.assertLessEqual(abs((actual - expected).total_seconds()), seconds, (actual, expected))


class ProgramRecordingTests(Harness):
    HANDLES = (0, 0)              # Release B program boundaries; Release D handles: test_release_d_handles

    def test_follow_program_records_from_first_element_through_its_fade_and_publishes(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning, library="off")
        self.start_recorder(register=True)
        self.airs(a[0], self.at(30), 40)                  # 06:58:30 opening element / legal ID
        self.airs(a[1], self.at(70), 60)                  # 06:59:10, runs to 07:00:10
        self.airs(b[0], self.at(120), 50)                 # 07:00:00: the next program, overlapping the fade
        self.until(self.concluded(self.morning))
        occurrence = self.occurrence(self.morning)
        self.assertEqual(occurrence.state, "completed", occurrence.outcome)
        self.assertEqual(occurrence.actual_start, self.at(30))
        self.assertEqual(occurrence.actual_end, self.at(130))
        self.assertEqual(occurrence.evidence["end_reason"], "next_program_started")
        [(first, end)] = self.captured(occurrence)
        self.assert_near(first, self.at(30))
        self.assert_near(end, self.at(130) + coordination.end_margin())
        root = ManualRecording.objects.get()
        self.assertTrue(root.authority.startswith("scheduler:"))
        self.assertTrue(root.name.startswith("Morning-Show-20270111-0600-"), root.name)
        self.assertEqual([c[0] for c in self.transport.sent], ["start", "stop"])
        leg = ManualRecordingLeg.objects.get()
        for _ in range(3):
            self.worker.tick()
        leg.refresh_from_db()
        self.assertEqual((leg.state, leg.library_state), ("published", "disabled"))   # the rule said "off"
        self.assertTrue((Path(self.destination.binding.output) / leg.publication["name"]).is_file())

    def test_short_overlap_combines_with_both_openings_and_fades_intact(self):
        a, b, c = self.log(6, self.morning), self.log(7, self.talk), self.log(8, self.music)
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk, library="on")
        self.start_recorder()
        self.airs(a[0], self.at(20), 90)                  # A ends 06:59:50
        self.airs(b[0], self.at(80), 60)                  # B starts 06:59:20: 30 s inside A's tail
        self.airs(c[0], self.at(141), 30)
        self.until(self.concluded(self.talk))
        self.settle()
        first, second = self.occurrence(self.morning), self.occurrence(self.talk)
        self.assertEqual((first.state, second.state), ("completed", "completed"), (first.outcome, second.outcome))
        self.assertEqual(ManualRecording.objects.count(), 1)
        [(first_sample, last_sample)] = self.captured(first)
        self.assertEqual(self.captured(second), [(first_sample, last_sample)])
        self.assert_near(first_sample, self.at(20))
        self.assertTrue(first.outcome["combined"] and second.outcome["combined"])
        self.assertEqual(second.actual_start, self.at(80))
        self.assertEqual(first.actual_end, self.at(110))
        self.assert_near(last_sample, second.actual_end + coordination.end_margin())
        from aircheck.scheduling.publication import register_library

        self.assertFalse(register_library(ManualRecording.objects.get()))

    def test_long_overlap_is_one_truthful_combined_recording(self):
        a, b, c = self.log(6, self.morning), self.log(7, self.talk), self.log(8, self.music)
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder()
        self.airs(a[0], self.at(10), 170)                 # A ends 07:01:00
        self.airs(b[0], self.at(40), 100)                 # B starts 06:58:40: 140 s before A ends
        self.airs(c[0], self.at(180), 20)
        self.until(self.concluded(self.talk))
        self.settle()
        first, second = self.occurrence(self.morning), self.occurrence(self.talk)
        self.assertEqual(ManualRecording.objects.count(), 1)
        self.assertEqual((first.state, second.state), ("completed", "completed"), (first.outcome, second.outcome))
        self.assertTrue(first.outcome["combined"] and second.outcome["combined"])
        self.assertEqual(second.outcome["combined_reason"], "handoff_opening_priority")
        self.assertEqual(sorted(RecordingCoverage.objects.values_list("role", flat=True)), ["associated", "opened"])
        [(start, end)] = self.captured(first)
        self.assert_near(start, self.at(10))
        self.assert_near(end, self.at(180) + coordination.end_margin())            # through B's end

    def test_sequential_handoff_keeps_the_successor_opening_in_combined_coverage(self):
        a, b, c = self.log(6, self.morning), self.log(7, self.talk), self.log(8, self.music)
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder()
        self.airs(a[0], self.at(10), 40)
        self.airs(b[0], self.at(55), 30)                  # a 5 s gap
        self.airs(c[0], self.at(90), 30)
        self.until(self.concluded(self.talk))
        self.settle()
        self.assertEqual([o.state for o in RecordingOccurrence.objects.order_by("nominal_start")],
                         ["completed", "completed"])
        self.assertEqual(ManualRecording.objects.count(), 1)

    def test_a_program_that_starts_after_the_prior_recording_closes_gets_a_separate_file(self):
        a, b, c = self.log(6, self.morning), self.log(7, self.talk), self.log(8, self.music)
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder()
        self.airs(a[0], self.at(10), 105)
        self.airs(b[0], self.at(155), 30)
        self.airs(c[0], self.at(190), 30)
        self.until(self.concluded(self.talk))
        self.settle()
        self.assertEqual(ManualRecording.objects.count(), 2)
        first, second = self.occurrence(self.morning), self.occurrence(self.talk)
        self.assertEqual((first.state, second.state), ("completed", "completed"))
        self.assertEqual(first.actual_end, self.at(115))
        first_end = self.captured(first)[0][1]
        self.assertGreaterEqual(first_end, self.at(115) + coordination.end_margin())
        self.assertLess(first_end, self.at(155))
        self.assert_near(self.captured(second)[0][0], self.at(155))

    def test_late_start_is_truthfully_partial(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        self.airs(a[0], self.at(5), 200)
        self.airs(b[0], self.at(205), 20)
        # The coordinator is down for the first 150 s of the program; the ring holds 120 s.
        for _ in range(155):
            self.advance(1, tick=False)
        self.until(self.concluded(self.morning))
        occurrence = self.occurrence(self.morning)
        self.assertEqual(occurrence.state, "partial")
        [(first, end)] = self.captured(occurrence)
        self.assertGreater(first, self.at(5) + timedelta(seconds=20))
        self.assertLess(first, self.at(60))                                      # recovered from the ring
        self.assertEqual(occurrence.outcome["captured"]["first_captured"], first.isoformat())
        leg = ManualRecordingLeg.objects.get()
        self.assertGreater(leg.result["start_shortfall_frames"], 0)

    def test_never_aired_program_is_missed_and_reported_once(self):
        self.log(6, self.morning)
        b, c = self.log(7, self.talk), self.log(8, self.music)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        self.airs(b[0], self.at(20), 30)
        self.until(lambda: self.state(self.morning) == "missed")
        self.assertEqual(self.occurrence(self.morning).outcome["reason"], "not_aired")
        self.advance(5)
        events = SystemEvent.objects.filter(dedupe_key__startswith="aircheck|scheduled-missed|")
        self.assertEqual(events.count(), 1)
        self.assertEqual(ManualRecording.objects.count(), 0)


class ManualCoexistenceTests(Harness):
    def test_manual_recording_covers_the_program_and_the_scheduler_continues_after_it(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        manual = self.r.command(str(uuid4()), "start", actor="user:7")
        self.assertTrue(manual["accepted"])
        self.airs(a[0], self.at(20), 100)
        self.airs(b[0], self.at(120), 20)
        self.until(lambda: RecordingCoverage.objects.filter(role="manual").exists())
        self.assertFalse([s for s in self.transport.sent if s[0] == "start"])         # no competing Start
        self.assertEqual(ManualRecording.objects.get(pk=manual["recording_id"]).name.split("-")[0], "manual")
        self.advance(30)
        stopped_at = self.clock.now()
        self.assertTrue(self.r.command(str(uuid4()), "stop", manual["recording_id"], actor="user:7")["accepted"])
        self.until(self.concluded(self.morning))
        self.settle()
        occurrence = self.occurrence(self.morning)
        self.assertEqual(occurrence.state, "completed", occurrence.outcome)
        self.assertEqual(sorted(occurrence.outcome["roles"]), ["manual", "opened"])
        spans = self.captured(occurrence)
        self.assertEqual(len(spans), 2)
        self.assert_near(spans[1][0], stopped_at, 0.5)                    # resumed exactly where manual ended
        self.assertTrue(occurrence.outcome["manual_coverage"])

    def test_scheduler_never_stops_or_renames_a_manual_recording(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        manual = self.r.command(str(uuid4()), "start", actor="user:7")
        name = ManualRecording.objects.get(pk=manual["recording_id"]).name
        self.airs(a[0], self.at(10), 30)
        self.airs(b[0], self.at(40), 20)
        self.until(lambda: RecordingOccurrence.objects.filter(actual_end__isnull=False).exists(), limit=80)
        self.advance(5)
        # Stage 4 S4-1: its capture obligation has ended (end + post-roll), so the coverage is concluded and the
        # occurrence waits for the manual recording's file; the recording itself is untouched.
        self.assertEqual(self.occurrence(self.morning).state, "ending")
        root = ManualRecording.objects.get(pk=manual["recording_id"])
        self.assertTrue(root.open)
        self.assertEqual(root.name, name)
        self.assertEqual([s for s in self.transport.sent], [])


class ClockRecordingTests(Harness):
    def clock_rule(self, start, end, **fields):
        return self.rule("clock", mode="clock", clock_start=start.astimezone(ZONE).time(),
                         clock_end=end.astimezone(ZONE).time(), date=MONDAY, **fields)

    def test_clock_window_with_admin_pre_and_post_roll(self):
        self.clock_rule(self.at(60), self.at(120))       # 06:59-07:00
        self.start_recorder()
        self.until(self.concluded(mode="clock"))
        occurrence = self.occurrence(mode="clock")
        self.assertEqual(occurrence.state, "completed", occurrence.outcome)
        self.assertEqual((occurrence.pre_roll, occurrence.post_roll), (2, 3))
        [(first, end)] = self.captured(occurrence)
        self.assert_near(first, self.at(58))
        self.assert_near(end, self.at(123))

    def test_disabled_recorder_misses_the_window_with_one_alert(self):
        self.clock_rule(self.at(60), self.at(120))
        self.start_recorder()
        ManualAircheckConfig.objects.update(enabled=False)
        self.until(lambda: self.state(mode="clock") == "missed")
        self.assertEqual(self.occurrence(mode="clock").outcome["reason"], "recorder_disabled")
        self.assertEqual(SystemEvent.objects.filter(dedupe_key__contains="scheduled-missed").count(), 1)

    def test_overlapping_clock_and_program_rules_never_open_two_recordings(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.clock_rule(self.at(60), self.at(120))
        self.start_recorder()
        self.airs(a[0], self.at(20), 150)                 # the clock window lies wholly inside the program
        self.airs(b[0], self.at(170), 20)
        opened = []
        original = self.r.command

        def watch(*args, **kwargs):
            reply = original(*args, **kwargs)
            opened.append(ManualRecording.objects.filter(open=True).count())
            return reply
        self.r.command = watch
        self.until(lambda: all(o.state in ("completed", "partial") for o in RecordingOccurrence.objects.all())
                   and RecordingOccurrence.objects.count() == 2)
        self.assertLessEqual(max(opened), 1)
        clock = self.occurrence(mode="clock")
        self.assertEqual(clock.state, "completed", clock.outcome)
        self.assertTrue(clock.outcome["combined"])


class DurabilityTests(Harness):
    def test_lost_start_reply_is_resolved_from_the_receipt_without_a_duplicate(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        self.transport.lose_reply = 1
        self.airs(a[0], self.at(10), 30)
        self.airs(b[0], self.at(40), 10)
        self.until(lambda: RecordingCoverage.objects.filter(recording__isnull=False).exists())
        # A new coordinator (a restarted thread) neither re-starts nor loses it.
        self.coordinator = Coordinator(self.transport, zone=ZONE, now=self.clock.now)
        self.until(self.concluded(self.morning))
        self.assertEqual(ManualRecording.objects.count(), 1)
        starts = [s for s in self.transport.sent if s[0] == "start"]
        self.assertEqual(len({s[1] for s in starts}), 1)                      # one command ID, at most re-sent
        self.assertEqual(self.occurrence(self.morning).state, "completed")

    def test_duration_limit_ends_the_occurrence_without_a_restart(self):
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
        self.assertEqual(ManualRecording.objects.get().cancelled["reason"], "duration_limit")

    def test_operator_stop_cancels_only_that_occurrence(self):
        a = self.log(6, self.morning)
        self.log(7, self.talk)
        self.log(8, self.morning)                                       # the next airing of the same rotation
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        self.airs(a[0], self.at(10), 60)
        self.until(lambda: ManualRecording.objects.filter(open=True).exists())
        root = ManualRecording.objects.get(open=True)
        self.assertTrue(self.r.command(str(uuid4()), "stop", str(root.pk), actor="user:7")["accepted"])
        self.advance(3)
        stopped = RecordingOccurrence.objects.get(nominal_start=local(MONDAY, 6))
        self.assertEqual((stopped.state, stopped.outcome["reason"]), ("cancelled", "operator_stopped_recording"))
        self.advance(5)
        self.assertEqual(ManualRecording.objects.count(), 1)                 # never resurrected
        from aircheck.scheduling.resolve import resolve
        later = [c for c in resolve(local(MONDAY, 7), local(MONDAY, 9)) if c.content_id == self.morning.pk]
        self.assertEqual([c.nominal_start for c in later], [local(MONDAY, 8)])   # future airings unaffected
        self.assertFalse(RecordingRule.objects.filter(action="skip").exists())


class IsolationTests(Harness):
    def test_coordinator_failures_are_contained_and_manual_controls_keep_working(self):
        self.rule("clock", mode="clock", clock_start=self.at(60).astimezone(ZONE).time(),
                  clock_end=self.at(120).astimezone(ZONE).time(), date=MONDAY)
        self.start_recorder()
        stop = threading.Event()
        with patch.object(Coordinator, "tick", side_effect=DatabaseError("fixture database outage")):
            worker = threading.Thread(target=self.coordinator.loop, args=(stop,), daemon=True)
            with patch.object(coordination, "TICK_SECONDS", 0.01):
                worker.start()
                wait_for(lambda: self.coordinator.fault, timeout=5)
            manual = self.r.command(str(uuid4()), "start", actor="user:7")
            self.assertTrue(manual["accepted"])
            self.advance(2, tick=False)
            self.assertTrue(self.r.command(str(uuid4()), "stop", manual["recording_id"], actor="user:7")["accepted"])
            stop.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertIn("fixture database outage", self.coordinator.fault)
        self.assertIn("scheduler", self.r.status())

    def test_scheduling_never_imports_or_calls_the_playback_engine(self):
        package = Path(coordination.__file__).parent
        for path in package.glob("*.py"):
            text = path.read_text()
            with self.subTest(path=path.name):
                self.assertNotIn("services.engine", text)
                self.assertNotIn("PlaybackEngine", text)


class SocketTransportTests(Harness):
    def test_scheduled_recording_through_the_authenticated_socket(self):
        import tempfile
        from aircheck.manual import runtime

        self.rule("clock", mode="clock", clock_start=self.at(60).astimezone(ZONE).time(),
                  clock_end=self.at(120).astimezone(ZONE).time(), date=MONDAY)
        self.start_recorder()
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sched-sock-")))
        path = directory / "manual-aircheck.sock"
        stop = threading.Event()
        control = runtime.Control(path, self.r)
        self.addCleanup(control.server_close)

        def serve():
            from django.db import connection

            try:
                while not stop.is_set():
                    control.handle_request()
            finally:
                connection.close()            # the handler thread's own database connection
        server = threading.Thread(target=serve, daemon=True)
        server.start()
        self.addCleanup(lambda: (stop.set(), server.join(2)))
        self.coordinator.transport = coordination.SocketTransport(path)
        self.until(self.concluded(mode="clock"))
        occurrence = self.occurrence(mode="clock")
        self.assertEqual(occurrence.state, "completed", occurrence.outcome)
        root = ManualRecording.objects.get()
        self.assertEqual(root.authority, f"scheduler:{occurrence.pk}")
        self.assertEqual(ManualRecording.objects.get().cancelled["authority"], f"scheduler:{occurrence.pk}")


class ContinuationGateTests(m2.M2Tests):
    """Real time and the durable recorder: who may continue an interrupted scheduled recording."""

    def setUp(self):
        super().setUp()
        from django.utils import timezone

        self.now = timezone.now()
        self.coordinator = Coordinator(InProcess(None), zone=ZONE)
        self.morning = Rotation.objects.create(name="Morning Show")
        self.talk = Rotation.objects.create(name="Talk Hour")

    def interrupted(self, occurrence, *, gate=True):
        r = self.recorder(pre=0)
        if gate:
            r.continuation_gate = self.coordinator.continuation_gate
        start = r.command(str(uuid4()), "start", actor=f"scheduler:{occurrence.pk}", placement={"hold_back": True})
        self.assertTrue(start["accepted"], start)
        RecordingCoverage.objects.create(occurrence=occurrence, recording_id=start["recording_id"], role="opened",
                                         begun_at=self.now)
        self.feed(bytes(RATE * FRAME_BYTES))
        r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        wait_for(lambda: r.active is None)
        root = ManualRecording.objects.get(pk=start["recording_id"])
        self.assertEqual(root.state, "waiting")
        self.generation, self.position = str(uuid4()), 0
        r.capture_event("generation_start", generation=self.generation, granted={"rate": RATE})
        self.feed(bytes(RATE * FRAME_BYTES))
        return r, root

    def clock_occurrence(self, start, end, state="active"):
        return RecordingOccurrence.objects.create(id=uuid4(), key=f"clock|{uuid4()}", mode="clock", label="Window",
                                                  nominal_start=start, nominal_end=end, state=state)

    def program_occurrence(self):
        local_now = self.now.astimezone(ZONE)
        hour_start = local_now.replace(minute=0, second=0, microsecond=0)
        day, hour = hour_start.date(), hour_start.hour
        nxt = (hour_start + timedelta(hours=1)).astimezone(ZONE)

        def log(d, h, content):
            plan = [{"minute": 0, "kind": "rotation", "id": content.pk, "name": content.name}]
            row = PlaylistLog.objects.create(date=d, hour=h, status="approved", segment_plan=plan)
            return LogItem.objects.create(playlist_log=row, position=0, scheduled_time=self.now, segment_minute=0)
        self.member, self.following = log(day, hour, self.morning), log(nxt.date(), nxt.hour, self.talk)
        start, end = hour_start.astimezone(UTC), (hour_start + timedelta(hours=1)).astimezone(UTC)
        return RecordingOccurrence.objects.create(
            id=uuid4(), key=f"run|{uuid4()}", mode="program", label="Morning", content_kind="rotation",
            content_id=self.morning.pk, nominal_start=start, nominal_end=end, state="active",
            evidence={"next": ["rotation", self.talk.pk, end.isoformat(), (end + timedelta(hours=1)).isoformat()]})

    def aired(self, item, at, *, ended=None):
        LogItem.objects.filter(pk=item.pk).update(played_at=at)
        event = PlayEvent.objects.create(log_item_id_snapshot=item.pk, started_at=at, ended_at=ended,
                                         duration_evidence_state="complete" if ended else "active")
        if ended is None:
            PlayEventSegment.objects.create(play_event=event, started_at=at, last_confirmed_at=self.now)

    def test_clock_recording_continues_only_inside_its_window(self):
        occurrence = self.clock_occurrence(self.now - timedelta(minutes=1), self.now + timedelta(minutes=10))
        r, root = self.interrupted(occurrence)
        r.try_continuation()
        self.assertIsNotNone(r.active)
        self.assertEqual(r.active.root_id, str(root.pk))
        r.command(str(uuid4()), "stop", str(root.pk), actor=f"scheduler:{occurrence.pk}")
        wait_for(lambda: r.active is None)

    def test_an_ended_window_is_declined_and_never_resurrected(self):
        occurrence = self.clock_occurrence(self.now - timedelta(minutes=5), self.now + timedelta(minutes=10))
        r, root = self.interrupted(occurrence)
        RecordingOccurrence.objects.filter(pk=occurrence.pk).update(nominal_end=self.now - timedelta(seconds=30))
        r.try_continuation()
        self.assertIsNone(r.active)
        root.refresh_from_db()
        self.assertEqual((root.open, root.cancelled["reason"]), (False, "scheduled_occurrence_ended"))
        self.assertEqual(root.legs.count(), 1)
        r.try_continuation()
        self.assertEqual(root.legs.count(), 1)

    def test_cancelled_or_unknown_occurrences_are_declined(self):
        occurrence = self.clock_occurrence(self.now - timedelta(minutes=1), self.now + timedelta(minutes=10))
        r, root = self.interrupted(occurrence)
        RecordingOccurrence.objects.filter(pk=occurrence.pk).update(state="cancelled")
        r.try_continuation()
        root.refresh_from_db()
        self.assertEqual(root.cancelled["reason"], "scheduled_occurrence_cancelled")
        orphan = self.clock_occurrence(self.now, self.now + timedelta(minutes=5))
        r2, root2 = self.interrupted(orphan)
        RecordingCoverage.objects.filter(recording=root2).delete()
        RecordingOccurrence.objects.filter(pk=orphan.pk).delete()
        r2.try_continuation()
        root2.refresh_from_db()
        self.assertEqual(root2.cancelled["reason"], "scheduled_occurrence_unknown")

    def test_without_an_eligibility_decision_a_scheduled_recording_waits(self):
        occurrence = self.clock_occurrence(self.now - timedelta(minutes=1), self.now + timedelta(minutes=10))
        r, root = self.interrupted(occurrence, gate=False)
        r.try_continuation()
        self.assertIsNone(r.active)
        root.refresh_from_db()
        self.assertEqual((root.open, root.state), (True, "waiting"))

    def test_program_recording_resumes_only_while_the_program_is_airing(self):
        occurrence = self.program_occurrence()
        r, root = self.interrupted(occurrence)
        r.try_continuation()                                          # nothing on air: undecided, keeps waiting
        self.assertIsNone(r.active)
        self.assertEqual(ManualRecording.objects.get(pk=root.pk).state, "waiting")
        self.aired(self.member, self.now - timedelta(seconds=40))   # the program is airing again
        r.try_continuation()
        self.assertIsNotNone(r.active)
        r.command(str(uuid4()), "stop", str(root.pk), actor=f"scheduler:{occurrence.pk}")
        wait_for(lambda: r.active is None)

    def test_program_recording_is_declined_once_the_next_program_has_taken_over(self):
        occurrence = self.program_occurrence()
        self.aired(self.member, self.now - timedelta(seconds=90), ended=self.now - timedelta(seconds=30))
        self.aired(self.following, self.now - timedelta(seconds=35))
        r, root = self.interrupted(occurrence)
        r.try_continuation()
        root.refresh_from_db()
        self.assertEqual((root.open, root.cancelled["reason"]), (False, "scheduled_occurrence_ended"))

    def test_manual_recordings_continue_exactly_as_before(self):
        r = self.recorder(pre=0)
        r.continuation_gate = lambda root: self.fail("a manual recording never consults the scheduler")
        start = r.command(str(uuid4()), "start", actor="user:4")
        self.feed(bytes(RATE * FRAME_BYTES))
        r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        wait_for(lambda: r.active is None)
        self.generation, self.position = str(uuid4()), 0
        r.capture_event("generation_start", generation=self.generation, granted={"rate": RATE})
        self.feed(bytes(RATE * FRAME_BYTES))
        r.try_continuation()
        self.assertEqual(r.active.root_id, start["recording_id"])
        r.command(str(uuid4()), "stop", start["recording_id"], actor="user:4")
        wait_for(lambda: r.active is None)

# Reuse the M2 fixtures without running the M2 tests again under a virtual clock.
for _class in (Harness, ProgramRecordingTests, ManualCoexistenceTests, ClockRecordingTests, DurabilityTests,
               IsolationTests, SocketTransportTests, ContinuationGateTests):
    for _name in dir(m2.M2Tests):
        if _name.startswith("test_"):
            setattr(_class, _name, None)


class CoverageReportTests(TestCase):
    def test_truthful_gaps_within_tolerance(self):
        start, end = local(MONDAY, 6), local(MONDAY, 7)
        second = timedelta(seconds=1)
        self.assertTrue(coverage_report([(start + second, end)], start, end)["complete"])
        report = coverage_report([(start, start + 600 * second), (start + 900 * second, end + 9 * second)], start, end)
        self.assertFalse(report["complete"])
        self.assertEqual(len(report["gaps"]), 1)
        self.assertEqual(report["covered_seconds"], 3300.0)
        late = coverage_report([(start + 30 * second, end)], start, end)
        self.assertEqual((late["complete"], late["first_captured"]), (False, (start + 30 * second).isoformat()))
        self.assertFalse(coverage_report([], start, end)["complete"])
