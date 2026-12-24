"""Media integrity checks from Track Detail and after a failed analysis (docs/MEDIA_INTEGRITY.md).

Real audio is generated into per-test temporary directories; no station media, database or service is touched."""
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.db import connection
from django.utils import timezone

from library.models import Category, Track, TrackAnalysisJob, TrackIntegrityCheck
from library.services import analysis_jobs, cue_markers, integrity_checks, media_integrity
from library.tests.test_analysis_jobs_r7 import _Jobs

S = TrackIntegrityCheck.State


class _Checks(_Jobs):
    def ask(self, track):
        return self.client.post(f"/api/tracks/{track.pk}/check-integrity/")

    def integrity(self, track):
        return self.status(track)["integrity"]

    def inspections(self):
        return patch.object(media_integrity, "inspect", wraps=media_integrity.inspect)

    def damage(self, track):
        """Cut the file, as an interrupted copy does."""
        path = Path(track.filepath)
        whole = path.read_bytes()
        path.write_bytes(whole[:len(whole) * 2 // 3])
        return whole


class AutomaticTests(_Checks):
    def test_a_damaged_file_is_explained_once_without_changing_anything(self):
        track = self.track()
        self.post(track)
        self.run_worker()
        with self.inspections() as inspect:                      # a healthy file is never inspected
            self.assertEqual(self.integrity(track), {"state": "none"})
            whole = self.damage(track)
            cut = Path(track.filepath).read_bytes()
            before = self.full_row(track)
            self.post(track)
            self.run_worker()
            status = self.status(track)
            self.assertEqual(status["state"], "failed")
            self.assertIn("File Info", status["what_to_do"])
            self.assertNotIn("check_media_integrity", status["what_to_do"])
            check = status["integrity"]
            self.assertEqual((check["state"], check["automatic"], check["problem"], check["file_unchanged"]),
                             ("done", True, "", True))
            self.assertEqual([(a["label"], a["tone"]) for a in check["answers"]], [
                ("Audio completeness", "error"), ("Strict decoding", "warn"), ("Verification method", "warn")])
            self.assertTrue(check["notes"])
            for _ in range(2):                                   # the same file is not looked at again
                cue_markers.request_analysis(Track.objects.filter(pk=track.pk))
                self.run_worker()
                self.assertEqual(self.status(track)["state"], "failed")
            inspect.assert_called_once()
            self.post(track)                                     # unless an operator asks for another attempt
            self.run_worker()
            self.assertEqual((self.status(track)["state"], inspect.call_count), ("failed", 2))
        self.assertEqual(Path(track.filepath).read_bytes(), cut)
        after = self.full_row(track)
        self.assertEqual({k: v for k, v in after.items() if k != "updated_at"},
                         {k: v for k, v in before.items() if k != "updated_at"})
        Path(track.filepath).write_bytes(whole)                  # repaired: analyzed, and the old answer says so
        self.post(track)
        self.run_worker()
        status = self.status(track)
        self.assertEqual((status["state"], status["integrity"]["file_unchanged"]), ("completed", False))

    def test_only_a_final_failure_of_the_file_itself_is_looked_into(self):
        for code in ("time_limit", "missing_file", "conversion_blocked", "marker_refused"):
            track = self.track(name=f"{code}.flac")
            self.post(track)
            with self.failing(code):
                self.run_worker()
            self.assertFalse(TrackIntegrityCheck.objects.exists(), code)
        track = self.track(name="ambiguous.flac")
        self.post(track)
        with self.failing("unreadable"):
            self.run_worker()
            self.assertFalse(TrackIntegrityCheck.objects.exists())          # it will be tried again
            self.due_now(track)
            self.run_worker()
        self.assertEqual({a["tone"] for a in self.integrity(track)["answers"]}, {"ok"})


class OperatorTests(_Checks):
    def test_an_operator_may_check_any_track_and_the_page_names_no_path(self):
        track = self.track()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.ask(track)
        self.assertEqual((response.status_code, response.json()["integrity"]["state"]), (202, "pending"))
        self.assertTrue(self.wake.exists())
        with self.analyses() as analyze:
            self.run_worker()
        self.assertEqual(TrackIntegrityCheck.objects.get().requested_by, self.user)
        check = self.integrity(track)
        self.assertEqual(({a["tone"] for a in check["answers"]}, check["automatic"]), ({"ok"}, False))
        self.assertLessEqual(analyze.call_count, 1)              # only the Track's own first analysis
        self.assertNotIn(str(self.dir), json.dumps(check))
        os.unlink(track.filepath)
        self.ask(track)
        self.run_worker()
        check = self.integrity(track)
        self.assertEqual((check["problem"], check["answers"]),
                         ("The file could not be checked: cannot be opened: No such file or directory.", []))

    def test_the_order_and_repeated_clicks(self):
        first, bulk, other = (self.track(name=f"{n}.flac") for n in "abc")
        for track in (first, bulk, other):
            self.post(track)
        self.run_worker()
        order = []
        self.post(first)
        analysis_jobs.cue_markers.request_analysis(Track.objects.filter(pk=bulk.pk))
        self.ask(other)
        self.ask(other)
        integrity_checks._ask(bulk.pk, priority=integrity_checks.AUTOMATIC, automatic=True)
        real_analyze, real_inspect = analysis_jobs.claim, media_integrity.inspect

        def claim():
            job = real_analyze()
            if job:
                order.append(("analysis", job.track_id))
            return job

        def inspect(path, **kwargs):
            order.append(("check", Track.objects.get(filepath=path).pk))
            return real_inspect(path, **kwargs)
        with patch.object(analysis_jobs, "claim", side_effect=claim), \
                patch.object(media_integrity, "inspect", side_effect=inspect):
            self.run_worker()
        self.assertEqual(order, [("analysis", first.pk), ("check", other.pk), ("analysis", bulk.pk), ("check", bulk.pk)])

    def test_only_library_managers_may_ask(self):
        track = self.track()
        viewer = User.objects.create_user("viewer", password="x")
        viewer.groups.add(Group.objects.get_or_create(name="remote_dj")[0])
        self.client.force_login(viewer)
        self.assertEqual(self.ask(track).status_code, 403)
        self.assertFalse(TrackIntegrityCheck.objects.exists())

    def test_the_status_is_cheap(self):
        track = self.track()
        self.ask(track)
        self.run_worker()
        with patch.object(subprocess, "run", side_effect=AssertionError), self.assertNumQueries(1):
            integrity_checks.status(track)


class WorkerTests(_Checks):
    def test_an_interrupted_check_is_tried_once_more_and_then_reported(self):
        track = self.track()
        self.post(track)
        self.run_worker()
        self.ask(track)
        with patch.object(media_integrity, "inspect", side_effect=SystemExit):
            for expected in (1, 2):
                with self.assertRaises(SystemExit):
                    self.run_worker()
                row = TrackIntegrityCheck.objects.get()
                self.assertEqual((row.state, row.attempts), (S.RUNNING, expected))
        with self.inspections() as inspect:
            self.run_worker()
            inspect.assert_not_called()
        self.assertIn("could not be checked: the analyzer stopped", self.integrity(track)["problem"])
        self.ask(track)                                          # a new request has a new allowance
        self.run_worker()
        self.assertEqual(self.integrity(track)["problem"], "")

    def test_deleted_tracks_leave_nothing_behind(self):
        track = self.track()
        self.ask(track)
        with connection.cursor() as cursor:                      # as a service that does not know this table deletes
            cursor.execute("DELETE FROM library_track WHERE id = %s", [track.pk])
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        self.assertEqual(TrackIntegrityCheck.objects.count(), 1)
        self.run_worker()
        self.assertEqual(TrackIntegrityCheck.objects.count(), 0)
        other = self.track(name="b.flac")
        self.ask(other)
        other.delete()
        self.assertEqual(TrackIntegrityCheck.objects.count(), 0)

    def test_code_that_is_newer_than_the_tables_waits(self):
        with patch.object(connection.introspection, "table_names", return_value=[TrackAnalysisJob._meta.db_table]):
            self.assertIn("not available yet", self.run_worker())

    def test_every_finding_and_answer_has_words(self):
        self.assertEqual(set(integrity_checks._FINDINGS), set(media_integrity.FINDINGS))
        base = {"status": "inspected", "findings": [], "only_last_frame": False, "repairable": False}

        def shown(**report):
            problem, answers, notes = integrity_checks.describe({**base, **report})
            self.assertEqual((problem, [a["label"] for a in answers]),
                             ("", ["Audio completeness", "Strict decoding", "Verification method"]))
            return [a["text"].split(":")[0].split(".")[0] for a in answers], notes
        whole, alone = "The whole file was decoded and its audio identified", \
            "The audio alone was decoded and identified, without the data around it"
        # Each answer stands for itself, in every combination the service can give.
        for completeness, words in (("complete", "Complete"), ("no_loss_found", "No loss found"), ("unproven", "Not proven"),
                                    ("incomplete_or_damaged", "Damaged or cut short"),
                                    ("not_assessed", "Not assessed for this format")):
            for strict, method, expected in ((True, "strict_file", ["Passed", whole]),
                                             (False, "strict_audio_range", ["Refused", alone]), (False, "none", ["Refused", "None"])):
                self.assertEqual(shown(completeness=completeness, strict=strict, method=method), ([words, *expected], []))
        self.assertEqual(shown(completeness="incomplete_or_damaged", strict=True, method="strict_file", only_last_frame=True,
                               repairable=True, findings=[
                                   {"code": "partial_final_frame", "area": "audio", "detail": "has 9 of 417 bytes"}]),
                         (["The last audio frame is incomplete", "Passed", whole],
                          ["The last audio frame is incomplete. (has 9 of 417 bytes)",
                           "A lossless repair is possible for this file."]))

    def test_an_intact_range_in_a_refused_file_is_three_separate_answers(self):
        """Real files from the integrity corpus: refused as a whole although the audio is intact, and accepted although cut."""
        from library.tests import media_integrity_fixtures as fixtures
        folder = self.dir / "corpus"
        folder.mkdir()
        fixtures.build(folder)
        seen = set()
        for path in sorted(p for p in folder.iterdir() if p.is_file()):
            report = media_integrity.inspect(path)
            if report.status != "inspected":
                continue
            _, answers, _ = integrity_checks.describe(json.loads(json.dumps(integrity_checks._kept(report))))
            self.assertEqual(answers[1]["text"].startswith("Passed"), report.strict["verified"], path.name)
            self.assertEqual(answers[2]["text"], integrity_checks._VERIFICATION[report.method][0], path.name)
            seen.add((report.completeness, report.strict["verified"], report.method))
        self.assertIn(("complete", False, "strict_audio_range"), seen)
        self.assertIn(("incomplete_or_damaged", True, "strict_file"), seen)


class CategoryButtonTests(_Checks):
    def test_the_page_offers_the_reset_and_it_changes_no_other_category(self):
        page = self.client.get("/categories/").content.decode()
        self.assertIn("Reanalyze All Tracks", page)
        self.assertIn("/reset-analysis/`", page)
        track = self.track()
        other = Category.objects.create(code="Other", name="Other", kind=self.category.kind)
        elsewhere = self.track(name="b.flac")
        Track.objects.filter(pk=elsewhere.pk).update(category=other, analysis_requested_at=None)
        Track.objects.filter(pk=track.pk).update(analysis_requested_at=None)
        data = self.client.post(f"/api/categories/{self.category.pk}/reset-analysis/").json()
        self.assertEqual((data["queued"], "background" in data["message"]), (1, True))
        self.assertIsNone(Track.objects.get(pk=elsewhere.pk).analysis_requested_at)
        self.assertLess(Track.objects.get(pk=track.pk).analysis_requested_at, timezone.now())
