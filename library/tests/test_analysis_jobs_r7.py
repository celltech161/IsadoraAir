"""R7: durable background analysis jobs (docs/ANALYSIS_JOBS.md).

Real audio is generated into per-test temporary directories, on both analysis backends. No station media,
database, wake file or service is touched."""
import contextlib
import json
import os
import subprocess
import threading
import time
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.db import connection
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone

from library.management.commands import analyze_tracks
from library.models import AnalysisConfig, Category, Track, TrackAnalysisJob
from library.services import analysis_jobs, analysis_worker, analyzer_admission, audio_identity, cue_markers, media_publication, \
    media_remediation, range_analysis, stereo_analysis, waveform_cache
from library.tests.test_waveform_integrity_package_b import _audio, _Base
from monitoring.models import SystemEvent

S = TrackAnalysisJob.State
NEXT = "next_start_seconds"


def _age(path, seconds=2 * analysis_jobs.QUIET_SECONDS):
    """As if the file had been in place for a while (the change time cannot be set, so the clock moves)."""
    return patch.object(analysis_jobs.time, "time_ns", return_value=time.time_ns() + seconds * 10**9)


class _Jobs(_Base):
    def setUp(self):
        super().setUp()
        self.wake = self.dir / "analysis.wake"
        self.enterContext(patch.object(analysis_jobs, "WAKE_PATH", self.wake))
        self.enterContext(override_settings(TRACK_ANALYSIS_BACKEND="d4p"))
        self.client = Client()
        self.client.force_login(self.user)

    def post(self, track, **body):
        return self.client.post(f"/api/tracks/{track.pk}/reanalyze/", data=json.dumps(body),
                                content_type="application/json")

    def status(self, track):
        return self.client.get(f"/api/tracks/{track.pk}/analysis/").json()

    def run_worker(self, **options):
        output = StringIO()
        call_command("analyze_tracks", stdout=output, **options)
        return output.getvalue()

    def job(self, track):
        return TrackAnalysisJob.objects.get(track_id=track.pk)

    def due_now(self, track):
        TrackAnalysisJob.objects.filter(track_id=track.pk).update(next_attempt_at=timezone.now())

    def analyses(self):
        """Counts real analyses (each one decodes)."""
        return patch.object(analyze_tracks, "analyze_one_track", wraps=analyze_tracks.analyze_one_track)

    @contextlib.contextmanager
    def failing(self, code, reason="injected"):
        """The analysis fails so; where that is about the contents, the look at the file finds nothing better."""
        with patch.object(stereo_analysis, "analyze", side_effect=stereo_analysis.AnalysisFailed(reason, code)), \
                patch.object(range_analysis, "after_refusal", return_value=range_analysis.Fallback(code, reason)):
            yield

    def events(self, title):
        return SystemEvent.objects.filter(title=title)


