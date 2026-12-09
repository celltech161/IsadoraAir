"""2.1-B Release D, Stage 4 finding S4-1: a manual recording that has carried scheduled coverage.

The owner's Stop is refused while the recording carries a scheduled program that still needs capture
(Corrections D7). Before this correction the carried coverage stayed open until the manual recording itself
closed, so the owner could never stop their own recording again (only the duration limit or a station override
could). Each carried program now ends its own capture obligation at the boundary a scheduler-opened recording would
be stopped at, while the manual recording continues unchanged.

The real Recorder, real FLAC encoder, real publication worker and the real coordinator, driven by the Release B
harness on synthetic PCM whose every 100 ms period carries its own sample value: boundaries are read back from the
decoded published file. Owner and other-user commands go through the recorder's D7 control path (scope "own" or
"override") exactly as a signed web command does. Run only through the guarded test runner.
"""
import threading
import time
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.db import connections

from aircheck.manual import capture
from aircheck.manual import config as manual_config
from aircheck.manual.authority import control_refusal, write_authority
from aircheck.manual.views import scheduled_snapshot
from aircheck.models import ManualRecording, ManualRecordingLeg, RecordingCoverage, RecordingOccurrence
from aircheck.scheduling import coordinator as coordination
from aircheck.scheduling import evidence
from aircheck.scheduling.membership import MEMBER, memberships
from aircheck.scheduling.publication import library_metadata
from aircheck.scheduling.views import cancel_occurrences
from aircheck.tests.scheduled_recording_support import MONDAY, ZONE
from aircheck.tests.test_release_d_corrections_timing import TimedAudio
from library.models import LogItem, PlaylistLog

OWNER, OTHER = "user:41", "user:42"
PROTECTED = "scheduled_coverage_active"


class CarriedFixture(TimedAudio):
    HANDLES = (2, 3)

    def setUp(self):
        super().setUp()
        self.trail = []                                         # (instant, owner refusal) observed each second

    # ------------------------------------------------------------ commands
    def manual(self):
        reply = self.r.command(str(uuid4()), "start", actor=OWNER, scope="own")
        self.assertTrue(reply["accepted"], reply)
        self.advance(1)
        return reply["recording_id"]

    def stop(self, root_id, actor=OWNER, scope="own"):
        return self.r.command(str(uuid4()), "stop", root_id, actor=actor, scope=scope)

    def refusal(self, root_id, actor=OWNER):
        """The web's eligibility decision (Django's stop_control and the recorder share control_refusal)."""
        return control_refusal(ManualRecording.objects.get(pk=root_id), actor)

    def assert_refused(self, root_id, reason=PROTECTED, actor=OWNER):
        """A real Stop through the recorder: refused, and nothing about the recording or occurrences changes."""
        before = list(RecordingOccurrence.objects.order_by("pk").values_list("pk", "state", "outcome"))
        coverage = list(RecordingCoverage.objects.order_by("pk").values_list("pk", "ended_at", "end_reason"))
        reply = self.stop(root_id, actor=actor)
        self.assertEqual((reply["accepted"], reply.get("reason")), (False, reason), reply)
        root = ManualRecording.objects.get(pk=root_id)
        self.assertTrue(root.open)
        self.assertEqual(root.cancelled, {})                                # no witness or cancellation
        self.assertTrue(self.r.active and self.r.active.intent_active)      # no PCM cut
        self.assertEqual(list(RecordingOccurrence.objects.order_by("pk").values_list("pk", "state", "outcome")), before)
        self.assertEqual(list(RecordingCoverage.objects.order_by("pk").values_list("pk", "ended_at", "end_reason")),
                         coverage)

    def run_to(self, seconds, root_id):
        while self.clock.now() < self.at(seconds):
            self.advance(1)
            self.trail.append((self.clock.now(), self.refusal(root_id)))

    def released_at(self, root_id, after):
        """The first observed instant from which the owner may stop again (after ``after`` seconds)."""
        free = [when for when, refusal in self.trail if refusal is None and when >= self.at(after)]
        return free[0] if free else None

    def covers(self, root_id):
        return {c.occurrence.content_id if c.occurrence.mode == "program" else "clock": c
                for c in RecordingCoverage.objects.filter(recording_id=root_id).select_related("occurrence")}

    def clock_rule(self, start, end, **fields):
        return self.rule("clock", mode="clock", clock_start=start.astimezone(ZONE).time(),
                         clock_end=end.astimezone(ZONE).time(), date=MONDAY, **fields)

    def two_segment_log(self, hour, first, second, minute=1):
        """One hour whose first ``minute`` minutes are ``first`` and the rest ``second`` (two program runs)."""
        plan = [{"minute": 0, "kind": "rotation", "id": first.pk, "name": first.name, "block_id": None,
                 "origin": "weekly", "elapsed": False},
                {"minute": minute, "kind": "rotation", "id": second.pk, "name": second.name, "block_id": None,
                 "origin": "weekly", "elapsed": False}]
        log = PlaylistLog.objects.create(date=MONDAY, hour=hour, status="approved", segment_plan=plan)
        from aircheck.tests.scheduled_recording_support import local
        return [LogItem.objects.create(playlist_log=log, position=i, scheduled_time=local(MONDAY, hour, m),
                                       track_title=f"item {i}", segment_minute=m) for i, m in enumerate((0, minute))]

    def finish_owner_stop(self, root_id):
        reply = self.stop(root_id)
        self.assertTrue(reply["accepted"], reply)
        stopped = self.clock.now()
        self.until(lambda: not RecordingOccurrence.objects.filter(state__in=RecordingOccurrence.ACTIVE_STATES)
                   .exists())
        self.settle()
        self.publish_all()
        return stopped


