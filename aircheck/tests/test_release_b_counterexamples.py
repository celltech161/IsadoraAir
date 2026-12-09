"""Counterexamples from the independent r0155 Release B review.

Run with the guarded validation service and a disposable database.
"""
import json
import subprocess
import sys
import threading
from datetime import time, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from aircheck.manual import capture, protocol
from aircheck.models import ManualRecording, ManualRecordingLeg, RecordingCoverage, RecordingOccurrence, RecordingRule
from aircheck.scheduling import evidence, resolve
from aircheck.scheduling.coordinator import ns
from aircheck.scheduling.publication import register_library
from aircheck.scheduling.views import cancel_occurrences
from aircheck.tests.scheduled_recording_support import MONDAY, ZONE, ProgramFixture, local
from aircheck.tests.test_manual_aircheck import wait_for
from aircheck.tests.test_scheduled_recording_coordinator import Harness, SECOND
from authz.models import Capability
from library.models import PlayEventSegment, PlaylistLog


class CoordinatorRegressionTests(Harness):
    def records_morning_then_passes_grace(self, successor):
        a = self.log(6, self.morning)
        self.rule("rotation", rotation=self.morning)
        if successor:
            b = self.log(7, self.talk)
        self.start_recorder()
        self.airs(a[0], self.at(10), 3600)
        if successor:
            self.airs(b[0], self.at(120), 70)
        self.advance(130)
        occurrence = self.occurrence(self.morning)
        self.assertIsNotNone(self.r.active)
        self.assertIsNone(occurrence.actual_end)
        after_grace = occurrence.nominal_end + evidence.END_GRACE + timedelta(seconds=2)
        self.clock.mono += round((after_grace - self.clock.now()).total_seconds() * SECOND)
        self.advance(2)
        return self.occurrence(self.morning)

    def test_end_not_observed_without_successor_reaches_coordinator(self):
        occurrence = self.records_morning_then_passes_grace(False)
        self.assertEqual(occurrence.evidence.get("end_reason"), "end_not_observed")
        self.until(self.concluded(self.morning), limit=12)
        self.assertIn("end_not_observed", self.occurrence(self.morning).outcome["notes"])

    def test_end_not_observed_is_bounded_even_after_successor_starts(self):
        occurrence = self.records_morning_then_passes_grace(True)
        observed = (occurrence.evidence.get("end_reason"), [s[0] for s in self.transport.sent])
        self.assertEqual(observed, ("end_not_observed", ["start", "stop"]))

    def test_delayed_sequential_handoff_combines_if_opening_is_out_of_ring(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder()
        self.airs(a[0], self.at(10), 40)
        self.airs(b[0], self.at(55), 300)
        self.advance(15)
        root = ManualRecording.objects.get(open=True)
        self.advance(165, tick=False)
        available = self.transport.probe(ns(self.at(55)))
        self.assertLess(available.get("retention_margin_seconds", 0), 15)
        self.coordinator.tick()
        occurrence = self.occurrence(self.talk)
        associated = RecordingCoverage.objects.filter(occurrence=occurrence, recording=root).exists()
        self.assertTrue(associated)
        self.assertEqual([s[0] for s in self.transport.sent], ["start"])

    def test_overlap_split_keeps_opening_when_drain_uses_up_ring_margin(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder()
        self.airs(a[0], self.at(10), 80)
        self.airs(b[0], self.at(20), 300)
        self.advance(15)
        first = self.r.active
        self.advance(106, tick=False)
        initial = self.transport.probe(ns(self.at(20)))
        self.assertGreaterEqual(initial["retention_margin_seconds"], 15)
        release = threading.Event()
        finish = first.stage.finish

        def held_finish(result):
            if not release.wait(20):
                raise TimeoutError("test drain did not release")
            return finish(result)

        with patch.object(first.stage, "finish", side_effect=held_finish):
            try:
                self.coordinator.tick()
                self.advance(23)
                lost = self.transport.probe(ns(self.at(20)))
            finally:
                release.set()
            if first.eof:
                wait_for(lambda: self.r.active is None)
        self.advance(2)
        self.assertGreater(lost["shortfall_frames"], 0)
        second = self.occurrence(self.talk)
        same = RecordingCoverage.objects.filter(occurrence=second, recording_id=first.root_id).exists()
        self.assertTrue(same)

    def test_delayed_clock_handoff_preserves_the_successors_remaining_post_roll(self):
        self.rule("clock", mode="clock", clock_start=time(6, 58), clock_end=time(6, 59), date=MONDAY)
        successor = self.rule("clock", mode="clock", clock_start=time(6, 59), clock_end=time(7), date=MONDAY)
        self.start_recorder()
        self.until(lambda: ManualRecording.objects.filter(open=True).exists(), limit=10)
        root = ManualRecording.objects.get(open=True)
        self.advance((self.at(121) - self.clock.now()).total_seconds(), tick=False)
        self.coordinator.tick()
        self.assertTrue(RecordingCoverage.objects.filter(occurrence__rule=successor, recording=root).exists())
        self.assertEqual([action for action, *_ in self.transport.sent], ["start"])
        self.advance(4)
        root.refresh_from_db()
        self.assertFalse(root.open)
        self.settle()
        occurrence = RecordingOccurrence.objects.get(rule=successor)
        self.assertEqual(occurrence.state, "completed", occurrence.outcome)
        self.assert_near(self.captured(occurrence)[0][1], self.at(123))

    def clock_open(self):
        self.rule("clock", mode="clock", clock_start=time(6, 59), clock_end=time(7, 4), date=MONDAY)
        self.start_recorder()

    def test_backward_clock_step_outside_effective_window_declines_and_stops(self):
        self.clock_open()
        self.advance(60)
        root = ManualRecording.objects.get(open=True)
        occurrence = self.occurrence(mode="clock")
        self.clock.offset -= 90 * SECOND
        self.assertLess(self.clock.now(), occurrence.nominal_start - timedelta(seconds=occurrence.pre_roll))
        gate = self.coordinator.continuation_gate(root)
        self.advance(2)
        root.refresh_from_db()
        self.assertEqual((gate, root.open), ("scheduled_occurrence_ended", False))

    def test_clock_step_past_end_falls_back_to_an_immediate_stop(self):
        self.clock_open()
        self.advance(60)
        root = ManualRecording.objects.get(open=True)
        occurrence = self.occurrence(mode="clock")
        self.clock.offset += 360 * SECOND
        self.assertGreater(self.clock.now(), occurrence.nominal_end + timedelta(seconds=occurrence.post_roll))
        self.advance(4)
        root.refresh_from_db()
        stops = [command for command in self.transport.sent if command[0] == "stop"]
        coverage = RecordingCoverage.objects.get(recording=root)
        self.assertEqual(len(stops), 2)
        self.assertNotEqual(stops[0][1], stops[1][1])
        self.assertIn("at_utc_ns", stops[0][4])
        self.assertNotIn("at_utc_ns", stops[1][4])
        self.assertEqual(coverage.requested["stop_refused"], "capture_clock_step")
        self.assertFalse(root.open)

    def test_cancelled_unreceived_start_is_never_resent(self):
        self.clock_open()
        with patch.object(self.transport, "command", side_effect=OSError("not received")):
            self.until(lambda: RecordingCoverage.objects.filter(recording__isnull=True).exists(), limit=70)
        occurrence = self.occurrence(mode="clock")
        self.assertFalse(ManualRecording.objects.exists())
        user = get_user_model().objects.create_user("review-operator")
        self.assertEqual(cancel_occurrences([occurrence.pk], user, "operator_cancelled"), 1)
        self.advance(2)
        self.assertEqual(ManualRecording.objects.count(), 0)
        self.assertFalse(any(s[0] == "start" for s in self.transport.sent))

    def test_cancelled_by_witness_cannot_create_a_new_root(self):
        self.clock_open()
        self.advance(60)
        root = ManualRecording.objects.get(open=True)
        self.r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        wait_for(lambda: self.r.active is None)
        self.authority.cancel("continuation_cancelled_by_witness")
        self.new_generation()
        self.advance(3)
        root.refresh_from_db()
        self.assertEqual(root.cancelled["reason"], "continuation_cancelled_by_witness")
        self.assertEqual(ManualRecording.objects.count(), 1)

    def test_cancel_opening_occurrence_and_stop_at_remaining_program_end(self):
        a, b, c = self.log(6, self.morning), self.log(7, self.talk), self.log(8, self.music)
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder()
        self.airs(a[0], self.at(10), 170)
        self.airs(b[0], self.at(40), 130)
        self.airs(c[0], self.at(180), 30)
        self.until(lambda: RecordingCoverage.objects.filter(role="associated").exists(), limit=140)
        original = self.occurrence(self.morning)
        root = ManualRecording.objects.get(open=True)
        Capability.objects.get_or_create(slug="aircheck.control", defaults={"label": "Aircheck control"})
        # Corrections D7: cancelling an occurrence being recorded needs the explicit station override.
        Capability.objects.get_or_create(slug="aircheck.stop_any", defaults={"label": "Aircheck stop any"})
        client = Client()
        client.force_login(get_user_model().objects.create_superuser("review-cancel-root", password="test"))
        with (override_settings(SECURE_SSL_REDIRECT=False),
              patch.object(protocol, "request", return_value=self.r.durable_status())):
            response = client.post(reverse("aircheck:recording-cancel"), {"key": original.key},
                                   content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(original.coverage.get().ended_at)
        # Coverage can attach at the opening. Advance past the scripted
        # successor, regardless of the tick that associated the coverage.
        self.advance((self.at(185) - self.clock.now()).total_seconds())
        root.refresh_from_db()
        remaining = self.occurrence(self.talk)
        self.assertEqual(remaining.actual_end, self.at(170))
        self.assertFalse(root.open)

    def test_cancelled_lost_start_is_stopped_and_never_reopened(self):
        self.clock_open()
        self.transport.lose_reply = 1
        self.until(lambda: ManualRecording.objects.filter(open=True).exists(), limit=70)
        root = ManualRecording.objects.get(open=True)
        occurrence = self.occurrence(mode="clock")
        self.assertIsNone(occurrence.coverage.get().recording_id)
        user = get_user_model().objects.create_user("cancel-unlinked-start")
        with patch("aircheck.scheduling.views.timezone") as workspace_clock:
            workspace_clock.now.return_value = self.clock.now()
            cancel_occurrences([occurrence.pk], user, "operator_cancelled")
        self.advance(5)
        root.refresh_from_db()
        self.assertFalse(root.open)
        self.assertEqual(ManualRecording.objects.count(), 1)
        self.assertEqual([action for action, *_ in self.transport.sent], ["start", "stop"])

    def test_backward_step_keeps_the_other_clock_window_on_the_same_recording(self):
        first_rule = self.rule("clock", mode="clock", clock_start=time(6, 59), clock_end=time(7, 4), date=MONDAY)
        self.rule("clock", mode="clock", clock_start=time(6, 58), clock_end=time(7, 5), date=MONDAY)
        self.start_recorder()
        self.until(lambda: RecordingCoverage.objects.filter(role="associated").exists(), limit=65)
        root = ManualRecording.objects.get(open=True)
        self.clock.offset -= 10 * SECOND
        self.advance(2)
        root.refresh_from_db()
        coverage = RecordingCoverage.objects.get(occurrence__rule=first_rule)
        self.assertTrue(root.open)
        self.assertEqual(coverage.end_reason, "clock_before_window")
        self.assertEqual([action for action, *_ in self.transport.sent], ["start"])

    def test_unprovenanced_successor_is_not_eligibility_evidence(self):
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        PlaylistLog.objects.filter(pk=b[0].playlist_log_id).update(segment_plan=None)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        self.authority.clock = lambda: {"boot_id": self.authority.boot_id, "mono_ns": self.clock.monotonic_ns(),
                                        "utc_ns": self.clock.time_ns(), "boot_utc_ns": self.clock.offset,
                                        "utc_verified": False, "sync_utc_ns": None}
        self.airs(a[0], self.at(10), 30)
        self.airs(b[0], self.at(120), 180)
        self.advance(32)
        root = ManualRecording.objects.get(open=True)
        self.r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        wait_for(lambda: self.r.active is None)
        self.new_generation()
        self.advance(90, tick=False)
        root.refresh_from_db()
        verdict = self.coordinator.continuation_gate(root)
        self.r.try_continuation()
        self.assertIsNotNone(verdict)
        self.assertEqual(ManualRecordingLeg.objects.filter(recording=root).count(), 1)

    def test_unlinked_accepted_start_keeps_library_opt_out(self):
        self.rule("clock", mode="clock", clock_start=time(6, 59), clock_end=time(7, 4), date=MONDAY, library="off")
        self.start_recorder(register=True)
        self.transport.lose_reply = 1
        self.until(lambda: ManualRecording.objects.filter(open=True).exists(), limit=70)
        root = ManualRecording.objects.get(open=True)
        pending = RecordingCoverage.objects.get(occurrence=self.occurrence(mode="clock"))
        self.assertIsNone(pending.recording_id)
        observed = register_library(root)
        self.advance(5, tick=False)
        reply = self.r.command(str(uuid4()), "stop", str(root.pk), actor="user:7")
        self.assertTrue(reply["accepted"], reply)
        self.advance(5, tick=False)
        wait_for(lambda: self.r.active is None)
        self.worker.tick()
        leg = root.legs.get()
        self.assertEqual((observed, leg.state, leg.library_state), (False, "published", "disabled"))

    def test_pause_then_resume_before_airtime_rearms_the_same_occurrence(self):
        self.clock_open()
        self.advance(2)
        original = self.occurrence(mode="clock")
        self.assertEqual(original.state, "scheduled")
        RecordingRule.objects.filter(pk=original.rule_id).update(enabled=False)
        self.coordinator.next_refresh = 0
        self.coordinator.tick()
        original.refresh_from_db()
        self.assertEqual(original.state, "superseded")
        RecordingRule.objects.filter(pk=original.rule_id).update(enabled=True)
        self.coordinator.next_refresh = 0
        self.advance(60)
        original.refresh_from_db()
        self.assertEqual((original.state, ManualRecording.objects.filter(open=True).count()), ("active", 1))


class IdentityRegressionTests(ProgramFixture, TestCase):
    def test_explicit_adjacent_same_source_occurrences_remain_distinct(self):
        self.block(MONDAY, 6, self.morning)
        self.block(MONDAY, 7, self.morning)
        early = self.rule("occurrence", date=MONDAY, start_minute=360, label="First program")
        later = self.rule("occurrence", date=MONDAY, start_minute=420, label="Second program")
        found = resolve.resolve(local(MONDAY, 6), local(MONDAY, 8), zone=ZONE)
        self.assertEqual([candidate.rule.pk for candidate in found], [early.pk, later.pk])

    def test_uninterrupted_source_keeps_same_identity_as_lookback_advances(self):
        self.week({hour: self.morning for hour in range(24)})
        self.rule("rotation", rotation=self.morning)
        first = resolve.resolve(local(MONDAY, 8), local(MONDAY, 9), zone=ZONE)
        later = resolve.resolve(local(MONDAY, 9), local(MONDAY, 10), zone=ZONE)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(later), 1)
        self.assertEqual(first[0].id, later[0].id)

    def test_clock_rule_edit_preserves_a_cancelled_overlapping_window(self):
        rule = self.rule("clock", mode="clock", clock_start=time(6), clock_end=time(8), weekdays=[0])
        before = resolve.resolve(local(MONDAY, 5), local(MONDAY, 9), zone=ZONE)[0]
        RecordingOccurrence.objects.create(id=before.id, key=before.key, mode="clock", label=before.label,
                                            nominal_start=before.nominal_start, nominal_end=before.nominal_end,
                                            rule=rule, rule_ids=[rule.pk], state="cancelled")
        rule.clock_end = time(7, 45)
        rule.save(update_fields=["clock_end"])
        after = resolve.resolve(local(MONDAY, 5), local(MONDAY, 9), zone=ZONE)[0]
        self.assertEqual(after.id, before.id)
        self.assertEqual(after.nominal_end, local(MONDAY, 7, 45))
        future = resolve.resolve(local(MONDAY + timedelta(days=7), 5), local(MONDAY + timedelta(days=7), 9), zone=ZONE)
        self.assertNotEqual(future[0].id, before.id)



class EvidenceRegressionTests(ProgramFixture, TestCase):
    def test_resumed_engine_segment_stays_airing_into_the_next_program(self):
        _, (a,) = self.log(MONDAY, 6, [(0, self.morning)], items=1)
        _, (b,) = self.log(MONDAY, 7, [(0, self.talk)], items=1)
        start, next_start, end = local(MONDAY, 6), local(MONDAY, 7), local(MONDAY, 8)
        played = self.air(a, start, interrupted_at=start + timedelta(minutes=58))
        # The engine leaves the parent PlayEvent interrupted on a resumed generation.
        PlayEventSegment.objects.create(play_event=played, log_item_id_snapshot=a.pk,
                                        started_at=next_start - timedelta(seconds=2), evidence_state="active")
        self.air(b, next_start)
        occurrence = SimpleNamespace(content_kind="rotation", content_id=self.morning.pk,
                                     nominal_start=start, nominal_end=next_start)
        successor = "rotation", self.talk.pk, next_start, end
        boundaries = evidence.program_boundaries(occurrence, successor, next_start + timedelta(seconds=2), zone=ZONE)
        self.assertEqual((boundaries.airing, boundaries.end), (True, None))

    def test_recent_member_checkpoint_keeps_audio_airing_after_grace(self):
        _, (a,) = self.log(MONDAY, 6, [(0, self.morning)], items=1)
        _, (b,) = self.log(MONDAY, 7, [(0, self.talk)], items=1)
        start, next_start, end = local(MONDAY, 6), local(MONDAY, 7), local(MONDAY, 8)
        now = next_start + evidence.END_GRACE + timedelta(seconds=10)
        event = self.air(a, start)
        PlayEventSegment.objects.create(play_event=event, started_at=start,
                                        last_confirmed_at=now - timedelta(seconds=2),
                                        confirmed_duration_seconds=(now - start).total_seconds() - 2)
        self.air(b, next_start, timedelta(seconds=30))
        occurrence = SimpleNamespace(content_kind="rotation", content_id=self.morning.pk,
                                     nominal_start=start, nominal_end=next_start)
        following = ("rotation", self.talk.pk, next_start, end)
        found = evidence.program_boundaries(occurrence, following, now, zone=ZONE)
        self.assertEqual((found.airing, found.end), (True, None))
        stale = evidence.program_boundaries(occurrence, following, now + timedelta(minutes=1), zone=ZONE)
        again = evidence.program_boundaries(occurrence, following, now + timedelta(minutes=2), zone=ZONE)
        self.assertEqual((stale.reason, again.reason), ("end_not_observed", "end_not_observed"))
        self.assertEqual(stale.end, again.end)
        self.assertGreaterEqual(stale.end, now - timedelta(seconds=2))



class MigrationRegressionTests(TransactionTestCase):
    def test_r0154_to_candidate_migrates_existing_rows_and_has_consistent_history(self):
        before = {"hardware": "0012_audiopipeline_audio_gap_diagnostics_enabled",
                  "library": "0103_remotedjconfig_auto_reconnect_enabled",
                  "aircheck": "0005_manualaircheckconfig_max_duration_minutes"}
        after = {"hardware.0013_audiopipeline_supported_sample_rates": ["AlterField"],
                 "library.0104_program_provenance": ["AddField", "AddField"],
                 "library.0105_logitem_playback_reclaimed_at": ["AddField"],
                 "aircheck.0006_scheduled_recording": ["CreateModel", "CreateModel", "CreateModel"]}
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        original = [(app, before.get(app, name)) for app, name in leaves]
        try:
            executor.migrate(original)
            loader = MigrationLoader(connection)
            loader.check_consistent_history(connection)
            self.assertEqual(loader.detect_conflicts(), {})
            apps = loader.project_state(original).apps
            apps.get_model("hardware", "AudioPipeline").objects.update_or_create(pk=1, defaults={"sample_rate": 96000})
            log = apps.get_model("library", "PlaylistLog").objects.create(date=MONDAY, hour=6, status="approved")
            item = apps.get_model("library", "LogItem").objects.create(
                playlist_log=log, position=0, scheduled_time=local(MONDAY, 6), track_title="Legacy")
            executor = MigrationExecutor(connection)
            pending = [f"{migration.app_label}.{migration.name}" for migration, backwards in executor.migration_plan(leaves)
                       if not backwards]
            self.assertEqual(set(pending), set(after))
            # Update Center runs the classifier in a fresh process. Reuse
            # that boundary so previous tests cannot mutate its model state.
            output = subprocess.check_output([sys.executable, "-c", """
import json
import sys

import django
from django.db.migrations.loader import MigrationLoader

django.setup()
from updatecenter.management.commands.updatecenter_probe import _serialize_exact_plan

print(json.dumps(_serialize_exact_plan(MigrationLoader(None), sys.argv[1:])))
""", *pending], timeout=30, text=True)
            for step in json.loads(output.splitlines()[-1]):
                operations = step["operations"]
                self.assertEqual([op["operation"] for op in operations], after[step["ref"]])
                self.assertEqual([op["classification"] for op in operations], ["additive"] * len(operations), step)
            executor.migrate(leaves)
            loader = MigrationLoader(connection)
            loader.check_consistent_history(connection)
            self.assertEqual(loader.detect_conflicts(), {})
            apps = loader.project_state().apps
            self.assertEqual(apps.get_model("hardware", "AudioPipeline").objects.get(pk=1).sample_rate, 96000)
            self.assertIsNone(apps.get_model("library", "PlaylistLog").objects.get(pk=log.pk).segment_plan)
            self.assertIsNone(apps.get_model("library", "LogItem").objects.get(pk=item.pk).segment_minute)
        finally:
            MigrationExecutor(connection).migrate(leaves)
