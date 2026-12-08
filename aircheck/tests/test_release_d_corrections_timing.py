"""2.1-B Release D corrections D1.1-D1.3: closing handles, waiting snapshots, handoff and allowance.

The real Recorder, FLAC encoder and publication worker on the Release B harness, with the Release D
marked station audio: every boundary here is checked in decoded audio, not only in requested times.
"""
import dataclasses
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse

from aircheck.manual import config as manual_config
from aircheck.manual import protocol
from aircheck.models import ManualRecording, ManualRecordingLeg, RecordingCoverage, RecordingOccurrence
from aircheck.scheduling import coordinator as coordination
from aircheck.scheduling.views import cancel_occurrences
from aircheck.tests.test_release_d_files import FileFixture
from aircheck.tests.scheduled_recording_support import MONDAY, local
from aircheck.tests.test_manual_aircheck import wait_for
from aircheck.tests.test_release_d_handles import MarkedAudio
from authz.models import Capability
from library.models import LogItem, PlaylistLog

NEAR = 0.15                       # one 100 ms marking period plus encoder rounding


class TimedAudio(MarkedAudio):
    """MarkedAudio that also records when each scheduler command was sent."""

    def start_recorder(self, **kwargs):
        super().start_recorder(**kwargs)
        self.sent_at = []
        original = self.transport.command

        def timed(action, command, target, actor, placement):
            self.sent_at.append((action, self.clock.now(), command, placement))
            return original(action, command, target, actor, placement)

        self.transport.command = timed

    def feed_period(self):
        # A recording that ended (Stop or sample limit) drains its encoder in real time. Let it finish before
        # station time moves on, as it would on a station, so the scheduler observes the end promptly rather
        # than after the fixture's un-checkpointed airing evidence has aged out.
        session = self.r.active if hasattr(self, "r") else None
        if session and session.eof and session.thread.is_alive():
            wait_for(lambda: not session.thread.is_alive(), timeout=30)
        super().feed_period()

    def until_time(self, seconds):
        while self.clock.now() < self.at(seconds):
            self.advance(1)

    def files(self):
        legs = ManualRecordingLeg.objects.order_by("started_at")
        return [self.decoded_span(leg) for leg in legs]

    def stops(self):
        return [(when, command, placement) for action, when, command, placement in self.sent_at if action == "stop"]

    def first_stop(self):
        """(when first sent, placement) of the first Stop; any resend carries the identical placement."""
        stops = self.stops()
        self.assertTrue(stops)
        sent, command, placement = stops[0]
        self.assertEqual({tuple(sorted(p.items())) for _, c, p in stops if c == command},
                         {tuple(sorted(placement.items()))})
        return sent, placement

    # ------------------------------------------------------------ web entry points
    def operator(self):
        # A station override holder (D7): these tests exercise the closing boundary, not ownership.
        # The guarded runner flushes seeded rows between TransactionTestCases; authorize() needs the slugs.
        for slug in ("aircheck.control", "aircheck.stop_any"):
            Capability.objects.get_or_create(slug=slug, defaults={"label": slug})
        user = get_user_model().objects.create_superuser(username=f"operator-{uuid4().hex[:8]}", password="x")
        self.client.force_login(user)
        self.enterContext(override_settings(SECURE_SSL_REDIRECT=False))
        self.enterContext(patch("aircheck.manual.views.operator_denial", return_value=None))
        self.enterContext(patch("aircheck.scheduling.views.operator_denial", return_value=None))

        def deliver(envelope, timeout=None):
            if envelope == {"action": "status"}:
                return self.r.durable_status()               # as the socket handler answers it
            payload = protocol.authenticate(envelope)        # the signed path the socket accepts
            return self.r.command(payload["command_id"], payload["action"], payload["recording_id"],
                                  actor=payload["actor"], placement=payload.get("placement"),
                                  scope=payload.get("scope"))

        self.enterContext(patch.object(protocol, "request", deliver))
        return user

    def web_cancel(self, occurrence):
        response = self.client.post(reverse("aircheck:recording-cancel"), {"key": occurrence.key},
                                    content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def web_stop(self, root):
        body = {"action": "stop", "command_id": str(uuid4()), "recording_id": str(root.pk)}
        unconfirmed = self.client.post(reverse("aircheck:manual-command"), body, content_type="application/json")
        self.assertEqual(unconfirmed.status_code, 409)               # scheduled: needs the explicit confirmation
        self.assertEqual(unconfirmed.json()["reason"], "scheduled_active")
        response = self.client.post(reverse("aircheck:manual-command"), dict(body, cancel_scheduled=True),
                                    content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["accepted"], response.json())
        return response.json()


class ClosingHandleTests(TimedAudio):
    """D1.1: the effective closing boundary is carried exactly once."""

    def unknown_end(self, pre, post):
        self.handles(pre, post)
        a, _b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning, library="off")
        self.start_recorder()
        self.airs(a[0], self.at(30), 60)
        # The end is never observed: the evidence infers the grace boundary at 06:59:30.
        window = coordination.Bound(start=self.at(30), reason="end_not_observed")
        original_bound = self.coordinator.bound

        def scheduled_bound(occurrence, now):
            original_bound(occurrence, now)
            window.end = self.at(90) if now >= self.at(90) else None
            return window if now >= self.at(30) else coordination.Bound()

        with patch.object(self.coordinator, "bound", scheduled_bound):
            self.until(self.concluded(self.morning))
            self.settle()
        self.publish_all()
        return self.occurrence(self.morning)

    def test_unknown_end_grace_boundary_applies_a_nonzero_closing_handle_once(self):
        self.unknown_end(5, 10)
        sent, placement = self.first_stop()
        # The inferred boundary plus the handle is the cut itself; no fresh post-roll from the send time.
        self.assertEqual(placement, {"post_roll": 0, "at_utc_ns": coordination.ns(self.at(100))})
        self.assertGreaterEqual(sent, self.at(100))
        [(first, end)] = self.files()
        self.assert_near(first, self.at(25), NEAR)
        self.assert_near(end, self.at(100), NEAR)                    # not 06:59:50 (the reproduced +20 s)

    def test_unknown_end_with_zero_handles_keeps_the_closing_margin(self):
        self.unknown_end(0, 0)
        _, placement = self.first_stop()
        self.assertEqual(placement, {"post_roll": 0, "at_utc_ns": coordination.ns(self.at(90) + coordination.end_margin())})
        [(first, end)] = self.files()
        self.assert_near(first, self.at(30), NEAR)
        self.assert_near(end, self.at(90.5), NEAR)

    def test_unknown_end_does_not_claim_a_captured_closing_handle(self):
        occurrence = self.unknown_end(5, 10)
        occurrence.evidence = dict(occurrence.evidence, end_reason="end_not_observed")
        report = coordination.handle_report(occurrence, self.at(30), self.at(90), [(self.at(25), self.at(100))],
                                            inferred_end=True)
        self.assertIsNone(report["captured_post_seconds"])
        self.assertEqual(report["post_anchor"], "end_not_observed")
        self.assertAlmostEqual(report["captured_pre_seconds"], 5, delta=0.001)
        ordinary = coordination.handle_report(occurrence, self.at(30), self.at(90), [(self.at(25), self.at(100))])
        self.assertAlmostEqual(ordinary["captured_post_seconds"], 10, delta=0.001)
        self.assertNotIn("post_anchor", ordinary)

    def program_with_handles(self, pre=5, post=10):
        self.handles(pre, post)
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning, library="off")
        self.start_recorder()
        self.airs(a[0], self.at(30), 60)                             # ends 06:59:30, closes 06:59:40
        self.airs(b[0], self.at(90), 30)

    def test_refused_stop_placement_never_restarts_the_post_roll(self):
        self.program_with_handles()
        original = self.transport.command
        refused = []

        def refuse_placed(action, command, target, actor, placement):
            if action == "stop" and "at_utc_ns" in (placement or {}) and not refused:
                refused.append(placement)
                self.sent_at.append((action, self.clock.now(), command, placement))
                return {"command_id": command, "accepted": False, "reason": "placement_unavailable"}
            return original(action, command, target, actor, placement)

        self.transport.command = refuse_placed
        self.until(self.concluded(self.morning))
        self.settle()
        self.publish_all()
        self.assertEqual(refused, [{"post_roll": 10, "at_utc_ns": coordination.ns(self.at(90))}])
        immediate = [(when, placement) for when, _, placement in self.stops() if "at_utc_ns" not in placement]
        sent, placement = immediate[0]
        self.assertEqual({tuple(p.items()) for _, p in immediate}, {(("post_roll", 0),)})
        # Only what is left of the boundary's handle: none, once the close has passed.
        self.assertEqual(placement, {"post_roll": 0})
        self.assertLessEqual(sent - self.at(100), timedelta(seconds=1.1))
        [(_, end)] = self.files()
        self.assert_near(end, sent, NEAR)
        self.assertLess(end, self.at(101.2))                         # not 06:59:50 or later

    def test_refused_placement_before_the_close_keeps_only_the_remaining_handle(self):
        self.program_with_handles(5, 10)
        original = self.transport.command
        refused = []

        def refuse_placed(action, command, target, actor, placement):
            if action == "stop" and "at_utc_ns" in (placement or {}) and not refused:
                refused.append(placement)
                return {"command_id": command, "accepted": False, "reason": "placement_unavailable"}
            return original(action, command, target, actor, placement)

        self.transport.command = refuse_placed
        self.until(lambda: RecordingOccurrence.objects.filter(actual_end__isnull=False).exists())
        root = ManualRecording.objects.get(open=True)
        # A Stop placed 4 s into the 10 s handle is refused; the immediate retry keeps the remaining 6 s.
        self.until_time(94)
        self.coordinator.stop(root, self.at(90), 10, self.clock.now(), reason="scheduled_end")
        self.settle()
        retry = [placement for _, _, placement in self.stops() if "at_utc_ns" not in placement]
        self.assertEqual({tuple(p.items()) for p in retry}, {(("post_roll", 6),)})
        self.until(self.concluded(self.morning))
        self.settle()
        self.publish_all()
        [(_, end)] = self.files()
        self.assert_near(end, self.at(100), NEAR)

    def test_lost_stop_reply_keeps_the_single_placed_boundary(self):
        self.program_with_handles()
        self.until(lambda: RecordingOccurrence.objects.filter(actual_end__isnull=False).exists())
        self.transport.lose_reply = 1                                # the recorder accepts; the reply is lost
        self.until(self.concluded(self.morning))
        self.settle()
        self.publish_all()
        stops = self.stops()
        # The recorder accepted before the reply was lost: the recording closed, so nothing is resent and no
        # immediate Stop with a fresh post-roll ever follows.
        self.assertEqual({command for _, command, _ in stops}, {stops[0][1]})
        self.assertEqual({tuple(sorted(p.items())) for _, _, p in stops},
                         {(("at_utc_ns", coordination.ns(self.at(90))), ("post_roll", 10))})
        [(_, end)] = self.files()
        self.assert_near(end, self.at(100), NEAR)

    # ------------------------------------------------------------ cancellation
    def cancel_run(self, entry, when):
        """Cancel the only scheduled program at ``when`` through a real web entry point."""
        self.handles(5, 15)
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        self.operator()
        self.airs(a[0], self.at(10), 50)                             # A ends 06:59:00; post-roll to 06:59:15
        self.airs(b[0], self.at(60), 60)
        self.until(lambda: ManualRecording.objects.filter(open=True).exists())
        self.until_time(when)
        occurrence, root = self.occurrence(self.morning), ManualRecording.objects.get(open=True)
        cancelled_at = self.clock.now()
        if entry == "cancel":
            with patch("aircheck.scheduling.views.timezone") as workspace_clock:
                workspace_clock.now.return_value = cancelled_at
                reply = self.web_cancel(occurrence)
            self.assertEqual(reply["stopped"], [])
            self.assertTrue(ManualRecording.objects.filter(pk=root.pk, open=True).exists())
            self.advance(1)
            self.assertEqual(self.first_stop(), (cancelled_at + timedelta(seconds=1),
                                                 {"post_roll": 0, "at_utc_ns": coordination.ns(cancelled_at)}))
        else:
            self.web_stop(root)
        self.settle()
        self.advance(20)
        self.settle()
        self.publish_all()
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "cancelled")
        self.assertEqual(ManualRecording.objects.count(), 1)         # never another recording
        self.assertFalse(ManualRecording.objects.filter(open=True).exists())
        [(first, end)] = self.files()
        self.assert_near(first, self.at(5), NEAR)
        return cancelled_at, end

    def test_schedule_cancel_during_the_post_roll_cuts_at_the_cancel(self):
        cancelled_at, end = self.cancel_run("cancel", 63)
        self.assert_near(end, cancelled_at, NEAR)                    # 06:59:03, not 06:59:18 (the reproduced +18 s)

    def test_schedule_cancel_before_the_post_roll_cuts_at_the_cancel(self):
        cancelled_at, end = self.cancel_run("cancel", 40)
        self.assert_near(end, cancelled_at, NEAR)                    # not 15 s later

    def test_console_stop_during_the_post_roll_cuts_at_the_stop(self):
        cancelled_at, end = self.cancel_run("stop", 63)
        self.assert_near(end, cancelled_at, NEAR)

    def test_console_stop_before_the_post_roll_cuts_at_the_stop(self):
        cancelled_at, end = self.cancel_run("stop", 40)
        self.assert_near(end, cancelled_at, NEAR)

    def test_cancel_keeps_a_combined_successors_independent_coverage(self):
        self.handles(5, 5)
        a, b, c = self.log(6, self.morning), self.log(7, self.talk), self.log(8, self.music)
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder()
        self.operator()
        self.airs(a[0], self.at(10), 50)                             # A ends 06:59:00
        self.airs(b[0], self.at(63), 40)                             # B joins inside A's post-roll
        self.airs(c[0], self.at(103), 30)
        self.until(lambda: RecordingCoverage.objects.filter(role="associated").exists())
        self.until_time(70)
        reply = self.web_cancel(self.occurrence(self.morning))
        self.assertEqual(reply["stopped"], [])                       # B still holds the shared recording
        self.until(self.concluded(self.talk))
        self.settle()
        self.publish_all()
        first, second = self.occurrence(self.morning), self.occurrence(self.talk)
        self.assertEqual((first.state, second.state), ("cancelled", "completed"), second.outcome)
        self.assertEqual(ManualRecording.objects.count(), 1)
        [(start, end)] = self.files()
        self.assert_near(start, self.at(5), NEAR)
        self.assert_near(end, self.at(108), NEAR)                    # B's own end and post-roll
        self.assertAlmostEqual(second.outcome["handles"]["captured_pre_seconds"], 5, delta=NEAR)

    # ------------------------------------------------------------ unchanged behaviour
    def test_ordinary_manual_stop_keeps_its_configured_handle(self):
        self.handles(5, 15)
        self.start_recorder()
        self.r.config = dataclasses.replace(self.r.config, post_roll=3)
        manual = self.r.command(str(uuid4()), "start", actor="user:7")
        self.advance(10)
        stopped_at = self.clock.now()
        self.assertTrue(self.r.command(str(uuid4()), "stop", manual["recording_id"], actor="user:7")["accepted"])
        self.advance(6)
        self.settle()
        self.publish_all()
        [(_, end)] = self.files()
        # A manual recording's Stop is not a scheduler cut: its own 3 s handle still follows the Stop.
        self.assert_near(end, stopped_at + timedelta(seconds=3), NEAR)
        self.assertEqual(ManualRecordingLeg.objects.get().result["post_roll_frames"], 3 * self.rate)
        self.assertEqual(self.transport.sent, [])