class SingleCarriedProgramTests(CarriedFixture):
    """Workorder cases 1, 3, 4, 5, 15 and 16."""

    def test_owner_regains_stop_after_one_carried_program_and_the_recording_continues(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning, library="off")
        self.start_recorder()
        root_id = self.manual()
        name = ManualRecording.objects.get(pk=root_id).name
        self.airs(a[0], self.at(30), 60)                       # the program airs 06:58:30-06:59:30
        self.airs(b[0], self.at(90), 60)                       # the next (unrecorded) program follows
        # Before any scheduled coverage: the owner may stop; another user may not.
        self.run_to(20, root_id)
        self.assertIsNone(self.refusal(root_id))
        self.assert_refused(root_id, "another_users_recording", actor=OTHER)
        # During the program's audio.
        self.run_to(60, root_id)
        self.assertEqual(self.refusal(root_id), PROTECTED)
        self.assert_refused(root_id)
        self.assert_refused(root_id, "another_users_recording", actor=OTHER)
        self.assertEqual([s["role"] for s in scheduled_snapshot()], ["manual"])     # the Console badge
        # After the program's actual-air end, inside its requested closing handle (3 s).
        self.run_to(91, root_id)
        occurrence = self.occurrence(self.morning)
        self.assertEqual(occurrence.actual_end, self.at(90))
        self.assert_refused(root_id)
        self.run_to(92, root_id)
        self.assert_refused(root_id)
        # After the effective closing boundary: Stop is available again; the recording continues unchanged.
        self.run_to(100, root_id)
        released = self.released_at(root_id, 60)
        self.assertIsNotNone(released, self.trail)
        self.assertGreaterEqual(released, self.at(93))           # actual end + the requested 3 s handle
        self.assertLessEqual(released, self.at(95))
        cov = RecordingCoverage.objects.get(recording_id=root_id)
        self.assertEqual((cov.role, cov.end_reason), ("manual", "carried_obligation_ended"))
        self.assertEqual(cov.requested["concluded"]["boundary"], "scheduled_end")
        root = ManualRecording.objects.get(pk=root_id)
        self.assertTrue(root.open)
        self.assertEqual((root.name, root.authority, root.cancelled), (name, OWNER, {}))
        self.assertTrue(self.r.active and self.r.active.intent_active)
        self.assertEqual(scheduled_snapshot(), [])
        occurrence = self.occurrence(self.morning)
        self.assertEqual(occurrence.state, "ending")              # concluded from the file once it closes
        self.assertNotIn("captured", occurrence.outcome)
        self.assert_refused(root_id, "another_users_recording", actor=OTHER)
        self.assertEqual([s for s in self.transport.sent], [])    # the scheduler never commanded this recording
        # The owner stops; the program is concluded from the finished file.
        stopped = self.finish_owner_stop(root_id)
        occurrence = self.occurrence(self.morning)
        self.assertEqual(occurrence.state, "completed", occurrence.outcome)
        self.assertEqual(occurrence.outcome["roles"], ["manual"])
        self.assertTrue(occurrence.outcome["manual_coverage"])
        self.assertTrue(occurrence.outcome["captured"]["complete"])
        self.assertEqual(occurrence.outcome["recordings"], [root_id])
        handles = occurrence.outcome["handles"]
        self.assertAlmostEqual(handles["captured_pre_seconds"], 2, delta=0.15)
        self.assertAlmostEqual(handles["captured_post_seconds"], 3, delta=0.15)
        leg = ManualRecordingLeg.objects.get()
        first, end = self.decoded_span(leg)
        self.assertLess(first, self.at(28))
        self.assertGreaterEqual(end, stopped - timedelta(seconds=0.15))   # nothing was cut at the release
        [membership] = memberships(leg)
        self.assertEqual((membership.occurrence.pk, membership.status, membership.extent),
                         (occurrence.pk, MEMBER, "full"))
        artist, title = library_metadata(leg)
        self.assertTrue(title.startswith("Manual Aircheck - "), title)

    def test_station_override_during_protection_is_unchanged(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        root_id = self.manual()
        self.airs(a[0], self.at(30), 60)
        self.airs(b[0], self.at(90), 60)
        self.run_to(60, root_id)
        self.assert_refused(root_id)
        self.assert_refused(root_id, "another_users_recording", actor=OTHER)
        reply = self.stop(root_id, scope="override")           # the owner, explicitly overriding the protection
        self.assertTrue(reply["accepted"], reply)
        root = ManualRecording.objects.get(pk=root_id)
        self.assertEqual(root.cancelled["control"], {"scope": "override", "overrode": PROTECTED, "root": root_id})


class SequentialAndOverlappingTests(CarriedFixture):
    """Workorder cases 2, 6, 7, 9 and 10."""

    def test_pb_pc_sequential_programs_release_only_after_the_last_close(self):
        a, b, c = self.log(6, self.morning), self.log(7, self.talk), self.log(8, self.music)
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder()
        root_id = self.manual()
        self.airs(a[0], self.at(30), 60)                        # PB 06:58:30-06:59:30
        self.airs(b[0], self.at(90), 60)                        # PC follows at once
        self.airs(c[0], self.at(150), 60)
        self.run_to(100, root_id)
        covers = self.covers(root_id)
        self.assertEqual(covers[self.morning.pk].end_reason, "carried_obligation_ended")   # PB concluded ...
        self.assertIsNone(covers[self.talk.pk].ended_at)                                  # ... PC still protected
        self.assert_refused(root_id)
        self.run_to(152, root_id)                               # PC's closing handle
        self.assert_refused(root_id)
        self.run_to(160, root_id)
        attached = min(c.begun_at for c in self.covers(root_id).values())
        self.assertLessEqual(attached, self.at(31))
        released = self.released_at(root_id, 31)
        self.assertIsNotNone(released, self.trail)
        self.assertGreaterEqual(released, self.at(153))
        self.assertFalse([w for w, r in self.trail if r is None and attached < w < self.at(153)])
        self.finish_owner_stop(root_id)
        for content in (self.morning, self.talk):
            occurrence = self.occurrence(content)
            self.assertEqual(occurrence.state, "completed", occurrence.outcome)
            self.assertTrue(occurrence.outcome["combined"])
            self.assertTrue(occurrence.outcome["captured"]["complete"])
        leg = ManualRecordingLeg.objects.get()
        first, end = self.decoded_span(leg)
        self.assertLess(first, self.at(28))
        self.assertGreater(end, self.at(153))
        self.assertEqual({(m.occurrence.content_id, m.status, m.extent) for m in memberships(leg)},
                         {(self.morning.pk, MEMBER, "full"), (self.talk.pk, MEMBER, "full")})

    def test_overlapping_clock_window_ending_first_does_not_unlock_stop(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.clock_rule(self.at(60), self.at(120))                # Follow Clock 06:59-07:00, inside the program
        self.start_recorder()
        root_id = self.manual()
        self.airs(a[0], self.at(30), 170)                         # program 06:58:30-07:01:20
        self.airs(b[0], self.at(200), 30)
        self.run_to(130, root_id)
        covers = self.covers(root_id)
        self.assertEqual(covers["clock"].end_reason, "carried_obligation_ended")   # window + 3 s post-roll passed
        self.assertGreaterEqual(covers["clock"].ended_at, self.at(123))
        self.assertIsNone(covers[self.morning.pk].ended_at)
        self.assert_refused(root_id)
        self.run_to(210, root_id)
        released = self.released_at(root_id, 31)
        self.assertGreaterEqual(released, self.at(203))
        self.finish_owner_stop(root_id)
        self.assertEqual(self.occurrence(mode="clock").state, "completed", self.occurrence(mode="clock").outcome)
        self.assertEqual(self.occurrence(self.morning).state, "completed", self.occurrence(self.morning).outcome)

    def test_follow_clock_releases_then_a_later_window_protects_again(self):
        self.clock_rule(self.at(60), self.at(120))                # 06:59-07:00
        self.clock_rule(self.at(180), self.at(240))               # 07:01-07:02
        self.start_recorder()
        root_id = self.manual()
        self.run_to(100, root_id)
        self.assert_refused(root_id)
        self.run_to(130, root_id)
        first_free = self.released_at(root_id, 60)
        self.assertGreaterEqual(first_free, self.at(123))         # window end + post-roll
        self.assertLessEqual(first_free, self.at(125))
        self.assertIsNone(self.refusal(root_id))
        self.coordinator.next_refresh = 0                         # its periodic refresh arms the later window
        self.run_to(185, root_id)                                 # the later window has joined (pre-roll 178)
        self.assertEqual(self.refusal(root_id), PROTECTED)
        self.assert_refused(root_id)
        rejoined = [w for w, r in self.trail if r == PROTECTED and w > first_free]
        self.assertLessEqual(rejoined[0], self.at(179))
        self.run_to(250, root_id)
        self.assertGreaterEqual(self.released_at(root_id, 185), self.at(243))
        self.finish_owner_stop(root_id)
        rows = RecordingOccurrence.objects.filter(mode="clock").order_by("nominal_start")
        self.assertEqual([r.state for r in rows], ["completed", "completed"], [r.outcome for r in rows])
        leg = ManualRecordingLeg.objects.get()
        self.assertEqual([(m.status, m.extent) for m in memberships(leg)], [(MEMBER, "full"), (MEMBER, "full")])

    def test_cancelling_one_carried_occurrence_keeps_the_other_protected(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.clock_rule(self.at(60), self.at(120))
        self.start_recorder()
        root_id = self.manual()
        self.airs(a[0], self.at(30), 170)
        self.airs(b[0], self.at(200), 30)
        self.run_to(70, root_id)
        self.assertEqual(cancel_occurrences([self.occurrence(self.morning).pk], None, "operator_cancelled"), 1)
        self.run_to(80, root_id)
        self.assert_refused(root_id)                              # the clock window is still protected
        self.run_to(130, root_id)
        self.assertIsNone(self.refusal(root_id))
        self.assertGreaterEqual(self.released_at(root_id, 70), self.at(123))
        self.assertTrue(ManualRecording.objects.get(pk=root_id).open)
        self.finish_owner_stop(root_id)
        self.assertEqual(self.occurrence(self.morning).state, "cancelled")
        self.assertEqual(self.occurrence(mode="clock").state, "completed", self.occurrence(mode="clock").outcome)


class EndEvidenceTests(CarriedFixture):
    """Workorder case 8: late actual-air ending evidence and the unknown-end fallback."""

    def test_late_ending_evidence_keeps_protection_until_the_end_is_established(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        root_id = self.manual()
        item = a[0]

        def begin():
            LogItem.objects.filter(pk=item.pk).update(played_at=self.at(30))
            from library.models import PlayEvent
            PlayEvent.objects.create(log_item_id_snapshot=item.pk, started_at=self.at(30),
                                     duration_evidence_state="active")

        def late_end():                       # the engine records at 06:59:50 that the element ended at 06:59:40
            from library.models import PlayEvent
            PlayEvent.objects.filter(log_item_id_snapshot=item.pk).update(
                ended_at=self.at(100), duration_evidence_state="complete")
        self.script.extend([(self.at(30), begin), (self.at(110), late_end)])
        self.airs(b[0], self.at(90), 60)                          # the next program starts under the fade
        self.run_to(108, root_id)
        self.assertIsNone(self.occurrence(self.morning).actual_end)
        self.assert_refused(root_id)                              # past end + handle, but the end is not established
        self.run_to(115, root_id)
        self.assertEqual(self.occurrence(self.morning).actual_end, self.at(100))
        released = self.released_at(root_id, 30)
        self.assertGreaterEqual(released, self.at(110))
        self.finish_owner_stop(root_id)
        occurrence = self.occurrence(self.morning)
        self.assertEqual(occurrence.state, "completed", occurrence.outcome)
        self.assertAlmostEqual(occurrence.outcome["handles"]["captured_post_seconds"], 3, delta=0.15)

    def test_unknown_end_releases_only_at_the_grace_boundary(self):
        self.enterContext(patch.object(evidence, "END_GRACE", timedelta(seconds=40)))
        a = self.log(6, self.morning)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        root_id = self.manual()
        self.airs(a[0], self.at(30), 3600)                         # still on air; no successor is ever observed
        self.run_to(150, root_id)                                  # nominal end 07:00 (120) passed long ago
        self.assertIsNone(self.occurrence(self.morning).actual_end)
        self.assert_refused(root_id)
        self.run_to(175, root_id)
        occurrence = self.occurrence(self.morning)
        self.assertEqual(occurrence.evidence["end_reason"], "end_not_observed")
        boundary = occurrence.actual_end + timedelta(seconds=occurrence.post_roll)
        released = self.released_at(root_id, 30)
        self.assertIsNotNone(released, self.trail)
        self.assertGreaterEqual(released, boundary)
        self.assertGreaterEqual(released, self.at(160))
        self.finish_owner_stop(root_id)
        occurrence = self.occurrence(self.morning)
        self.assertIn("end_not_observed", occurrence.outcome["notes"])


class SuccessorRaceTests(CarriedFixture):
    """Workorder cases 11 and 12."""

    def released_then_successor(self, *, successor_at):
        """PB airs 06:58:30-06:59:00, unrecorded music follows (so PB's end is established at once), PC later."""
        first = self.two_segment_log(6, self.morning, self.music, minute=59)
        second = self.two_segment_log(7, self.talk, self.music, minute=1)
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder()
        root_id = self.manual()
        self.airs(first[0], self.at(30), 30)
        self.airs(first[1], self.at(60), successor_at - 60)
        self.airs(second[0], self.at(successor_at), 30)           # PC, then music again
        self.airs(second[1], self.at(successor_at + 30), 60)
        return root_id

    def test_a_stale_eligibility_cannot_stop_a_newly_joined_successor(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.clock_rule(self.at(120), self.at(180))               # the successor: Follow Clock 07:00-07:01
        self.start_recorder()
        root_id = self.manual()
        self.airs(a[0], self.at(30), 40)
        self.airs(b[0], self.at(70), 200)                         # PB ends at 06:59:10 when Talk starts
        self.run_to(100, root_id)
        eligible = self.refusal(root_id)
        self.assertIsNone(eligible)                               # what the operator's page saw
        self.run_to(119, root_id)                                 # the clock window joins (pre-roll 118)
        self.assertEqual(self.covers(root_id)["clock"].ended_at, None)
        self.assert_refused(root_id)                              # the Stop sent on that stale view is refused

    def carried_past_close(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        root_id = self.manual()
        self.airs(a[0], self.at(30), 60)
        self.airs(b[0], self.at(90), 60)
        self.run_to(91, root_id)
        self.advance(5, tick=False)              # actual PCM is ready while the coordinator's decision is held
        root = ManualRecording.objects.get(pk=root_id)
        cov = RecordingCoverage.objects.get(recording=root)
        occurrence = self.occurrence(self.morning)
        now = self.clock.now()
        return root, cov, occurrence, {occurrence.pk: self.coordinator.bound(occurrence, now)}, now

    def test_conclusion_is_serialized_behind_a_stop_in_progress(self):
        root, cov, occurrence, bounds, now = self.carried_past_close()
        held, release = threading.Event(), threading.Event()

        def stop_in_progress():
            try:
                with write_authority():
                    held.set()
                    release.wait(5)
            finally:
                connections.close_all()

        thread = threading.Thread(target=stop_in_progress)
        thread.start()
        held.wait(5)
        threading.Timer(0.4, release.set).start()
        began = time.monotonic()
        self.coordinator.conclude_carried(root, {occurrence.pk: occurrence}, [cov], bounds, now)
        waited = time.monotonic() - began
        thread.join(5)
        self.assertGreaterEqual(waited, 0.3)
        cov.refresh_from_db()
        self.assertEqual(cov.end_reason, "carried_obligation_ended")

    def test_conclusion_never_touches_a_root_a_stop_has_closed(self):
        root, cov, occurrence, bounds, now = self.carried_past_close()
        self.assertTrue(self.stop(str(root.pk), actor=OTHER, scope="override")["accepted"])
        self.coordinator.conclude_carried(root, {occurrence.pk: occurrence}, [cov], bounds, now)   # stale view
        cov.refresh_from_db()
        self.assertIsNone(cov.ended_at)                       # left to the root's own close, exactly as before
        self.advance(2)
        cov.refresh_from_db()
        self.assertEqual(cov.end_reason, "operator_stop")

    def test_owner_stop_before_the_successor_airs_leaves_it_to_the_scheduler(self):
        root_id = self.released_then_successor(successor_at=130)
        self.run_to(110, root_id)
        self.assertIsNone(self.refusal(root_id))
        self.assertTrue(self.stop(root_id)["accepted"])
        self.until(lambda: self.state(self.talk) in ("completed", "partial", "missed"), limit=200)
        self.settle()
        self.publish_all()
        successor = self.occurrence(self.talk)
        self.assertEqual(successor.state, "completed", successor.outcome)
        self.assertEqual(successor.outcome["roles"], ["opened"])
        self.assertFalse(RecordingCoverage.objects.filter(recording_id=root_id, occurrence=successor).exists())
        opened = ManualRecording.objects.exclude(pk=root_id).get()
        self.assertTrue(opened.authority.startswith("scheduler:"))
        first, end = self.decoded_span(ManualRecordingLeg.objects.get(recording=opened))
        self.assertLessEqual(first, self.at(130) - timedelta(seconds=2) + timedelta(seconds=0.15))
        self.assertGreaterEqual(end, self.at(160))

    def test_successor_admitted_during_the_manual_post_roll_is_not_truncated(self):
        root_id = self.released_then_successor(successor_at=110)
        self.run_to(106, root_id)
        self.assertIsNone(self.refusal(root_id))
        self.assertTrue(self.stop(root_id)["accepted"])             # manual post-roll 3 s runs to ~06:59:49
        self.until(lambda: self.state(self.talk) in ("completed", "partial", "missed"), limit=200)
        self.settle()
        self.publish_all()
        successor = self.occurrence(self.talk)
        self.assertFalse(RecordingCoverage.objects.filter(recording_id=root_id, occurrence=successor).exists())
        # The program itself is never truncated; its handles are reported as actually captured.
        self.assertTrue(successor.outcome["captured"]["complete"], successor.outcome)
        self.assertEqual(successor.state, "completed", successor.outcome)
        spans = [self.decoded_span(leg) for leg in ManualRecordingLeg.objects.exclude(recording_id=root_id)]
        self.assertTrue(spans)
        self.assertLessEqual(min(first for first, _ in spans), self.at(110) + timedelta(seconds=0.15))
        self.assertGreaterEqual(max(end for _, end in spans), self.at(140))


class InterruptionAndLimitTests(CarriedFixture):
    """Workorder cases 13 and 14."""

    def virtual_restart_clock(self):
        """The recorder's restart witness reads the same virtual station clock as the recorder in this harness
        (the M2 continuation tests use real time instead); otherwise a continuation is refused as clock-uncertain."""
        import time as real_time

        clock = self.clock

        class RestartClock:
            CLOCK_BOOTTIME = real_time.CLOCK_BOOTTIME
            monotonic_ns = staticmethod(clock.monotonic_ns)
            time_ns = staticmethod(clock.time_ns)

            @staticmethod
            def clock_gettime_ns(_):
                return clock.monotonic_ns()

            def __getattr__(self, name):
                return getattr(real_time, name)

        self.enterContext(patch("aircheck.manual.restart.time", RestartClock()))

    def test_no_release_while_interrupted_then_release_after_continuation(self):
        self.virtual_restart_clock()
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        root_id = self.manual()
        self.airs(a[0], self.at(30), 60)
        self.airs(b[0], self.at(90), 60)
        self.run_to(91, root_id)
        self.r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        self.until(lambda: ManualRecording.objects.get(pk=root_id).state == "waiting", limit=10)
        self.run_to(100, root_id)                                   # well past the 93 s boundary
        root = ManualRecording.objects.get(pk=root_id)
        self.assertEqual((root.open, root.state), (True, "waiting"))
        self.assertIsNone(RecordingCoverage.objects.get(recording_id=root_id).ended_at)
        self.assertEqual(self.refusal(root_id), PROTECTED)
        self.new_generation()
        self.advance(2, tick=False)
        self.r.try_continuation()                                   # what the recorder's service loop does
        self.until(lambda: ManualRecording.objects.get(pk=root_id).state == "active"
                   and RecordingCoverage.objects.get(recording_id=root_id).ended_at is not None, limit=20)
        self.assertIsNone(self.refusal(root_id))
        self.assertEqual(ManualRecording.objects.get(pk=root_id).authority, OWNER)
        proof = RecordingCoverage.objects.get(recording_id=root_id).requested["concluded"]
        self.assertEqual(proof["disposition"], "before_continuation")
        self.assertEqual(proof["generation"], self.generation)
        self.finish_owner_stop(root_id)
        occurrence = self.occurrence(self.morning)
        self.assertTrue(occurrence.outcome["recovered"])
        self.assertTrue(occurrence.outcome["captured"]["complete"], occurrence.outcome)
        # The interruption fell inside the closing handle: reported as captured, never as requested.
        self.assertLess(occurrence.outcome["handles"]["captured_post_seconds"], 3)

    def test_manual_limit_while_carrying_hands_the_program_to_the_scheduler(self):
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))     # a 30 "minute" limit = 30 s
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder(max_minutes=30)
        root_id = self.manual()
        self.airs(a[0], self.at(20), 25)                           # 06:58:20-06:58:45
        self.airs(b[0], self.at(45), 60)
        self.until(lambda: ManualRecording.objects.filter(pk=root_id, cancelled__reason="duration_limit").exists(),
                   limit=60)
        self.until(lambda: ManualRecording.objects.filter(open=True).exclude(pk=root_id).exists(), limit=30)
        scheduled = ManualRecording.objects.get(open=True)
        self.assertTrue(scheduled.authority.startswith("scheduler:"))
        self.assertEqual(self.stop(root_id)["reason"], "manual_recording_is_not_active")
        self.assert_refused(str(scheduled.pk), "scheduled_recording")
        self.until(self.concluded(self.morning), limit=120)
        self.settle()
        self.publish_all()
        occurrence = self.occurrence(self.morning)
        self.assertEqual(occurrence.state, "completed", occurrence.outcome)
        self.assertEqual(sorted(occurrence.outcome["roles"]), ["manual", "opened"])
        self.assertEqual(RecordingCoverage.objects.get(recording_id=root_id).end_reason, "duration_limit")
        files = sorted(self.files())
        self.assertEqual(len(files), 2)
        self.assertLessEqual((files[1][0] - files[0][1]).total_seconds(), 0.25)      # contiguous handoff