class LifecycleTests(_Jobs):
    def test_an_operator_request_from_pending_to_completed(self):
        track = self.track()
        answer = self.post(track)
        self.assertEqual((answer.status_code, answer.json()["analysis"]["state"]), (202, "pending"))
        self.assertEqual(self.status(track)["requested_by"], self.user.username)
        seen = []
        real = stereo_analysis.analyze

        def analyze(*args, **kwargs):
            seen.append(self.status(track))
            return real(*args, **kwargs)
        with patch.object(stereo_analysis, "analyze", side_effect=analyze):
            self.run_worker()
        self.assertEqual((seen[0]["state"], seen[0]["stage"], seen[0]["backend"]), ("running", "analyzing", "d4p"))
        done = self.status(track)
        self.assertEqual((done["state"], done["result"]["outcome"], done["backend"], done["attempts"]),
                         ("completed", "verified", "d4p", 1))
        self.assertGreaterEqual(done["elapsed_seconds"], 0)
        job = self.job(track)
        self.assertTrue(audio_identity.same_witness(job.source, audio_identity.stat_source(track.filepath)))
        self.assertEqual(job.configuration["next_start_db"], AnalysisConfig.load().next_start_threshold_db)
        with self.analyses() as again:
            self.assertIn("Found 0 tracks", self.run_worker())
        again.assert_not_called()

    def test_no_detected_next_start_is_a_result_not_an_endless_retry(self):
        track = self.track(analyzed=False)
        self.assertTrue(self.status(track)["never_analyzed"])
        with patch.object(analyze_tracks, "detect_next_start", return_value=None), self.analyses() as analyze:
            for _ in range(3):
                self.run_worker()
            analyze.assert_called_once()
        self.assertEqual((self.job(track).state, self.status(track)["result"]["no_next_start"]), (S.COMPLETED, True))
        self.assertIsNone(Track.objects.get(pk=track.pk).next_start_seconds)
        with self.analyses() as analyze:                             # other thresholds may find one
            Category.objects.filter(pk=self.category.pk).update(next_start_threshold_db_override=-20)
            self.run_worker()
            analyze.assert_called_once()
        self.assertIsNotNone(Track.objects.get(pk=track.pk).next_start_seconds)

    def test_a_cleared_next_start_is_calculated_again(self):
        track = self.track(analyzed=False)
        self.run_worker()
        with cue_markers._authorized():
            Track.objects.filter(pk=track.pk).update(next_start_seconds=None)
        self.run_worker()
        self.assertIsNotNone(Track.objects.get(pk=track.pk).next_start_seconds)

    def test_both_backends_and_the_category_override(self):
        with override_settings(TRACK_ANALYSIS_BACKEND="legacy"):
            track = self.track()
            self.post(track)
            self.run_worker()
            self.assertEqual((self.job(track).state, self.job(track).backend), (S.COMPLETED, "legacy"))
            Category.objects.filter(pk=self.category.pk).update(analysis_backend="d4p")
            self.post(track)
            self.run_worker()
            self.assertEqual((self.job(track).state, self.job(track).backend), (S.COMPLETED, "d4p"))

    def test_a_wav_is_converted_and_the_job_is_bound_to_the_flac(self):
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.media)))
        self.enterContext(patch.object(media_remediation, "loaded", return_value=""))
        track = self.track(name="tone.wav", analyzed=False)
        self.run_worker()
        track.refresh_from_db()
        self.assertTrue(track.filepath.endswith("tone.flac"))
        self.assertEqual((self.job(track).state, self.job(track).source["path"]), (S.COMPLETED, track.filepath))

    def test_a_killed_conversion_does_not_block_the_next_attempt(self):
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.media)))
        self.enterContext(patch.object(media_remediation, "loaded", return_value=""))
        track = self.track(name="tone.wav", analyzed=False)
        (self.media / f".analysis-{track.pk}.partial.flac").write_bytes(b"half a file")
        self.run_worker()
        self.assertEqual(self.job(track).state, S.COMPLETED)
        self.assertEqual([p.name for p in self.media.iterdir() if not p.name.startswith(".")], ["tone.flac"])
        blocked = self.track(name="other.wav", analyzed=False)
        (self.media / "other.flac").write_bytes(b"someone else's file")
        self.run_worker()
        self.assertEqual((self.job(blocked).state, self.job(blocked).error_code), (S.FAILED, "conversion_blocked"))
        self.assertEqual((self.media / "other.flac").read_bytes(), b"someone else's file")

    def test_a_long_run_hands_over_and_a_limit_is_honored(self):
        for index in range(3):
            self.track(name=f"{index}.flac", analyzed=False)
        self.assertIn("Analyzed: 1", self.run_worker(limit=1))
        with patch.object(analysis_worker, "MAX_RUN_SECONDS", -1):
            self.assertIn("Analyzed: 0", self.run_worker())
        self.assertTrue(self.wake.exists())                          # starts the next process
        self.assertIn("Analyzed: 2", self.run_worker())
        self.assertFalse(self.wake.exists())


