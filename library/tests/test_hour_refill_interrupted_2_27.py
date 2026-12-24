"""Roadmap 2.27 final: Interrupted Playback Recovery as an hour-refill cause.

Every recovery runs the real PlaybackEngine.start() up to the first deck, over a log and play records shaped like
KOGR's power loss of 2026-12-23: a long song 750 s in, an operator-inserted report queued behind it, no resume file
(tmpfs) after the reboot. Installs go through the real runner, installer and policy row."""
import json
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.utils import timezone

import library.services.engine as eng_module
from library.models import (
    HourRefillCause, HourRefillInstall, HourRefillPolicy, LogItem, PlayEvent, PlayEventSegment, Track,
)
from library.services import hour_refill_install as inst
from library.services import hour_refill_interrupted as interrupted
from library.services import hour_refill_projection as proj
from library.services import hour_refill_proposal as svc
from library.services import hour_refill_runner as runner_mod
from library.services.engine import PlaybackEngine
from library.tests.test_continuation_hour_orchestration import make_stand_in
from library.tests.test_hour_refill_proposal_2_27 import at
from library.tests.test_hour_refill_runner_2_27 import RunnerFixtures
from monitoring.models import SystemEvent

CAUSE = "interrupted_playback_recovery"


class FirstDeck(Exception):
    """Startup reached the first deck: recovery is complete."""