class WaitingSnapshotTests(TimedAudio):
    """D1.2-A: a never-admitted waiting program takes the current handles; admitted ones keep theirs."""

    def test_late_waiting_program_takes_the_current_handles_at_admission(self):
        self.handles(1, 2)
        _a, b = self.log(6, self.talk), self.log(7, self.morning)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        self.advance(125)                                            # 07:00:05: due, but not on air yet
        occurrence = self.occurrence(self.morning)
        self.assertEqual(occurrence.state, "waiting")
        self.assertEqual((occurrence.pre_roll, occurrence.post_roll), (1, 2))
        self.assertFalse(self.sent("start"))
        self.handles(5, 10)
        self.coordinator.next_refresh = 0
        self.airs(b[0], self.at(130), 10)
        self.advance(10)
        [start] = self.sent("start")
        self.assertEqual((start["pre_roll"], start["post_roll"]), (5, 10))
        occurrence.refresh_from_db()
        self.assertEqual((occurrence.pre_roll, occurrence.post_roll), (5, 10))

    def test_admitted_recording_keeps_its_original_handles(self):
        self.handles(5, 5)
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning, library="off")
        self.start_recorder()
        self.airs(a[0], self.at(10), 50)
        self.airs(b[0], self.at(60), 30)
        self.until(lambda: ManualRecording.objects.filter(open=True).exists())
        self.handles(1, 2)
        self.coordinator.next_refresh = 0
        self.until(self.concluded(self.morning))
        self.settle()
        self.publish_all()
        occurrence = self.occurrence(self.morning)
        self.assertEqual((occurrence.pre_roll, occurrence.post_roll), (5, 5))
        _, placement = self.first_stop()
        self.assertEqual(placement, {"post_roll": 5, "at_utc_ns": coordination.ns(self.at(60))})
        [(first, end)] = self.files()
        self.assert_near(first, self.at(5), NEAR)
        self.assert_near(end, self.at(65), NEAR)

    def test_only_never_admitted_waiting_rows_are_refreshable(self):
        self.handles(1, 2)
        _a, b = self.log(6, self.talk), self.log(7, self.morning)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        self.advance(125)
        occurrence = self.occurrence(self.morning)
        never = coordination.Coordinator.never_admitted
        self.assertTrue(never(occurrence))

        def copy(**changes):
            probe = RecordingOccurrence(**{f.attname: getattr(occurrence, f.attname)
                                           for f in RecordingOccurrence._meta.concrete_fields})
            for key, value in changes.items():
                setattr(probe, key, value)
            return probe

        for change in ({"attempts": 1}, {"actual_start": self.at(130)}, {"state": "active"},
                       {"evidence": {"resume_utc_ns": 1}}, {"evidence": {"duration_deadline_utc_ns": 1}}):
            with self.subTest(change=change):
                self.assertFalse(never(copy(**change)))
        self.airs(b[0], self.at(130), 10)
        self.until(lambda: RecordingCoverage.objects.filter(occurrence_id=occurrence.pk).exists())
        # Even with every other field reset, an existing coverage association is durable timing authority.
        self.assertFalse(never(copy(attempts=0, actual_start=None, state="waiting", evidence={})))


