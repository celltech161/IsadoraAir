"""Guarded recorder regressions for Stage 4 PCM authority and renewed air."""
from threading import Event, Thread
from unittest.mock import patch

from django.db import connections

from aircheck.manual import config as manual_config
from aircheck.manual.authority import write_authority
from aircheck.models import ManualRecording, ManualRecordingLeg, RecordingCoverage, RecordingOccurrence
from aircheck.scheduling.coordinator import ns
from aircheck.scheduling.membership import MEMBER, memberships
from aircheck.tests.test_release_d_handles import MarkedAudio
from aircheck.tests.test_release_d_stage4_carried_coverage import CarriedFixture, OWNER, PROTECTED
from aircheck.tests.test_scheduled_recording_coordinator import SECOND


class CarriedProgressTests(CarriedFixture):
    def test_delayed_pcm_keeps_owner_stop_protected_until_the_close_is_captured(self):
        self.clock_rule(self.at(60), self.at(120))
        self.start_recorder()
        root_id = self.manual()
        self.run_to(119, root_id)
        coverage = RecordingCoverage.objects.get(recording_id=root_id)
        accepted = self.r.active.next_sample
        self.clock.mono += 5 * SECOND
        self.coordinator.tick()
        self.assertEqual(self.r.active.next_sample, accepted)
        self.assertEqual(self.r.status()["ring"]["latest_utc_ns"], ns(self.at(119)))
        self.assert_refused(root_id)
        coverage.refresh_from_db()
        self.assertIsNone(coverage.ended_at)

        # Release the delayed delivery with the original contiguous sample timestamps.
        self.clock.mono -= 5 * SECOND
        self.advance(5, tick=False)
        self.coordinator.tick()
        coverage.refresh_from_db()
        proof = coverage.requested["concluded"]
        self.assertEqual((proof["disposition"], proof["close_utc_ns"]), ("captured_close", ns(self.at(123))))
        self.assertEqual(proof["generation"], self.generation)
        self.assertEqual(proof["leg"], str(self.r.active.recording_id))
        self.assertGreaterEqual(proof["accepted_end_sample"], proof["close_sample"])
        self.assertGreater(proof["close_sample"], accepted)
        self.assertEqual(self.occurrence(mode="clock").state, "active")
        self.assertNotIn("captured", self.occurrence(mode="clock").outcome)

        stopped = self.finish_owner_stop(root_id)
        leg = ManualRecordingLeg.objects.get(recording_id=root_id)
        first, end = self.decoded_span(leg)
        self.assertLess(first, self.at(58))
        self.assert_near(end, stopped, 0.15)
        self.assertGreaterEqual(leg.result["end_sample_utc_ns"], ns(self.at(123)))

    def test_physical_limit_drain_preserves_protection_until_the_durable_close(self):
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder(max_minutes=30)
        root_id = self.manual()
        session = self.r.active
        self.airs(a[0], self.at(15), 17)
        self.airs(b[0], self.at(32), 25)
        staged, release = Event(), Event()
        observed = {}
        finish = session.stage.finish

        def delay_terminal_write(result):
            observed.update(result)
            staged.set()
            if not release.wait(8):
                raise TimeoutError("test did not release the terminal staging write")
            return finish(result)

        # Drive the real PCM callbacks even while encoder staging is deliberately held.
        with (patch.object(session.stage, "finish", side_effect=delay_terminal_write),
              patch.object(self, "feed_period", lambda: MarkedAudio.feed_period(self))):
            try:
                self.run_to(36, root_id)
                self.assertTrue(staged.wait(4))
                root = ManualRecording.objects.get(pk=root_id)
                leg = ManualRecordingLeg.objects.get(pk=root.current_leg_id)
                self.assertEqual((root.open, root.state, leg.state, leg.result), (True, "active", "writing", {}))
                self.assertEqual((session.eof, observed["reason"]), (True, "duration_limit"))
                self.assertLess(observed["end_sample_utc_ns"], ns(self.at(35)))
                reply = self.stop(root_id)
                self.assertEqual((reply["accepted"], reply.get("reason")), (False, PROTECTED), reply)
                self.assertTrue(ManualRecording.objects.get(pk=root_id).open)
            finally:
                release.set()
                session.thread.join(5)
        root.refresh_from_db()
        self.assertEqual((root.open, root.cancelled["reason"]), (False, "duration_limit"))
        self.until(self.concluded(self.morning))
        self.settle()
        self.publish_all()
        _, end = self.decoded_span(leg)
        self.assert_near(end, self.at(33), 0.15)
        outcome = self.occurrence(self.morning).outcome
        self.assertTrue(outcome["limit_reached"])
        self.assertAlmostEqual(outcome["handles"]["captured_post_seconds"], 1, delta=0.15)

    def test_cumulative_deadline_also_requires_accepted_pcm(self):
        a = self.log(6, self.morning)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        root_id = self.manual()
        self.airs(a[0], self.at(20), 70)
        self.run_to(39, root_id)
        occurrence = self.occurrence(self.morning)
        RecordingOccurrence.objects.filter(pk=occurrence.pk).update(evidence=dict(
            occurrence.evidence, duration_deadline_utc_ns=ns(self.at(40)), resume_utc_ns=ns(self.at(20))))
        self.clock.mono += 2 * SECOND
        self.coordinator.tick()
        self.assert_refused(root_id)
        self.clock.mono -= 2 * SECOND
        self.advance(2)
        coverage = RecordingCoverage.objects.get(recording_id=root_id)
        self.assertIsNone(self.refusal(root_id))
        self.assertEqual(coverage.requested["concluded"]["boundary"], "duration_limit")
        self.assertGreaterEqual(coverage.requested["concluded"]["accepted_through_utc_ns"], ns(self.at(40)))
        self.assertTrue(self.stop(root_id)["accepted"])

    def test_a_timestamp_jump_without_corresponding_pcm_does_not_prove_the_cut(self):
        self.clock_rule(self.at(60), self.at(120))
        self.start_recorder()
        root_id = self.manual()
        self.run_to(119, root_id)
        self.clock.mono += 4 * SECOND
        self.advance(1, tick=False)
        self.assertGreater(self.r.status()["ring"]["latest_utc_ns"], ns(self.at(123)))
        self.coordinator.tick()
        self.assert_refused(root_id)

    def test_unconfirmed_placement_or_a_changed_source_cannot_release_stop(self):
        self.clock_rule(self.at(60), self.at(120))
        self.start_recorder()
        root_id = self.manual()
        self.run_to(122, root_id)
        self.advance(2, tick=False)
        session = self.r.active
        with patch.object(session.start_boundary, "deadline_ns", self.clock.monotonic_ns() + SECOND):
            self.coordinator.tick()
            self.assert_refused(root_id)
        self.new_generation()
        self.advance(1, tick=False)
        self.assertNotEqual(session.generation, self.r.ring.generation)
        self.coordinator.tick()
        self.assert_refused(root_id)