class RetryTests(_Jobs):
    def test_a_damaged_file_fails_once_and_the_earlier_analysis_stays(self):
        track = self.track()
        self.post(track)
        self.run_worker()
        before, cache = self.full_row(track), self.cache(track).read_bytes()
        self.post(track)
        with self.failing("undecodable", "bad frame in /srv/private/a b.flac"), self.analyses() as analyze:
            for _ in range(3):
                self.run_worker()
            analyze.assert_called_once()
        status = self.status(track)
        self.assertEqual((status["state"], status["analysis_kept"], status["reason"]), ("failed", True, "bad frame in [path]"))
        self.assertIn("Reanalyze Track", status["what_to_do"])
        after = self.full_row(track)
        self.assertEqual({k: v for k, v in after.items() if k != "updated_at"},
                         {k: v for k, v in before.items() if k != "updated_at"})
        self.assertEqual(self.cache(track).read_bytes(), cache)

    def test_temporary_failures_are_spaced_and_bounded(self):
        for code, delays in (("time_limit", (60, 300, 900, 3600)), ("unreadable", (60,)),
                             ("source_changed", (0, 0, 0, 300, 300, 300))):
            with self.subTest(code=code):
                track = self.track(name=f"{code}.flac")
                self.post(track)
                seen = []
                with self.failing(code):
                    for _ in range(20):
                        claimed = analysis_jobs.claim()
                        if claimed is None:
                            break
                        self.assertEqual(claimed.track_id, track.pk)
                        analysis_worker._Worker(StringIO(), 0).one(claimed)
                        job = self.job(track)
                        if job.state == S.RETRY:
                            seen.append(round((job.next_attempt_at - job.finished_at).total_seconds()))
                        self.due_now(track)
                self.assertEqual((tuple(seen), job.state, job.attempts), (delays, S.FAILED, len(delays) + 1))

    def test_a_missing_file_is_found_again_when_it_returns(self):
        track = self.track()
        away = self.dir / "away.flac"
        os.rename(track.filepath, away)
        self.post(track)
        for _ in range(4):
            self.run_worker()
            self.due_now(track)
        self.assertEqual((self.job(track).state, self.job(track).error_code), (S.FAILED, "missing_file"))
        os.rename(away, track.filepath)
        self.assertIn("Found 0", self.run_worker())                  # still settling
        with _age(track.filepath):
            self.run_worker()
        self.assertEqual(self.job(track).state, S.COMPLETED)

    def test_an_unsettled_delivery_only_waits(self):
        track = self.track()
        self.post(track)
        with patch.object(media_publication, "blocked", return_value="not settled"):
            for _ in range(8):
                self.run_worker()
                self.due_now(track)
        self.assertEqual((self.job(track).state, self.job(track).attempts), (S.RETRY, 0))
        self.run_worker()
        self.assertEqual(self.job(track).state, S.COMPLETED)

    def test_a_failed_job_is_tried_again_for_a_new_file_new_settings_or_an_operator(self):
        track = self.track()
        self.post(track)

        def attempts():
            with self.failing("undecodable"), self.analyses() as analyze:
                self.run_worker()
            return analyze.call_count
        self.assertEqual((attempts(), attempts()), (1, 0))
        with _age(track.filepath):
            self.assertEqual(attempts(), 0)                          # time alone changes nothing
            _audio(Path(track.filepath), seconds=3.5)
            self.assertEqual((attempts(), attempts()), (1, 0))
        Category.objects.filter(pk=self.category.pk).update(analysis_backend="legacy")
        with self.analyses() as analyze:                             # the legacy decoder is not the failing one
            self.run_worker()
        self.assertEqual((analyze.call_count, self.job(track).state), (1, S.COMPLETED))
        self.assertEqual(self.job(track).origin, "change")

    def test_an_operator_retry_restores_the_allowance(self):
        track = self.track()
        self.post(track)
        with self.failing("time_limit"):
            for _ in range(5):
                self.run_worker()
                self.due_now(track)
            self.assertEqual((self.job(track).state, self.job(track).attempts), (S.FAILED, 5))
            self.post(track)
            job = self.job(track)
            self.assertEqual((job.state, job.attempts, job.failures, job.priority, job.requested_by),
                             (S.PENDING, 0, {}, analysis_jobs.OPERATOR, self.user))
            self.run_worker()
        self.assertEqual((self.job(track).state, self.job(track).attempts), (S.RETRY, 1))

    def test_an_interrupted_worker_is_recovered_and_cannot_stop_the_queue_for_ever(self):
        track = self.track()
        self.post(track)
        for expected in (S.PENDING, S.PENDING, S.FAILED):
            self.assertIsNotNone(analysis_jobs.claim())              # ... and the process is gone
            self.assertEqual(self.job(track).state, S.RUNNING)
            analysis_jobs.recover_interrupted()
            state = self.job(track).state
            self.assertEqual(state, S.RETRY if expected == S.PENDING else expected)
        self.post(track)
        analysis_jobs.claim()
        self.run_worker()                                            # the next process simply carries on
        self.assertEqual(self.job(track).state, S.COMPLETED)

    def test_a_worker_that_always_dies_early_ends_in_a_lasting_failure(self):
        """Killed right after the claim, then the next process's whole recovery, intake and sweep. The file has been
        in place for a while, so a missing or outdated binding would look like a changed file."""
        class Killed(BaseException):
            pass

        def die(worker, job):
            raise Killed
        for name, earlier in (("never.flac", None), ("replaced.flac", "analyzed"), ("failed.flac", "failed")):
            with self.subTest(earlier=earlier):
                track = self.track(name=name)
                if earlier:                                          # an older binding is on record
                    self.post(track)
                    with self.failing("undecodable") if earlier == "failed" else patch.object(
                            analysis_jobs, "QUIET_SECONDS", analysis_jobs.QUIET_SECONDS):
                        self.run_worker()
                    _audio(Path(track.filepath), seconds=3.5)
                self.post(track)
                with _age(track.filepath):
                    for _ in range(3):
                        with patch.object(analysis_worker._Worker, "one", die), self.assertRaises(Killed):
                            self.run_worker()
                    with self.analyses() as analyze:
                        for _ in range(3):
                            self.run_worker()
                    job = self.job(track)
                    self.assertEqual((job.state, job.error_code, job.attempts, analyze.call_count),
                                     (S.FAILED, "interrupted", 3, 0))
                    self.assertTrue(audio_identity.same_witness(job.source, audio_identity.stat_source(track.filepath)))
                    self.assertEqual(self.events("Track analysis failed").count(), 1)
                    SystemEvent.objects.all().delete()
                    _audio(Path(track.filepath), seconds=4.0)        # a really new file still gets its chance
                    self.run_worker()
                    self.assertEqual(self.job(track).state, S.COMPLETED)

    def test_an_unexpected_error_does_not_end_the_queue(self):
        first, second = self.track(name="a.flac"), self.track(name="b.flac")
        self.post(first), self.post(second)
        real = analyze_tracks.analyze_one_track

        def analyze(row, *args, **kwargs):
            if row[0] == first.pk:
                raise ValueError("odd")
            return real(row, *args, **kwargs)
        with patch.object(analyze_tracks, "analyze_one_track", side_effect=analyze):
            self.run_worker()
        self.assertEqual((self.job(first).state, self.job(second).state), (S.RETRY, S.COMPLETED))
        self.assertIn("ValueError", self.job(first).reason)

    def test_the_decoders_classify_their_own_failures(self):
        path = _audio(self.media / "x.flac")
        broken = self.media / "broken.flac"
        broken.write_bytes(b"not audio" * 100)
        with self.assertRaises(stereo_analysis.AnalysisFailed) as caught:
            stereo_analysis.analyze(broken, audio_identity.stat_source(broken), *self.CFG[:3])
        self.assertEqual(caught.exception.code, "unreadable")
        damaged = self.media / "damaged.flac"
        damaged.write_bytes(path.read_bytes()[:-2000])
        with self.assertRaises(stereo_analysis.AnalysisFailed) as caught:
            stereo_analysis.analyze(damaged, audio_identity.stat_source(damaged), *self.CFG[:3])
        self.assertEqual(caught.exception.code, "undecodable")
        with self.assertRaises(stereo_analysis.AnalysisFailed) as caught:
            stereo_analysis.analyze(path, audio_identity.stat_source(path), *self.CFG[:3], timeout=0)
        self.assertEqual(caught.exception.code, "time_limit")

        class Killed(subprocess.Popen):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.kill()
        with patch.object(stereo_analysis.subprocess, "Popen", Killed), \
                self.assertRaises(stereo_analysis.AnalysisFailed) as caught:
            stereo_analysis._decode(str(path), (os.open(path, os.O_RDONLY),), 4410, {"index": 0, "sample_rate": 44100},
                                    stereo_analysis._StereoWindows(*self.CFG[:3]), time.monotonic() + 30)
        self.assertEqual(caught.exception.code, "decoder_killed")