class HandoffTests(TimedAudio):
    """D1.2-B: a bounded handoff for a successor whose pre-roll reaches back into a closing recording."""

    def adjacent(self, b_at, *, b_pre=5, length=40, cancel_b=False, air_b=True, a_length=50, max_minutes=240):
        """A (recorded), then a short unrecorded program C whose start establishes A's end, then B (recorded).

        A airs 06:58:10 for ``a_length`` s; C begins as A ends; B begins at ``b_at``. A's end is observed
        the moment C starts, so A's close (end + 5 s post-roll) is reached while B has not aired yet."""
        self.handles(5, 5)
        a = self.log(6, self.morning)
        c, b, d = self.segmented(7, (0, self.music), (20, self.talk), (40, self.music))
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder(max_minutes=max_minutes)
        a_end = 10 + a_length
        self.airs(a[0], self.at(10), a_length)
        self.airs(c[0], self.at(a_end), 4)
        if air_b:
            self.airs(b[0], self.at(b_at), length)
            self.airs(d[0], self.at(b_at + length), 30)
        self.until(lambda: RecordingOccurrence.objects.filter(content_id=self.morning.pk, state="active").exists())
        if b_pre != 5:
            self.handles(b_pre, 5)
            self.coordinator.next_refresh = 0
        if cancel_b:
            self.until(lambda: RecordingOccurrence.objects.filter(content_id=self.talk.pk).exists())
            cancel_occurrences([self.occurrence(self.talk).pk], None, "operator_cancelled")
        self.until(self.concluded(self.morning))
        if air_b and not cancel_b:
            self.until(self.concluded(self.talk))
        else:
            self.advance(20)
        self.settle()
        self.publish_all()
        return self.occurrence(self.morning)

    def segmented(self, hour, *segments):
        """One log hour built from several segments (programs), each with its own three items."""
        plan = [{"minute": minute, "kind": "rotation", "id": content.pk, "name": content.name, "block_id": None,
                 "origin": "weekly", "elapsed": False} for minute, content in segments]
        log = PlaylistLog.objects.create(date=MONDAY, hour=hour, status="approved", segment_plan=plan)
        found, position = [], 0
        for minute, content in segments:
            items = []
            for i in range(3):
                items.append(LogItem.objects.create(
                    playlist_log=log, position=position, scheduled_time=local(MONDAY, hour, minute + i),
                    track_title=f"{content.name} {minute}:{i}", segment_minute=minute))
                position += 1
            found.append(items)
        return found

    def assert_exact_close(self, *, waited):
        stops = self.stops()
        sent = stops[0][0]
        self.assertEqual(stops[0][2], {"post_roll": 5, "at_utc_ns": coordination.ns(self.at(60))})
        if waited:
            self.assertGreaterEqual(sent, self.at(65 + coordination.HANDOFF_SECONDS))
        self.assertLessEqual(sent, self.at(65 + coordination.HANDOFF_SECONDS + 1))
        return sent

    def test_successor_airing_before_the_handoff_boundary_combines(self):
        self.adjacent(66)                                            # padded opening 06:59:01, before A's close
        first, second = self.occurrence(self.morning), self.occurrence(self.talk)
        self.assertEqual((first.state, second.state), ("completed", "completed"), (first.outcome, second.outcome))
        self.assertEqual(ManualRecording.objects.count(), 1)
        self.assertTrue(second.outcome["combined"])
        self.assertAlmostEqual(second.outcome["handles"]["captured_pre_seconds"], 5, delta=NEAR)
        self.assertEqual(len(self.sent("start")), 1)
        [(start, end)] = self.files()
        self.assert_near(start, self.at(5), NEAR)
        self.assert_near(end, self.at(111), NEAR)

    def test_successor_airing_at_the_handoff_boundary(self):
        self.adjacent(65 + coordination.HANDOFF_SECONDS)
        first, second = self.occurrence(self.morning), self.occurrence(self.talk)
        self.assertEqual((first.state, second.state), ("completed", "completed"), (first.outcome, second.outcome))
        spans = self.files()
        # Either outcome keeps every padded window complete; A never runs past its own close unless combined.
        self.assert_near(spans[0][0], self.at(5), NEAR)
        self.assert_near(spans[-1][1], self.at(112), NEAR)
        if len(spans) == 2:
            self.assert_near(spans[0][1], self.at(65), NEAR)
            self.assert_near(spans[1][0], self.at(62), NEAR)
        self.boundary_outcome = len(spans)

    def test_successor_airing_after_the_handoff_boundary_gets_its_own_complete_file(self):
        self.adjacent(65 + coordination.HANDOFF_SECONDS + 1)
        first, second = self.occurrence(self.morning), self.occurrence(self.talk)
        self.assertEqual((first.state, second.state), ("completed", "completed"), (first.outcome, second.outcome))
        self.assertEqual(ManualRecording.objects.count(), 2)
        self.assert_exact_close(waited=True)
        (a_start, a_end), (b_start, b_end) = self.files()
        self.assert_near(a_start, self.at(5), NEAR)
        self.assert_near(a_end, self.at(65), NEAR)                   # the wait never adds audio after A's close
        self.assert_near(b_start, self.at(63), NEAR)                 # B's full pre-roll, from the ring
        self.assert_near(b_end, self.at(113), NEAR)
        self.assertAlmostEqual(second.outcome["handles"]["captured_pre_seconds"], 5, delta=NEAR)

    def test_unobserved_successor_is_not_waited_for_indefinitely(self):
        self.adjacent(200, air_b=False)
        self.assertEqual(ManualRecording.objects.count(), 1)
        self.assert_exact_close(waited=True)
        [(start, end)] = self.files()
        self.assert_near(start, self.at(5), NEAR)
        self.assert_near(end, self.at(65), NEAR)
        self.assertNotEqual(self.occurrence(self.talk).state, "active")

    def test_cancelled_successor_is_not_waited_for(self):
        self.adjacent(90, cancel_b=True)
        self.assertEqual(self.occurrence(self.talk).state, "cancelled")
        self.assertEqual(ManualRecording.objects.count(), 1)
        sent = self.assert_exact_close(waited=False)
        self.assertLess(sent, self.at(65 + 1.1))                     # no handoff wait for a cancelled successor
        [(_, end)] = self.files()
        self.assert_near(end, self.at(65), NEAR)

    def test_successor_without_pre_roll_is_not_waited_for(self):
        self.adjacent(90, b_pre=0)
        self.assertEqual(ManualRecording.objects.count(), 2)
        sent = self.assert_exact_close(waited=False)
        self.assertLess(sent, self.at(65 + 1.1))
        (_, a_end), (b_start, _) = self.files()
        self.assert_near(a_end, self.at(65), NEAR)
        self.assert_near(b_start, self.at(90), NEAR)

    def test_no_overlap_keeps_separate_files(self):
        self.adjacent(100)
        self.assertEqual(ManualRecording.objects.count(), 2)
        self.assert_exact_close(waited=True)
        (_, a_end), (b_start, b_end) = self.files()
        self.assert_near(a_end, self.at(65), NEAR)
        self.assert_near(b_start, self.at(95), NEAR)
        self.assert_near(b_end, self.at(145), NEAR)

    def test_file_limit_inside_the_handoff_window_cuts_at_the_close(self):
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))
        # A: 06:58:10-06:58:59, padded file from 06:58:05; close 06:59:04; the 60 s file limit is 06:59:05,
        # inside the 2 s handoff wait. The wait is skipped, so the limit never adds audio after the close.
        first = self.adjacent(90, a_length=49, max_minutes=60)
        self.assertEqual(first.state, "completed", first.outcome)
        self.assertFalse(first.outcome.get("limit_reached"))
        sent, placement = self.first_stop()
        self.assertEqual(placement, {"post_roll": 5, "at_utc_ns": coordination.ns(self.at(59))})
        self.assertLess(sent, self.at(64 + 1.1))
        (_, a_end), _ = self.files()
        self.assert_near(a_end, self.at(64), NEAR)                   # not 06:59:05

    def test_exact_six_second_overlap_counterexample_keeps_complete_audio_in_two_files(self):
        # Codex counterexample: A 5/15, B 15/3, gap 24 s; the padded windows overlap by 6 s. B's actual air
        # is observed 9 s after A closes, beyond the bounded handoff the recorder can still cut exactly
        # (HOLD_BACK_SECONDS). Combining would need a material recorder change; this is reported as a
        # design issue for operator approval. Until decided: two complete files, never lost audio.
        self.handles(5, 15)
        a, b, c = self.log(6, self.morning), self.log(7, self.talk), self.log(8, self.music)
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder()
        self.airs(a[0], self.at(10), 120)
        self.airs(b[0], self.at(154), 40)
        self.airs(c[0], self.at(194), 30)
        self.until(lambda: RecordingOccurrence.objects.filter(content_id=self.morning.pk, state="active").exists())
        self.handles(15, 3)
        self.coordinator.next_refresh = 0
        self.until(self.concluded(self.talk))
        self.settle()
        self.publish_all()
        first, second = self.occurrence(self.morning), self.occurrence(self.talk)
        self.assertEqual((first.pre_roll, first.post_roll, second.pre_roll, second.post_roll), (5, 15, 15, 3))
        self.assertEqual((first.actual_end, second.actual_start), (self.at(130), self.at(154)))
        self.assertEqual((first.state, second.state), ("completed", "completed"))
        self.assertEqual(ManualRecording.objects.count(), 2)
        (a_start, a_end), (b_start, b_end) = self.files()
        self.assert_near(a_start, self.at(5), NEAR)
        # A ran past 07:00 and its end is established only by the idle rule (20 s), after its close: the
        # Stop arrives late and the encoder already holds a little more audio (reported overrun, as before).
        self.assertGreaterEqual(a_end, self.at(145) - timedelta(seconds=NEAR))
        self.assertLess(a_end, self.at(151))
        self.assert_near(b_start, self.at(139), NEAR)                # the overlapping 6 s are in both files
        self.assert_near(b_end, self.at(197), NEAR)
        self.assertAlmostEqual(first.outcome["handles"]["captured_post_seconds"], 15, delta=NEAR)
        self.assertAlmostEqual(second.outcome["handles"]["captured_pre_seconds"], 15, delta=NEAR)