class RenewedAirTests(CarriedFixture):
    def earlier_obligation(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        root_id = self.manual()
        self.airs(a[0], self.at(30), 20)
        self.airs(b[0], self.at(50), 10)
        self.airs(a[1], self.at(65), 20)
        self.run_to(60, root_id)
        coverage = RecordingCoverage.objects.get(recording_id=root_id)
        self.assertIsNotNone(coverage.ended_at)
        self.assertIsNone(self.refusal(root_id))
        return root_id, coverage

    def test_same_occurrence_renews_protection_through_its_later_handle(self):
        root_id, coverage = self.earlier_obligation()
        self.run_to(66, root_id)
        self.assert_refused(root_id)
        renewed = RecordingCoverage.objects.get(recording_id=root_id)
        self.assertEqual((renewed.pk, renewed.begun_at), (coverage.pk, coverage.begun_at))
        self.assertIsNone(renewed.ended_at)
        [old] = renewed.requested["previous_conclusions"]
        self.assertEqual(old["close_utc_ns"], ns(self.at(53)))
        self.run_to(87, root_id)
        self.assert_refused(root_id)
        self.run_to(92, root_id)
        self.assertIsNone(self.refusal(root_id))
        current = RecordingCoverage.objects.get(recording_id=root_id)
        self.assertEqual(current.requested["previous_conclusions"], [old])
        self.assertEqual(current.requested["concluded"]["close_utc_ns"], ns(self.at(88)))
        stopped = self.finish_owner_stop(root_id)
        root = ManualRecording.objects.get(pk=root_id)
        self.assertEqual(root.authority, OWNER)
        [leg] = root.legs.all()
        first, end = self.decoded_span(leg, contains=(self.at(35), self.at(72)))
        self.assertLess(first, self.at(30))
        self.assert_near(end, stopped, 0.15)
        self.assertGreater(end, self.at(88))
        self.assertAlmostEqual(leg.publication["frames"] / self.rate, (end - first).total_seconds(), delta=0.15)
        occurrence = self.occurrence(self.morning)
        self.assertEqual((occurrence.actual_start, occurrence.actual_end), (self.at(30), self.at(85)))
        self.assertTrue(occurrence.outcome["captured"]["complete"])
        [association] = memberships(leg)
        self.assertEqual((association.status, association.extent), (MEMBER, "full"))

    def test_later_observed_end_extends_protection_even_without_a_live_tick(self):
        root_id, coverage = self.earlier_obligation()
        self.advance(26, tick=False)
        self.coordinator.tick()
        self.assertEqual(self.clock.now(), self.at(86))
        self.assert_refused(root_id)
        coverage.refresh_from_db()
        self.assertIsNone(coverage.ended_at)
        self.assertEqual(len(coverage.requested["previous_conclusions"]), 1)
        self.run_to(92, root_id)
        coverage.refresh_from_db()
        self.assertEqual(coverage.requested["concluded"]["close_utc_ns"], ns(self.at(88)))
        self.assertTrue(self.stop(root_id)["accepted"])

    def test_newly_renewed_row_wins_against_a_previously_eligible_owner_stop(self):
        root_id, coverage = self.earlier_obligation()
        self.advance(6, tick=False)
        entered = Event()
        replies = []
        stop = self.r.authority.stop

        def at_stop(*args, **kwargs):
            entered.set()
            return stop(*args, **kwargs)

        def owner_stop():
            try:
                replies.append(self.stop(root_id))
            finally:
                connections.close_all()

        with patch.object(self.r.authority, "stop", side_effect=at_stop):
            with write_authority():
                thread = Thread(target=owner_stop, daemon=True)
                thread.start()
                self.assertTrue(entered.wait(4))
                self.coordinator.tick()
            thread.join(4)
        self.assertFalse(thread.is_alive())
        [reply] = replies
        self.assertEqual((reply["accepted"], reply.get("reason")), (False, PROTECTED), reply)
        self.assertTrue(ManualRecording.objects.get(pk=root_id).open)
        coverage.refresh_from_db()
        self.assertIsNone(coverage.ended_at)

    def test_owner_stop_winning_before_renewal_leaves_the_closed_root_closed(self):
        root_id, coverage = self.earlier_obligation()
        self.advance(6, tick=False)
        now = self.clock.now()
        occurrence = self.occurrence(self.morning)
        bound = self.coordinator.bound(occurrence, now)
        root = ManualRecording.objects.get(pk=root_id)
        self.assertTrue(bound.airing)
        self.assertTrue(self.stop(root_id)["accepted"])
        self.coordinator.cover_manually(occurrence, root, bound, now)
        coverage.refresh_from_db()
        self.assertIsNotNone(coverage.ended_at)
        self.assertFalse(ManualRecording.objects.get(pk=root_id).open)
        self.until(lambda: RecordingCoverage.objects.filter(
            occurrence=occurrence, role="opened", recording__open=True).exists())