class QueueTests(_Jobs):
    def test_operators_first_then_new_tracks_then_bulk_each_oldest_first(self):
        order = []

        def analyze(row, *args, **kwargs):
            order.append(row[4])
            return analyze_tracks.AnalysisOutcome(False, reason="x", code="undecodable")
        made = {}
        for name in ("bulk1.flac", "bulk2.flac", "op1.flac", "op2.flac"):
            made[name] = self.track(name=name)
            with cue_markers._authorized():
                Track.objects.filter(pk=made[name].pk).update(next_start_seconds=2.0)
        self.client.post(f"/api/categories/{self.category.pk}/reset-analysis/")
        self.track(name="new1.flac", analyzed=False), self.track(name="new2.flac", analyzed=False)
        self.post(made["op1.flac"]), self.post(made["op2.flac"])
        late = []

        def analyze_with_arrival(row, *args, **kwargs):
            if row[4] == "bulk1.flac" and not late:                  # a click during bulk work goes next
                late.append(1)
                self.post(made["op1.flac"])
            return analyze(row)
        with patch.object(analyze_tracks, "analyze_one_track", side_effect=analyze_with_arrival):
            self.run_worker()
        self.assertEqual(order, ["op1.flac", "op2.flac", "new1.flac", "new2.flac", "bulk1.flac", "op1.flac", "bulk2.flac"])

    def test_a_category_request_does_not_take_over_a_waiting_operator_request(self):
        track = self.track()
        self.post(track, override=["cue_in_seconds"], confirm=True)
        cue_markers.request_analysis(Track.objects.filter(pk=track.pk))
        analysis_jobs.intake()
        job = self.job(track)
        self.assertEqual((job.origin, job.priority, job.override), ("operator", 0, ["cue_in_seconds"]))

    def test_the_request_column_still_works_for_a_producer_that_knows_no_jobs(self):
        track = self.track()
        Track.objects.filter(pk=track.pk).update(analysis_requested_at=timezone.now())
        self.assertEqual(self.status(track)["state"], "pending")
        self.run_worker()
        track.refresh_from_db()
        self.assertEqual((track.analysis_requested_at, self.job(track).state), (None, S.COMPLETED))

    def test_a_synchronous_analysis_settles_a_waiting_request_without_another_decode(self):
        track = self.track()
        cue_markers.request_analysis(Track.objects.filter(pk=track.pk))
        analysis_jobs.intake()
        self.reanalyze_now(track)
        with self.analyses() as analyze:
            self.assertIn("already up to date: 1", self.run_worker())
        analyze.assert_not_called()
        self.post(track)                                             # an operator always gets a real one
        with self.analyses() as analyze:
            self.run_worker()
        analyze.assert_called_once()

    def reanalyze_now(self, track):
        track = Track.objects.select_related("category").get(pk=track.pk)
        values = analysis_jobs.analysis_values(AnalysisConfig.load(), track.category)
        row = (track.pk, track.filepath, track.filename, track.duration_seconds, track.title, "A", [])
        self.assertTrue(analyze_tracks.analyze_one_track(row, values, self.waves, True))

    def analyze_with(self, track, **thresholds):
        """A synchronous analysis with its own settings (one that began before they were changed, for instance)."""
        track = Track.objects.select_related("category").get(pk=track.pk)
        values = analyze_tracks.apply_category_thresholds(
            analysis_jobs.analysis_values(AnalysisConfig.load(), None), thresholds.get("next_start"),
            thresholds.get("cue_in"))
        row = (track.pk, track.filepath, track.filename, track.duration_seconds, track.title, "A", [])
        self.assertTrue(analyze_tracks.analyze_one_track(row, values, self.waves, True))

    def test_a_synchronous_analysis_with_other_thresholds_does_not_settle_the_request(self):
        for name, field, level, marker in (("n.flac", "next_start", -7.5, NEXT), ("c.flac", "cue_in", 0, "cue_in_seconds")):
            with self.subTest(marker=marker):
                Category.objects.filter(pk=self.category.pk).update(
                    next_start_threshold_db_override=None, cue_in_threshold_db_override=None)
                wanted = self.track(name="wanted-" + name, analyzed=False)
                Category.objects.filter(pk=self.category.pk).update(**{f"{field}_threshold_db_override": level})
                self.post(wanted)
                self.run_worker()
                expected = getattr(Track.objects.get(pk=wanted.pk), marker)
                track = self.track(name=name, analyzed=False)
                cue_markers.request_analysis(Track.objects.filter(pk=track.pk))
                analysis_jobs.intake()
                self.analyze_with(track)                             # the thresholds the category had before
                self.assertNotEqual(getattr(Track.objects.get(pk=track.pk), marker), expected)
                with self.analyses() as analyze:
                    self.run_worker()
                self.assertEqual((analyze.call_count, getattr(Track.objects.get(pk=track.pk), marker)), (1, expected))

    def test_what_settles_a_request_is_that_nothing_would_be_written(self):
        """Unprotected values from the same thresholds settle it; so does an operator's own locked value."""
        for lock in (False, True):
            with self.subTest(lock=lock):
                track = self.track(name=f"{lock}.flac", analyzed=False)
                cue_markers.request_analysis(Track.objects.filter(pk=track.pk))
                analysis_jobs.intake()
                self.reanalyze_now(track)
                if lock:
                    current = Track.objects.get(pk=track.pk)
                    self.assertTrue(cue_markers.operator_edit(
                        track.pk, expected_revision=current.cue_marker_revision, user=self.user, values={NEXT: 1.9}).ok)
                with self.analyses() as analyze:
                    self.assertIn("already up to date: 1", self.run_worker())
                analyze.assert_not_called()

    def test_a_worker_from_an_older_attempt_records_nothing(self):
        track = self.track()
        self.post(track)
        stale = analysis_jobs.claim()
        analysis_jobs.recover_interrupted()
        self.due_now(track)
        current = analysis_jobs.claim()
        analysis_jobs.finish_success(stale, source=None, config={"backend": "d4p"}, result={"outcome": "verified"})
        analysis_jobs.finish_failure(stale, "undecodable", "old", source=None, config={"backend": "d4p"})
        job = self.job(track)
        self.assertEqual((job.state, job.attempt_token), (S.RUNNING, current.attempt_token))

    def test_media_replaced_during_the_analysis_is_analyzed_instead(self):
        track = self.track()
        self.post(track)
        real, calls = stereo_analysis.analyze, []

        def analyze(*args, **kwargs):
            result = real(*args, **kwargs)
            calls.append(1)
            if len(calls) == 1:
                os.replace(_audio(self.dir / "new.flac", seconds=4.0), track.filepath)
            return result
        with patch.object(stereo_analysis, "analyze", side_effect=analyze):
            self.run_worker()
        track.refresh_from_db()
        self.assertEqual((len(calls), self.job(track).state), (2, S.COMPLETED))
        self.assertAlmostEqual(track.duration_seconds, 4.0, delta=0.1)
        self.assertTrue(waveform_cache.validate(track).trusted)

    def test_orphans_of_a_service_that_does_not_know_the_table_are_removed(self):
        track = self.track()
        self.post(track)
        with connection.cursor() as cursor:                          # as an older process deletes a Track
            cursor.execute("DELETE FROM library_track WHERE id = %s", [track.pk])
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")          # no constraint objects
        self.assertEqual(TrackAnalysisJob.objects.count(), 1)
        self.run_worker()
        self.assertEqual(TrackAnalysisJob.objects.count(), 0)
        other = self.track(name="b.flac")
        self.post(other)
        other.delete()
        self.assertEqual(TrackAnalysisJob.objects.count(), 0)

    def test_a_track_deleted_during_its_analysis(self):
        track = self.track()
        self.post(track)

        def analyze(*args, **kwargs):
            Track.objects.get(pk=track.pk).delete()
            raise stereo_analysis.AnalysisFailed("gone", "source_changed")
        with patch.object(stereo_analysis, "analyze", side_effect=analyze):
            self.run_worker()
        self.assertEqual(TrackAnalysisJob.objects.count(), 0)

    def test_an_update_whose_migration_has_not_run_yet(self):
        with patch.object(connection.introspection, "table_names", return_value=[]):
            self.assertIn("not available yet", self.run_worker())