class AllowanceTests(TimedAudio):
    """D1.3: a joined program's cumulative allowance is charged with the leading handle it was credited."""

    def test_joined_program_reaches_its_limit_through_a_rollover_with_a_fixed_deadline(self):
        self.handles(5, 5)
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))
        a, b, c = self.log(6, self.morning), self.log(7, self.talk), self.log(8, self.music)
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder(max_minutes=30)
        self.airs(a[0], self.at(10), 30)                             # A opens the file at 06:58:05 (padded)
        self.airs(b[0], self.at(20), 40)                             # B joins at 06:58:20, credited 5 s of lead
        self.airs(c[0], self.at(60), 20)
        self.until(self.concluded(self.talk))
        self.settle()
        self.publish_all()
        second = self.occurrence(self.talk)
        self.assertEqual(ManualRecording.objects.count(), 2,         # the file limit forced one rollover
                         (second.state, second.outcome, second.evidence, self.sent("start"),
                          list(ManualRecording.objects.values_list("authority", "cancelled"))))
        rollovers = [p for p in self.sent("start") if "rollover" in p]
        [rollover] = rollovers
        self.assertEqual(rollover["pre_roll"], 0)
        deadline = second.evidence["duration_deadline_utc_ns"]
        # 30 s from B's padded opening (06:58:15), not from its unpadded air start (06:58:50).
        self.assertEqual(deadline, coordination.ns(self.at(45)))
        self.assertEqual(rollover["rollover"]["deadline_utc_ns"], deadline)
        self.assertEqual(second.outcome["handles"]["captured_pre_seconds"], 5)
        self.assertTrue(second.outcome["limit_reached"])
        [(_, cut), (resumed, end)] = self.captured(second)
        self.assert_near(cut, resumed)
        self.assert_near(end, self.at(45), NEAR)
        (one_start, one_end), (two_start, two_end) = self.files()
        self.assert_near(one_start, self.at(5), NEAR)
        self.assert_near(one_end, self.at(35), NEAR)                 # the physical 30 s file limit
        self.assert_near(two_start, self.at(35), NEAR)
        self.assert_near(two_end, self.at(45), NEAR)                 # the cumulative allowance, not 06:58:50
        # The second root reached that same deadline and ended the occurrence: never a re-granted allowance.
        second_root = ManualRecording.objects.order_by("requested_at").last()
        self.assertEqual(second_root.cancelled["reason"], "duration_limit")