class RecoveryFixtures(RunnerFixtures):
    def setUp(self):
        self.build()
        self.state_path = Path(self.tmp.name) / "engine_state.json"
        for patcher in (patch.object(eng_module, "STATE_PATH", self.state_path),
                        patch.object(eng_module, "_close_old_connections"),
                        patch.object(eng_module.GLib, "unix_signal_add", return_value=1)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.policy()
        self.next_hour()
        self.row(self.track(75.0, self.psa), 0, played=True)
        self.long_song = self.track(1500.0)
        self.interrupted = self.row(self.long_song, 1, played=True)
        self.report = self.row(self.track(250.0, self.psa), 2, origin=LogItem.ORIGIN_OPERATOR_INSERTED)

    def policy(self, **fields):
        HourRefillPolicy.objects.all().delete()
        HourRefillPolicy(**{"enabled": True, "dry_run_only": False, "install_arming": "allow",
                            "capture_interrupted_playback": True, **fields}).save()

    def future(self, *seconds):
        """The rest of the hour. At 14:15 with 240 s left on the report, 2460 s would fill it exactly."""
        rows = [self.row(self.track(s), 3 + i) for i, s in enumerate(seconds)]
        Track.objects.update(ready2air=False)       # nothing but what a test adds may be chosen
        return rows

    def aired(self, item, seconds, *, state="active", reason=""):
        event = PlayEvent.objects.create(
            track=item.track, log_item_id_snapshot=item.id, started_at=item.played_at or timezone.now(),
            duration_played_seconds=seconds, duration_evidence_state="active" if state == "active" else state)
        self.segment(event, seconds, state=state, reason=reason)
        return event

    def segment(self, event, seconds, *, state="active", reason=""):
        return PlayEventSegment.objects.create(
            play_event=event, log_item_id_snapshot=event.log_item_id_snapshot, started_at=event.started_at,
            confirmed_duration_seconds=seconds, evidence_state=state, termination_reason=reason,
            ended_at=None if state == "active" else event.started_at + timedelta(seconds=seconds))

    def resume_file(self, item, position):
        self.state_path.write_text(json.dumps({
            "transport": "PLAYING", "timestamp": time.time() - 0.5, "engine_session_id": "before",
            "log_id": item.playlist_log_id, "decks": {}, "resume": {
                "version": eng_module.RESUME_STATE_VERSION, "session_id": "before", "actually_playing": True,
                "playlist_log_id": item.playlist_log_id, "log_item_id": item.id, "log_position": item.position,
                "track_id": item.track_id, "slot": "A", "deck_generation": 7, "saved_position": position}}))

    def start(self, now=None):
        """The real start(), stopped where it would create the first deck."""
        engine = make_stand_in()
        engine._engine_session_id = "after"
        for name in ("_build_main_pipeline", "_start_audio_gap_diagnostics", "_reconcile_active_message_playout"):
            setattr(engine, name, MagicMock())
        engine._resolve_audio_gap_diagnostics_enabled = MagicMock(return_value=False)
        engine._start_next_track = MagicMock(side_effect=FirstDeck)
        with patch.object(eng_module.timezone, "localtime", return_value=now or at(14, 15)):
            with self.assertRaises(FirstDeck):
                PlaybackEngine.start(engine)
        return engine

    def on_air(self):
        """The recovered engine, 10 s into the report."""
        return self.engine(cursor=3, deck_index=2, deck_position=10.0)

    def project(self):
        snapshot = proj.capture_playback_window(self.on_air(), now=at(14, 15))
        return proj.project_refill(snapshot, causes=svc.load_relevant_causes(snapshot),
                                   boundary=svc.resolve_boundary(snapshot))


class CaptureTests(RecoveryFixtures, TestCase):
    def assert_no_cause(self):
        self.assertFalse(HourRefillCause.objects.exists())

    def test_the_kogr_power_loss_records_one_complete_cause(self):
        event = self.aired(self.interrupted, 754.741)
        engine = self.start()
        self.assertIsNone(engine._resume_item)
        self.assertEqual(engine.log_items[engine._queue_cursor].id, self.report.id)     # recovery as before
        event.refresh_from_db()
        self.assertEqual((event.duration_evidence_state, event.ended_at), ("interrupted", None))
        cause = HourRefillCause.objects.get()
        self.assertEqual(
            (cause.source_key, cause.cause_type, cause.playlist_log_id_snapshot, cause.log_hour,
             cause.log_item_id_snapshot, cause.original_track_id_snapshot, cause.scheduled_category_code,
             cause.scheduled_category_kind_code, cause.original_effective_airtime_seconds,
             cause.observed_shortening_seconds, cause.failure_phase, cause.failure_reason,
             cause.failure_position_seconds),
            (f"{CAUSE}:li{self.interrupted.id}:pe{event.id}", CAUSE, self.log.id, 14, self.interrupted.id,
             self.long_song.id, "B_GOLD", "music", 1500.0, 745.259, "post_air", "process_interrupted", 754.741))

    def test_a_resumed_song_is_never_a_cause(self):
        event = self.aired(self.interrupted, 750.0)
        self.resume_file(self.interrupted, 750.0)
        self.assertEqual(self.start()._resume_item.id, self.interrupted.id)
        self.assert_no_cause()
        # It finishes, the next item airs, and a later orderly restart finds nothing either.
        self.state_path.unlink()
        self.segment(event, 750.0, state="complete", reason="eos")
        self.start()
        self.assert_no_cause()

    def test_an_orderly_restart_is_never_a_cause(self):
        self.aired(self.interrupted, 750.0, state="complete", reason="clean_shutdown")
        self.assertIsNone(self.start()._resume_item)
        self.assert_no_cause()

    def test_an_older_interruption_is_never_a_cause(self):
        self.policy(capture_interrupted_playback=False)
        self.aired(self.interrupted, 750.0)
        self.start()
        self.policy()
        LogItem.objects.filter(pk=self.report.pk).update(played_at=timezone.now())
        self.aired(self.report, 100.0, state="complete", reason="clean_shutdown")
        self.start()
        self.assert_no_cause()

    def test_recovery_into_another_hour_is_never_a_cause(self):
        self.aired(self.interrupted, 750.0)
        engine = self.start(at(15, 5))
        self.assertEqual(engine.current_log.hour, 15)
        self.assert_no_cause()
        self.assertEqual(self.start(at(14, 58)).current_log.hour, 14)      # the same record in its own hour is one
        self.assertEqual(HourRefillCause.objects.count(), 1)

    def test_repeated_recoveries_record_the_occurrence_once(self):
        self.aired(self.interrupted, 750.0)
        for _ in range(3):
            self.start()
        self.assertEqual(HourRefillCause.objects.count(), 1)

    def test_a_song_still_queued_is_not_abandoned(self):
        self.aired(self.interrupted, 750.0)
        LogItem.objects.filter(pk=self.interrupted.pk).update(played_at=None)
        engine = self.start()
        self.assertIn(self.interrupted.id, [i.id for i in engine.log_items[engine._queue_cursor:]])
        self.assert_no_cause()

    def test_only_a_scheduled_music_song_with_airtime_left_counts(self):
        self.aired(self.interrupted, 750.0)
        gold = dict(category=self.gold, origin=LogItem.ORIGIN_GENERATED_SCHEDULE, track=self.long_song)
        for change in (dict(category=self.psa), dict(category=None), dict(origin=LogItem.ORIGIN_OPERATOR_INSERTED),
                       dict(origin=LogItem.ORIGIN_LIVE_FILL), dict(track=self.track(900.0))):
            with self.subTest(change):
                LogItem.objects.filter(pk=self.interrupted.pk).update(**{**gold, **change})
                self.start()
                self.assert_no_cause()
        LogItem.objects.filter(pk=self.interrupted.pk).update(**gold)
        PlayEventSegment.objects.update(confirmed_duration_seconds=1500.0)
        PlayEvent.objects.update(duration_played_seconds=1500.0)
        self.start()
        self.assert_no_cause()

    def test_a_song_already_handed_over_is_not_the_interrupted_one(self):
        """Both decks were live at the crash: the newer start is the program."""
        self.aired(self.interrupted, 1400.0)
        LogItem.objects.filter(pk=self.report.pk).update(played_at=timezone.now())
        self.aired(LogItem.objects.get(pk=self.report.pk), 5.0)
        self.start()
        self.assert_no_cause()

    def test_off_records_nothing(self):
        self.aired(self.interrupted, 750.0)
        for off in (dict(capture_interrupted_playback=False), dict(enabled=False)):
            with self.subTest(off):
                self.policy(**off)
                self.start()
                self.assert_no_cause()
        HourRefillPolicy.objects.all().delete()
        self.start()
        self.assertFalse(HourRefillCause.objects.exists() or HourRefillPolicy.objects.exists())

    def test_a_new_policy_has_it_off(self):
        self.assertFalse(HourRefillPolicy().capture_interrupted_playback)

    def test_a_recording_failure_never_stops_recovery(self):
        def broken_sql(*args, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("SELECT no_such_column FROM library_track")

        self.aired(self.interrupted, 750.0)
        for name, broken in {
            "policy read": patch.object(HourRefillPolicy, "captures_interrupted_playback", side_effect=broken_sql),
            "preparation": patch.object(interrupted, "scheduled_occurrence", side_effect=ValueError("bad")),
            "insert": patch.object(HourRefillCause.objects, "create", side_effect=broken_sql),
            "insert and event": patch.multiple(interrupted, _prepare_interrupted_playback=MagicMock(side_effect=broken_sql),
                                               _emit_capture_failure=MagicMock(side_effect=RuntimeError("down"))),
            "call": patch.object(eng_module, "record_interrupted_playback", side_effect=RuntimeError("bad")),
        }.items():
            with self.subTest(name), broken:
                SystemEvent.objects.all().delete()
                engine = self.start()                         # reaches the first deck
                self.assertEqual(engine.log_items[engine._queue_cursor].id, self.report.id)
                self.assert_no_cause()
                reported = SystemEvent.objects.filter(title="Hour-refill cause capture failed").exists()
                self.assertEqual(reported, name in ("policy read", "preparation", "insert"))

    def test_the_database_requires_the_evidence(self):
        self.aired(self.interrupted, 750.0)
        self.start()
        values = HourRefillCause.objects.values().get()
        values.pop("id")
        for change in (dict(failure_position_seconds=None), dict(failure_reason=""), dict(failure_phase="pre_air"),
                       dict(original_track_id_snapshot=None)):
            with self.subTest(change), self.assertRaises(IntegrityError), transaction.atomic():
                HourRefillCause.objects.create(**{**values, "source_key": "x", **change})


class RefillTests(RecoveryFixtures, TestCase):
    def crash(self):
        self.aired(self.interrupted, 750.0)
        self.start()

    def test_only_an_actual_net_shortage_above_sixty_seconds_qualifies(self):
        self.crash()                         # 750 s of the song are lost in every case
        rows = self.future(1230.0, 1230.0)
        # Three transitions allow 0.25 s each.
        for last, net, outcome in ((1500.0, None, None), (1230.0, None, None), (1169.25, 60.0, "below_threshold"),
                                   (1169.15, 60.1, "eligible")):
            with self.subTest(net=net):
                track = self.track(last)
                LogItem.objects.filter(pk=rows[1].pk).update(track=track)
                result = self.project()
                if outcome is None:
                    self.assertFalse(result.eligible, result)
                else:
                    self.assertEqual((result.outcome, result.net_shortage_seconds, result.threshold_seconds,
                                      result.threshold_basis), (outcome, net, 60.0, "interrupted_playback_present"))

    def test_ordinary_live_fill_that_already_covers_it_leaves_nothing_to_do(self):
        self.crash()
        self.future(1000.0, 1160.0)
        self.assertTrue(self.project().eligible)
        for position in range(5, 10):
            self.row(self.track(60.0, self.psa), position, origin=LogItem.ORIGIN_LIVE_FILL)
        self.assertFalse(self.project().eligible)

    def refill_ready(self):
        self.crash()
        self.future(1000.0, 1060.0)          # 400 s short
        self.fillers = [self.track(200.0), self.track(190.0)]
        return self.make_runner(self.on_air(), now=at(14, 15))

    def test_the_recovered_hour_is_refilled_once(self):
        runner = self.refill_ready()
        runner.run_once()
        self.assertEqual(runner.last_outcome["status"], "installed", runner.last_outcome)
        install = HourRefillInstall.objects.get()
        self.assertEqual(install.cause_ids, [HourRefillCause.objects.get().id])
        self.assertEqual(set(install.track_ids), {t.id for t in self.fillers})
        self.start()                          # another crash before anything new airs
        again = self.make_runner(self.on_air(), now=at(14, 15))
        again.run_once()
        self.assertEqual((HourRefillInstall.objects.count(), HourRefillCause.objects.count()), (1, 1))

    def test_the_switch_refuses_a_recorded_cause(self):
        runner = self.refill_ready()
        self.policy(capture_interrupted_playback=False, capture_operator_eject=True)
        runner.run_once()
        self.assertEqual(runner.last_outcome["status"], "cause_type_disabled", runner.last_outcome)
        self.assertFalse(HourRefillInstall.objects.exists() or inst.install_permitted(cause_types=(CAUSE,)))
        self.policy()
        self.assertTrue(inst.install_permitted(cause_types=(CAUSE,)))
        self.assertTrue(runner_mod.read_policy_state().allows([CAUSE]))

    def test_mixed_with_an_eject_the_strict_threshold_and_both_switches_apply(self):
        self.crash()
        LogItem.objects.filter(playlist_log=self.log, position=0).delete()
        ejected = self.row(self.track(240.0), 0, played=True)
        self.eject_cause(ejected)
        rows = self.future(1000.0, 1415.0)   # 45 s: enough for an Eject alone
        result = self.project()
        self.assertEqual((result.outcome, result.threshold_seconds, len(result.qualified_causes)),
                         ("below_threshold", 60.0, 2))
        LogItem.objects.filter(pk=rows[1].pk).update(track=self.track(1060.0))
        Track.objects.update(ready2air=False)
        self.track(200.0), self.track(190.0)
        runner = self.make_runner(self.on_air(), now=at(14, 15))
        runner.run_once()                     # Eject switch still off
        self.assertEqual(runner.last_outcome["status"], "cause_type_disabled")
        self.policy(capture_operator_eject=True)
        runner = self.make_runner(self.on_air(), now=at(14, 15))
        runner.run_once()
        self.assertEqual(runner.last_outcome["status"], "installed", runner.last_outcome)

    def test_every_mix_keeps_at_least_sixty_seconds(self):
        def threshold(*kinds):
            return proj.threshold_for([SimpleNamespace(cause_type=kind) for kind in kinds])[0]
        for other in ("operator_eject", "start_next", "automatic_skip", "media_failure", "operator_swap",
                      "request_substitution"):
            self.assertEqual(threshold(CAUSE, other), 60.0, other)
        self.assertEqual(threshold("operator_eject", "start_next"), 30.0)       # unchanged

    def test_one_occurrence_counts_once(self):
        self.crash()
        self.eject_cause(self.interrupted, minute=1)
        self.future(1000.0, 1060.0)
        result = self.project()
        self.assertEqual(len(result.qualified_causes), 1)
        self.assertIn("duplicate_occurrence_cause", [reason for _key, reason in result.excluded_causes])