class WakeTests(_Jobs):
    def test_every_request_wakes_the_worker_after_its_commit_only(self):
        track = self.track()
        for ask in (lambda: self.post(track), lambda: cue_markers.request_analysis(Track.objects.filter(pk=track.pk)),
                    lambda: self.client.post(f"/api/categories/{self.category.pk}/reset-analysis/")):
            with self.captureOnCommitCallbacks() as callbacks:
                ask()
            self.assertFalse(self.wake.exists())
            for callback in callbacks:
                callback()
            self.assertTrue(self.wake.exists())
            self.run_worker()
            self.assertFalse(self.wake.exists())

    def test_a_request_is_kept_when_the_wake_file_cannot_be_written(self):
        track = self.track()
        with patch.object(analysis_jobs, "WAKE_PATH", self.dir / "nowhere" / "x"), \
                self.assertLogs(analysis_jobs.logger, "WARNING"), self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.post(track).status_code, 202)
        self.run_worker()                                            # the timer
        self.assertEqual(self.job(track).state, S.COMPLETED)

    def test_a_request_after_the_last_look_leaves_the_file_for_the_watcher(self):
        track = self.track()
        real = analysis_jobs.claim

        def claim():
            job = real()
            if job is None:
                self.post(track)
                analysis_jobs._touch()                               # committed just now, too late for this look
            return job
        with patch.object(analysis_jobs, "claim", side_effect=claim):
            self.run_worker()
        self.assertEqual((self.job(track).state, self.wake.exists()), (S.PENDING, True))

    def test_the_units(self):
        deploy = Path(__file__).resolve().parents[2] / "deploy"
        watcher = (deploy / "isadoraair-analyze.path").read_text()
        self.assertIn("\nPathExists=/run/isadoraair/analysis.wake\n", watcher)
        self.assertNotIn("\nPathChanged", watcher)
        self.assertIn("OnUnitActiveSec=1min", (deploy / "isadoraair-analyze.timer").read_text())
        # In a drop-in: the protected updater refuses a changed template of a service that its policy does not name.
        drop_in = "isadoraair-analyze.service.d/10-watcher.conf"
        settings = [line for line in (deploy / drop_in).read_text().splitlines() if line and not line.startswith("#")]
        self.assertEqual(settings, ["[Unit]", "StartLimitIntervalSec=0", "[Service]",
                                    "ExecStartPre=-/usr/bin/rm -f /run/isadoraair/analysis.wake"])
        self.assertIn(f'install_rendered "$REPO_ROOT/deploy/{drop_in}"',
                      (deploy / "restore/90-system-config.sh").read_text())       # a restore never has one without the other