class CreditedLeadTests(FileFixture):
    """D1.3 deadline arithmetic against the stored timing authority."""

    def joined(self, *, pre, first_offset):
        occurrence = self.occurrence()
        RecordingOccurrence.objects.filter(pk=occurrence.pk).update(pre_roll=pre)
        occurrence.refresh_from_db()
        root = self.recording(occurrence)
        root.applied = dict(root.applied, max_seconds=30)
        root.save(update_fields=["applied"])
        leg = self.leg(root, "joined.flac")
        if first_offset is not None:
            first = coordination.ns(occurrence.actual_start) - int(first_offset * 10**9)
            ManualRecordingLeg.objects.filter(pk=leg.pk).update(result={"first_sample_utc_ns": first})
        cov = RecordingCoverage.objects.get(recording=root)
        cov.role = "associated"
        return occurrence, root, cov

    def deadline(self, occurrence, cov):
        start = occurrence.actual_start
        cut = coordination.ns(start + timedelta(seconds=10))
        result = coordination.Coordinator(None).rollover_after_limit(cov, cut)
        return (result["duration_deadline_utc_ns"] - coordination.ns(start)) / 10**9

    def test_full_leading_handle_is_charged(self):
        occurrence, _, cov = self.joined(pre=5, first_offset=20)
        self.assertEqual(self.deadline(occurrence, cov), 25)

    def test_clipped_leading_handle_charges_only_what_was_captured(self):
        occurrence, _, cov = self.joined(pre=5, first_offset=2)      # the file began 2 s before B's air
        self.assertEqual(self.deadline(occurrence, cov), 28)

    def test_zero_handle_baseline_is_unchanged(self):
        occurrence, _, cov = self.joined(pre=0, first_offset=20)
        self.assertEqual(self.deadline(occurrence, cov), 30)

    def test_a_later_rollover_carries_the_fixed_deadline_forward(self):
        occurrence, _, cov = self.joined(pre=5, first_offset=20)
        fixed = coordination.ns(occurrence.actual_start + timedelta(seconds=25))
        RecordingOccurrence.objects.filter(pk=occurrence.pk).update(
            pre_roll=0, evidence={"duration_deadline_utc_ns": fixed, "resume_utc_ns": 1})
        cov.occurrence.refresh_from_db()
        self.assertEqual(self.deadline(cov.occurrence, cov), 25)      # not re-derived from the changed handle

    def test_unverifiable_timing_charges_the_full_requested_handle(self):
        occurrence, _, cov = self.joined(pre=5, first_offset=None)
        self.assertEqual(self.deadline(occurrence, cov), 25)


del FileFixture, MarkedAudio
