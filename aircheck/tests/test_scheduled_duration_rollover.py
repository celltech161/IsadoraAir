"""Combined recordings at the accepted physical and occurrence duration limits."""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model

from aircheck.manual import config as manual_config
from aircheck.models import ManualRecording, RecordingCoverage
from aircheck.scheduling import coordinator
from aircheck.scheduling.coordinator import ns
from aircheck.scheduling.publication import register_library
from aircheck.scheduling.views import cancel_occurrences
from aircheck.tests.test_manual_aircheck import wait_for
from aircheck.tests.test_scheduled_recording_coordinator import Harness, RATE, SECOND
from library.models import Rotation


class DurationRolloverTests(Harness):
    HANDLES = (0, 0)              # Release B limit arithmetic; padded rollovers: test_release_d_handles

    def pair(self, second_length, *, seconds_per_minute=1):
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", seconds_per_minute))
        first, second, following = self.log(6, self.morning), self.log(7, self.talk), self.log(8, self.music)
        self.rule("rotation", rotation=self.morning, library="off")
        self.rule("rotation", rotation=self.talk, library="on")
        self.start_recorder(max_minutes=30)
        limit = seconds_per_minute * 30
        opening = limit + 5
        self.airs(first[0], self.at(10), opening - 10)
        self.airs(second[0], self.at(opening), second_length)
        self.airs(following[0], self.at(opening + second_length + 1), 20)
        return second

    def test_two_adjacent_programs_continue_with_complete_audio_and_the_new_openers_preference(self):
        self.pair(30)
        self.until(lambda: RecordingCoverage.objects.filter(role="associated").exists())
        self.transport.lose_reply = 1
        self.until(self.concluded(self.talk))
        self.settle()
        first, second = self.occurrence(self.morning), self.occurrence(self.talk)
        self.assertEqual((first.state, second.state), ("completed", "completed"))
        self.assertEqual(second.outcome["captured"]["gaps"], [])
        self.assertEqual(second.outcome["captured"]["covered_seconds"], 30)
        original, replacement = ManualRecording.objects.order_by("requested_at")
        self.assertEqual(original.cancelled["reason"], "duration_limit")
        self.assertEqual(replacement.authority, f"scheduler:{second.pk}")
        self.assertFalse(register_library(original))
        self.assertTrue(register_library(replacement))
        [(original_start, cut), (resumed, end)] = self.captured(second)
        self.assert_near(original_start, self.at(10))
        self.assert_near(cut, self.at(40))
        self.assert_near(resumed, cut)
        self.assert_near(end, self.at(65))
        placement = replacement.legs.get().manifest["start_request"]["parameters"]
        self.assertEqual(placement["rollover"], {"cut_utc_ns": ns(cut), "deadline_utc_ns": ns(self.at(65))})
        self.assertEqual(set(second.coverage.values_list("role", flat=True)), {"associated", "opened"})

    def test_adjacent_chain_crosses_two_physical_limits(self):
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))
        self.enterContext(patch.object(coordinator, "ARM_PROGRAM", timedelta(hours=3)))
        music = Rotation.objects.create(name="Unrecorded successor")
        programs = [self.morning, self.talk, self.music]
        for hour, content, start, end in zip(range(6, 10), [*programs, music], (10, 34, 56, 81), (34, 56, 80, 100)):
            items = self.log(hour, content)
            self.airs(items[0], self.at(start), end - start)
            if content in programs:
                self.rule("rotation", rotation=content)
        self.start_recorder(max_minutes=30)
        self.until(self.concluded(self.music))
        self.settle()
        first, second, third = [self.occurrence(content) for content in programs]
        self.assertTrue(all(row.state == "completed" and not row.outcome["captured"]["gaps"]
                            for row in (first, second, third)))
        self.assertEqual([row.outcome["captured"]["covered_seconds"] for row in (first, second, third)],
                         [24.5, 22.5, 24.5])
        roots = list(ManualRecording.objects.order_by("requested_at"))
        self.assertEqual(len(roots), 3)
        self.assertEqual([root.cancelled["reason"] for root in roots[:2]], ["duration_limit", "duration_limit"])
        self.assert_near(self.captured(second)[1][0], self.at(40))
        self.assert_near(self.captured(third)[1][0], self.at(64))
        self.assertEqual(third.evidence["duration_deadline_utc_ns"], ns(self.at(86)))

    def test_an_occurrence_combined_on_two_roots_keeps_the_same_allowance_on_the_third(self):
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))
        self.enterContext(patch.object(coordinator, "ARM_PROGRAM", timedelta(hours=3)))
        # Both restarts have the same PCM cut. Arrange the fixture so the
        # earlier program sorts first under the scheduler's existing tie-break.
        earlier, later = sorted((self.talk, self.music), key=lambda source: f"{source.pk}|")
        a, b, c = self.log(6, self.morning), self.log(7, earlier), self.log(8, later)
        for content in (self.morning, earlier, later):
            self.rule("rotation", rotation=content)
        self.start_recorder(max_minutes=30)
        self.airs(a[0], self.at(10), 20)
        self.airs(b[0], self.at(30), 40)
        self.airs(c[0], self.at(35), 20)
        self.airs(c[1], self.at(55), 35)
        self.until(lambda: RecordingCoverage.objects.filter(
            occurrence__content_id=later.pk, role="associated").count() == 2, limit=56)
        self.advance((self.at(68) - self.clock.now()).total_seconds(), tick=False)
        wait_for(lambda: self.r.active is None)
        self.until(self.concluded(later))
        self.advance(20)
        occurrence = self.occurrence(later)
        self.assertEqual((occurrence.state, occurrence.outcome["final_reason"]), ("partial", "duration_limit"))
        self.assertEqual(occurrence.outcome["captured"]["covered_seconds"], 30, occurrence.outcome)
        self.assertEqual(occurrence.evidence["duration_deadline_utc_ns"], ns(self.at(65)))
        self.assertEqual(ManualRecording.objects.count(), 3)
        third = ManualRecording.objects.order_by("requested_at").last()
        self.assertEqual(third.authority, f"scheduler:{occurrence.pk}")
        self.assertGreater(third.requested_at, self.at(65))
        self.assertEqual(list(occurrence.coverage.values_list("role", flat=True)), ["associated", "associated", "opened"])
        self.assertEqual(third.legs.get().manifest["span"]["offset_ns"], 25 * SECOND)
        self.assert_near(self.captured(occurrence)[2][1], self.at(65))

    def test_joined_program_can_spend_only_the_remainder_of_its_allowance(self):
        self.pair(55)
        self.until(self.concluded(self.talk))
        self.advance(35)
        occurrence = self.occurrence(self.talk)
        self.assertEqual((occurrence.state, occurrence.outcome["final_reason"]), ("partial", "duration_limit"))
        self.assertEqual(occurrence.outcome["captured"]["covered_seconds"], 30)
        original, replacement = ManualRecording.objects.order_by("requested_at")
        self.assertEqual(replacement.cancelled["reason"], "duration_limit")
        leg = replacement.legs.get()
        self.assertEqual(leg.manifest["span"]["offset_ns"], 5 * SECOND)
        self.assertEqual(leg.result["accepted_end_sample"] - leg.result["accepted_first_sample"], 25 * RATE)
        self.assert_near(self.captured(occurrence)[1][1], self.at(65))
        self.assertEqual(len([sent for sent in self.transport.sent if sent[0] == "start"]), 2)

    def test_single_overlong_program_stays_stopped_while_its_audio_continues(self):
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))
        items = self.log(6, self.morning)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder(max_minutes=30)
        for item, start, length in zip(items, (10, 36, 62), (26, 26, 26)):
            self.airs(item, self.at(start), length)
        self.until(self.concluded(self.morning))
        self.advance(35)
        occurrence = self.occurrence(self.morning)
        self.assertEqual((occurrence.state, occurrence.outcome["final_reason"]), ("partial", "duration_limit"))
        self.assertEqual(ManualRecording.objects.count(), 1)
        self.assert_near(self.captured(occurrence)[0][1], self.at(40))

    def test_cancellation_after_the_physical_cut_suppresses_the_replacement_start(self):
        self.pair(30)
        self.until(lambda: RecordingCoverage.objects.filter(role="associated").exists())
        first_root = ManualRecording.objects.get(open=True)
        self.advance(6, tick=False)
        wait_for(lambda: self.r.active is None)
        first_root.refresh_from_db()
        self.assertEqual(first_root.cancelled["reason"], "duration_limit")
        occurrence = self.occurrence(self.talk)
        operator = get_user_model().objects.create_user("duration-boundary-operator")
        self.assertEqual(cancel_occurrences([occurrence.pk], operator, "operator_cancelled"), 1)
        self.advance(45)
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "cancelled")
        self.assertEqual(ManualRecording.objects.count(), 1)
        self.assertEqual([sent[0] for sent in self.transport.sent], ["start"])

    def test_unreceived_rollover_start_is_not_replayed_after_the_program_ends(self):
        self.pair(17)
        self.until(lambda: RecordingCoverage.objects.filter(role="associated").exists())
        with patch.object(self.transport, "command", side_effect=OSError("fixture Start not received")):
            self.until(lambda: RecordingCoverage.objects.filter(recording__isnull=True).exists(), limit=16)
        self.advance((self.at(55) - self.clock.now()).total_seconds(), tick=False)
        self.coordinator.tick()
        self.until(self.concluded(self.talk), limit=5)
        occurrence = self.occurrence(self.talk)
        self.assertEqual(occurrence.state, "partial")
        self.assertTrue(occurrence.coverage.filter(end_reason="rollover_no_longer_eligible").exists())
        self.assertEqual(ManualRecording.objects.count(), 1)
        self.assertEqual([sent[0] for sent in self.transport.sent], ["start"])

    def test_associated_program_ending_at_the_limit_does_not_open_another_recording(self):
        self.pair(5)
        self.until(self.concluded(self.talk))
        self.advance(10)
        occurrence = self.occurrence(self.talk)
        self.assertEqual(occurrence.state, "completed", occurrence.outcome)
        self.assertEqual(ManualRecording.objects.count(), 1)
        self.assert_near(self.captured(occurrence)[0][1], self.at(40))

    def test_manual_recording_still_ends_at_its_own_physical_duration_limit(self):
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))
        self.start_recorder(max_minutes=30)
        reply = self.r.command(str(uuid4()), "start", actor="user:7")
        self.assertTrue(reply["accepted"], reply)
        self.advance(40)
        wait_for(lambda: self.r.active is None)
        root = ManualRecording.objects.get()
        leg = root.legs.get()
        self.assertEqual(root.cancelled["reason"], "duration_limit")
        self.assertEqual(leg.manifest["span"]["offset_ns"], 0)
        self.assertEqual(leg.result["accepted_end_sample"] - leg.result["accepted_first_sample"], 30 * RATE)
        self.assertEqual(self.transport.sent, [])

    def test_expired_ring_audio_is_reported_as_a_gap(self):
        items = self.pair(140, seconds_per_minute=5)
        # Add current engine evidence once the beginning of the remainder has
        # aged out of the ring and the first element's bare event is stale.
        self.airs(items[1], self.at(280), 15)
        self.until(lambda: RecordingCoverage.objects.filter(role="associated").exists(), limit=170)
        self.advance((self.at(285) - self.clock.now()).total_seconds(), tick=False)
        wait_for(lambda: self.r.active is None)
        self.assertGreater(self.transport.probe(ns(self.at(160)))["shortfall_frames"], 0)
        self.coordinator.tick()
        self.until(self.concluded(self.talk), limit=40)
        self.settle()
        occurrence = self.occurrence(self.talk)
        [(_, cut), (resumed, end)] = self.captured(occurrence)
        self.assertEqual(occurrence.state, "partial")
        self.assert_near(cut, self.at(160))
        self.assert_near(resumed, self.at(165))
        self.assertGreaterEqual(end, self.at(295))
        self.assertEqual(occurrence.outcome["captured"]["gaps"], [[cut.isoformat(), resumed.isoformat()]])

    def test_refused_replacement_preserves_the_first_files_audio(self):
        self.pair(30)
        self.until(lambda: RecordingCoverage.objects.filter(role="associated").exists())
        with patch.object(self.staging, "open_recording", side_effect=OSError("fixture staging unavailable")):
            self.until(self.concluded(self.talk))
        occurrence = self.occurrence(self.talk)
        self.assertEqual((occurrence.state, occurrence.outcome["captured"]["covered_seconds"]), ("partial", 5))
        self.assertEqual(ManualRecording.objects.get().cancelled["reason"], "duration_limit")
        self.assertEqual(occurrence.outcome["last_refusal"], "fixture staging unavailable")
        [(_, end)] = self.captured(occurrence)
        self.assert_near(end, self.at(40))