class MarkerTests(_Jobs):
    def edit(self, track, **values):
        current = Track.objects.get(pk=track.pk)
        result = cue_markers.operator_edit(track.pk, expected_revision=current.cue_marker_revision, user=self.user,
                                           values=values)
        self.assertTrue(result.ok, result.error or result.conflict)

    def test_locked_markers_are_kept_unless_the_confirmed_override_still_applies(self):
        track = self.track()
        self.edit(track, next_start_seconds=2.2)
        self.post(track)
        self.run_worker()
        self.assertEqual(self.job(track).result["cue_markers"]["preserved"][NEXT], "locked")
        self.assertEqual(self.post(track, override=[NEXT]).status_code, 400)
        self.assertEqual(self.post(track, override=["hook_in_seconds"], confirm=True).status_code, 400)
        self.post(track, override=[NEXT], confirm=True)
        self.edit(track, next_start_seconds=1.9)                     # edited before the job runs
        self.run_worker()
        self.assertEqual(Track.objects.get(pk=track.pk).next_start_seconds, 1.9)
        self.assertIn("changed after this was requested", self.job(track).result["note"])
        self.post(track, override=[NEXT], confirm=True)
        self.run_worker()
        self.assertEqual(self.job(track).result["cue_markers"]["overridden"], [NEXT])
        self.assertAlmostEqual(Track.objects.get(pk=track.pk).next_start_seconds, 2.5, delta=0.1)

    def test_an_edit_between_the_workers_look_and_the_analysis_ends_the_override(self):
        track = self.track()
        self.edit(track, next_start_seconds=2.2)
        self.post(track, override=[NEXT], confirm=True)
        real = analyze_tracks.analyze_one_track

        def analyze(*args, **kwargs):
            self.edit(track, next_start_seconds=1.9)                 # before the analysis reads the revision
            return real(*args, **kwargs)
        with patch.object(analyze_tracks, "analyze_one_track", side_effect=analyze):
            self.run_worker()
        self.assertEqual(Track.objects.get(pk=track.pk).next_start_seconds, 1.9)
        job = self.job(track)
        self.assertEqual((job.state, job.result["outcome"]), (S.COMPLETED, "verified"))
        self.assertIn("changed after this was requested", job.result["note"])
        self.assertEqual(job.result["cue_markers"]["preserved"][NEXT], "locked")

    def test_an_edit_during_the_analysis_wins(self):
        track = self.track()
        self.post(track)
        real = stereo_analysis.analyze

        def analyze(*args, **kwargs):
            result = real(*args, **kwargs)
            self.edit(track, next_start_seconds=1.5)
            return result
        with patch.object(stereo_analysis, "analyze", side_effect=analyze):
            self.run_worker()
        self.assertEqual(Track.objects.get(pk=track.pk).next_start_seconds, 1.5)
        self.assertIn("stale", self.job(track).result["cue_markers"]["conflict"])


class MonitoringTests(_Jobs):
    def test_one_warning_per_failure_one_recovery_and_nothing_for_retries(self):
        track = self.track()

        def age_events():                                            # beyond Recent Events' own coalescing
            SystemEvent.objects.update(created_at=timezone.now() - timedelta(hours=1))
        with self.failing("time_limit"), patch("monitoring.services.notify.maybe_notify") as notify:
            self.post(track)
            for attempt in range(5):
                self.assertEqual(self.events("Track analysis failed").count(), 0)
                self.run_worker()
                self.due_now(track)
            age_events()
            self.post(track)                                         # the same failure, tried again by an operator
            for _ in range(5):
                self.run_worker()
                self.due_now(track)
        notify.assert_not_called()
        event = self.events("Track analysis failed").get()
        self.assertEqual((event.level, event.repeat_count), ("warning", 1))
        self.assertTrue(event.detail["what_to_do"])
        self.post(track)
        self.run_worker()
        self.assertEqual(self.events("Track analysis recovered").get().level, "info")
        self.post(track)
        self.run_worker()
        self.assertEqual(self.events("Track analysis recovered").count(), 1)
        with self.failing("undecodable"):
            self.post(track)
            self.run_worker()
        self.assertEqual(self.events("Track analysis failed").count(), 2)      # a new episode

    def test_many_failures_in_one_run_are_summarized(self):
        with patch.object(analysis_worker, "MAX_SINGLE_REPORTS", 2), self.failing("undecodable"):
            for index in range(5):
                self.track(name=f"{index}.flac", analyzed=False)
            self.run_worker()
            self.run_worker()
        self.assertEqual(self.events("Track analysis failed").count(), 2)
        self.assertEqual(self.events("More Tracks could not be analyzed").get().detail["count"], 3)


class MixedVersionTests(_Jobs):
    """Services an update does not restart load the new analyze_tracks beside older library modules."""

    def test_the_analyzer_file_imports_nothing_newer_than_r0171(self):
        import ast
        tree = ast.parse(Path(analyze_tracks.__file__).read_text())
        names = {alias.name for node in tree.body if isinstance(node, ast.ImportFrom)
                 and node.module.startswith(("library", "monitoring")) for alias in node.names}
        self.assertEqual(names, {
            "AnalysisConfig", "Track", "analysis_backend", "audio_identity", "cue_markers", "media_publication",
            "stereo_analysis", "waveform_cache", "extract_credited_artists", "merge_related_artists", "emit_event",
            "existing_artist_names_casefolded"})
        lazy = [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                and any(alias.name in ("analysis_worker", "analysis_jobs", "TrackAnalysisJob") for alias in node.names)]
        self.assertEqual(len(lazy), 1)                               # the command's own worker only

    def test_an_older_exception_without_a_code_is_still_a_result(self):
        track = self.track()
        old = stereo_analysis.AnalysisFailed("old style")
        del old.code
        row = (track.pk, track.filepath, track.filename, 3.0, track.title, "A", [])
        with patch.object(stereo_analysis, "analyze", side_effect=old):
            outcome = analyze_tracks.analyze_one_track(row, self.CFG, self.waves, True)
        self.assertEqual((bool(outcome), outcome.reason), (False, "old style"))


class AccessTests(_Jobs):
    def test_only_library_managers_may_ask(self):
        track = self.track()
        viewer = User.objects.create_user("viewer", password="x")
        viewer.groups.add(Group.objects.get_or_create(name="remote_dj")[0])
        self.client.force_login(viewer)
        self.assertEqual(self.post(track).status_code, 403)
        self.assertFalse(TrackAnalysisJob.objects.exists())
        self.client.logout()
        self.assertIn(self.client.get(f"/api/tracks/{track.pk}/analysis/").status_code, (302, 401, 403))

    def test_the_status_is_cheap_and_reads_no_audio(self):
        track = self.track()
        self.post(track)
        with patch.object(subprocess, "run", side_effect=AssertionError), self.assertNumQueries(2):
            analysis_jobs.status(Track.objects.get(pk=track.pk))


class ConcurrencyTests(TransactionTestCase):
    """Two real database connections."""

    def other(self, work):
        failure = []

        def body():
            try:
                work()
            except BaseException as exc:
                failure.append(exc)
            finally:
                connection.close()
        thread = threading.Thread(target=body)
        thread.start()
        thread.join(30)
        self.assertEqual(failure, [])

    def test_one_worker_and_one_claim(self):
        from library.models import Artist
        artist = Artist.objects.create(name="Concurrency")
        track = Track.objects.create(filepath="/nonexistent/a.flac", filename="a.flac", title="A", artist=artist)
        TrackAnalysisJob.objects.create(track=track, origin="operator", requested_at=timezone.now())
        output, claims = StringIO(), []
        with patch.object(analysis_jobs, "WAKE_PATH", Path("/nonexistent/wake")), analyzer_admission.admitted():
            self.other(lambda: call_command("analyze_tracks", stdout=output))
        self.assertIn("Another analysis worker is running", output.getvalue())
        self.other(lambda: claims.append(analysis_jobs.claim()))
        claims.append(analysis_jobs.claim())
        self.assertEqual([bool(claim) for claim in claims], [True, False])
