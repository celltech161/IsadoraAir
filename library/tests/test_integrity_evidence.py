"""The integrity evidence of the Library and its census (docs/INTEGRITY_EVIDENCE.md). Real audio is generated into per-test temporary directories; no station media, database or service is touched."""
import json
import os
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import Client, override_settings
from django.utils import timezone

from library.models import IntegrityCensus, MediaReview, Track, TrackAnalysisJob, TrackIntegrityCheck
from library.services import (analysis_jobs, analyzer_admission, audio_identity, hidden_track_detection, integrity_census as census,
                              integrity_checks, integrity_evidence as evidence, library_reconciliation as reconciliation,
                              media_integrity, media_review, native_flac)
from library.tests import media_integrity_fixtures
from library.tests.test_integrity_checks import _Checks
from library.tests.test_native_flac import edit

LIST, CENSUS = "/api/tracks/integrity-evidence/", "/api/tracks/integrity-census/"


class _Evidence(_Checks):
    def setUp(self):
        super().setUp()
        self.reports = self.dir / "reports"
        self.reports.mkdir()
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.media), REPORTS_ROOT=str(self.reports)))
        self.enterContext(patch.object(reconciliation, "FRESH_SECONDS", 0))
        self.enterContext(patch.object(census, "REST_SECONDS", 0))
        self.enterContext(patch.object(analysis_jobs, "sweep"))      # the Tracks here never had an analysis; not the subject
        evidence._CACHE.clear()

    def scan(self, **options):
        report = reconciliation.run_scan(**options)
        self.assertEqual(report["errors"], [])
        return report["integrity"]

    def rows(self, **filters):
        response = self.client.get(LIST, filters)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def codes(self, track, **filters):
        return next(set(row["conditions"]) for row in self.rows(**filters)["tracks"] if row["id"] == track.pk)

    def post_census(self, status=202, **body):
        response = self.client.post(CENSUS, json.dumps(body), content_type="application/json")
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    @contextmanager
    def no_audio_read(self):
        """Neither a decoder nor any other program is started, and no media file is opened."""
        real = os.open

        def guarded(path, *args, **kwargs):
            if str(path).startswith(str(self.media)) and not Path(path).is_dir():
                raise AssertionError(f"{path} was opened")
            return real(path, *args, **kwargs)
        with patch("subprocess.Popen", side_effect=AssertionError("a program was started")), patch.object(os, "open", guarded):
            yield

    def everything(self):
        """Media, waveforms and all rows a census or a scan must leave alone."""
        files = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for folder in (self.media, self.waves) for p in folder.rglob("*")
                 if p.is_file() and not any(part.startswith(".") for part in p.relative_to(folder).parts)}   # the analyzer's locks
        return files, list(Track.objects.order_by("pk").values()), list(MediaReview.objects.values())


class ScanTests(_Evidence):
    def test_each_kind_of_evidence_is_told_apart_without_reading_audio(self):
        good, cut, wrong, gone, bad, changed = (self.track(f"{name}.flac") for name in ("good", "cut", "wrong", "gone", "bad", "changed"))
        edit(Path(wrong.filepath), md5=b"\1" * 16)
        edit(Path(cut.filepath), samples=44100 * 9)
        for track in (good, cut, wrong, gone, bad, changed):
            self.reanalyze(track, backend="d4p")
        old = self.track("old.flac")                                 # its waveform is a legacy one
        self.cache(gone).unlink()
        self.cache(bad).write_text("{")
        Path(changed.filepath).touch()
        real = evidence.collect

        def guarded(*args, **kwargs):                                # the scan itself compares files of equal size
            with self.no_audio_read():
                return real(*args, **kwargs)
        with patch.object(evidence, "collect", side_effect=guarded):
            numbers = self.scan()
        with self.no_audio_read():
            listed = self.rows()
        self.assertEqual((numbers["tracks"], numbers["read"], numbers["reused"], numbers["not_read"]), (7, 7, 0, 0))
        found = {row["id"]: (set(row["conditions"]) - {"never_checked"}, row["standing"]) for row in listed["tracks"]}
        self.assertEqual(found, {
            good.pk: ({"verified"}, "current"), cut.pk: ({"verified", "flac_short"}, "current"),
            wrong.pk: ({"verified", "flac_checksum"}, "current"), gone.pk: ({"missing"}, "unknown"), bad.pk: ({"malformed"}, "unknown"),
            changed.pk: ({"changed"}, "stale"), old.pk: ({"legacy"}, "unknown")})
        self.assertEqual(listed["standings"], {"current": 3, "stale": 1, "unknown": 3})
        self.assertEqual((listed["conditions"]["verified"], listed["conditions"]["never_checked"]), (3, 7))
        row = next(row for row in listed["tracks"] if row["id"] == old.pk)
        self.assertIn("no evidence of damaged audio", " ".join(row["notes"]))
        self.assertTrue(all(not row["changed_since_listed"] for row in listed["tracks"]))
        first = next(row for row in listed["tracks"] if row["id"] == good.pk)
        self.assertTrue(first["verified_at"] and first["decoder"].startswith("ffmpeg"))
        self.assertEqual(first["eligible"], "the whole file")

    def test_an_unchanged_waveform_is_not_read_again_and_a_changed_one_is(self):
        tracks = [self.track(f"{name}.flac") for name in "abc"]
        self.scan()
        with patch.object(evidence, "read", wraps=evidence.read) as read:
            self.assertEqual(self.scan()["reused"], 3)
            read.assert_not_called()
            self.reanalyze(tracks[1], backend="d4p")
            Track.objects.filter(pk=tracks[2].pk).update(duration_seconds=99)
            numbers = self.scan()
            self.assertEqual((numbers["read"], numbers["reused"]), (2, 1))
            self.assertEqual(self.scan(all_evidence=True)["read"], 3)
        self.assertIn("verified", self.codes(tracks[1]))
        self.assertIn("inconsistent", self.codes(tracks[2]))
        tracks[0].delete()
        self.assertEqual(self.scan()["tracks"], 2)

    def test_what_the_time_limit_leaves_out_is_said_and_read_next_time(self):
        for name in "abc":
            self.track(f"{name}.flac")
        numbers = self.scan(max_evidence_seconds=0)
        self.assertEqual((numbers["read"], numbers["not_read"]), (0, 3))
        self.assertEqual(self.rows(condition="not_read")["total"], 3)
        self.assertEqual(self.rows()["standings"], {"current": 0, "stale": 0, "unknown": 3})
        numbers = self.scan()
        self.assertEqual((numbers["read"], numbers["not_read"]), (3, 0))

    def test_a_failed_or_suspect_scan_and_an_unusable_file_leave_the_page_working(self):
        track = self.track()
        self.assertEqual(self.rows()["scanned_at"], None)
        self.scan()
        before = (reconciliation.report_dir() / evidence.FILENAME).read_bytes()
        with patch.object(reconciliation.Scanner, "storage_suspect", return_value=True):
            self.assertIsNone(self.scan())
        self.assertEqual((reconciliation.report_dir() / evidence.FILENAME).read_bytes(), before)
        with patch.object(evidence, "read", side_effect=RuntimeError("injected")):
            report = reconciliation.run_scan(all_evidence=True)
        self.assertEqual((report["status"], report["integrity"]), ("complete", None))
        self.assertIn("integrity evidence", report["errors"][0])
        self.assertEqual(self.rows()["total"], 1)
        (reconciliation.report_dir() / evidence.FILENAME).write_text('{"schema": 1, "rows": [[')
        self.assertEqual((self.rows()["scanned_at"], evidence.flac_mismatches()), (None, []))
        self.scan()
        self.assertEqual(self.rows()["tracks"][0]["id"], track.pk)

    def test_the_page_shows_a_track_as_it_is_now(self):
        track = self.track()
        self.reanalyze(track, backend="d4p")
        self.scan()
        Path(track.filepath).touch()
        row = self.rows()["tracks"][0]
        self.assertEqual((row["changed_since_listed"], row["standing"]), (True, "stale"))
        Path(track.filepath).unlink()
        self.assertTrue(self.rows()["tracks"][0]["file_missing"])

    def test_filters_sorting_paging_and_access(self):
        from library.models import Category
        other = Category.objects.create(code="OTHER", name="Other", kind=self.category.kind)
        tracks = [self.track(f"{n:02d}.flac", seconds=1) for n in range(3)]
        Track.objects.filter(pk=tracks[0].pk).update(category=other, title="Zebra")
        self.scan()
        self.assertEqual([r["id"] for r in self.rows(sort="title")["tracks"]][-1], tracks[0].pk)
        self.assertEqual(self.rows(category=other.pk)["total"], 1)
        self.assertEqual(self.rows(q="zebra")["total"], 1)
        self.assertEqual(self.rows(q=str(tracks[1].pk))["tracks"][0]["id"], tracks[1].pk)
        with patch.object(evidence, "PAGE_SIZE", 2):
            second = self.rows(page=2)
            self.assertEqual((second["pages"], len(second["tracks"])), (2, 1))
            self.assertEqual(self.rows(page=99)["page"], 2)
        for bad in ({"condition": "nonsense"}, {"standing": "x"}, {"sort": "x"}, {"page": "-1"}, {"category": "x"}):
            self.assertEqual(self.client.get(LIST, bad).status_code, 400, bad)
        self.track("later.flac")
        self.assertEqual(self.rows()["not_in_scan"], 1)
        for client in (Client(), self.stranger()):
            for address in (LIST, CENSUS):
                self.assertIn(client.get(address).status_code, (302, 401, 403))
            self.assertIn(client.post(CENSUS, "{}", content_type="application/json").status_code, (302, 401, 403))
        self.assertEqual(self.client.post(LIST).status_code, 405)

    def stranger(self):
        client = Client()
        client.force_login(User.objects.create_user("stranger", password="pw"))
        return client

    def test_the_number_of_queries_does_not_grow_with_the_library(self):
        def queries():
            from django.db import connection
            from django.test.utils import CaptureQueriesContext
            with CaptureQueriesContext(connection) as seen:
                evidence.listing()
            return len(seen)
        self.track("a.flac")
        self.scan()
        one = queries()
        for name in "bcdef":
            self.track(f"{name}.flac", seconds=1)
        self.scan()
        self.assertEqual(queries(), one)

    def test_a_flac_mismatch_is_listed_for_review_until_it_is_analyzed_again(self):
        track = self.track()
        whole = Path(track.filepath).read_bytes()
        edit(Path(track.filepath), md5=b"\1" * 16)
        self.reanalyze(track, backend="d4p")
        review = lambda **q: self.client.get("/api/tracks/media-review/", q).json()       # noqa: E731
        self.assertEqual(review()["total"], 0)
        before = self.full_row(track)
        self.scan()
        listed = review(finding="flac_mismatch")
        self.assertEqual([t["id"] for t in listed["tracks"]], [track.pk])
        self.assertEqual([f["code"] for f in listed["tracks"][0]["findings"]], ["flac_mismatch"])
        self.assertEqual(self.full_row(track), before)
        Path(track.filepath).write_bytes(whole)
        self.post(track)
        self.run_worker()
        self.assertEqual(review(finding="flac_mismatch")["total"], 0)


class UnresolvedFlacTests(_Evidence):
    """A FLAC discrepancy stays in Media review until newer evidence settles it."""
    def setUp(self):
        super().setUp()
        self.one = self.track()
        self.whole = Path(self.one.filepath).read_bytes()

    def wrong(self, **what):
        edit(Path(self.one.filepath), **(what or {"md5": b"\1" * 16}))
        self.reanalyze(self.one, backend="d4p")
        self.scan()
        self.assertEqual(self.listed(), [False])

    def listed(self):
        """Whether each listed finding is about an earlier file."""
        with self.no_audio_read():
            rows = self.client.get("/api/tracks/media-review/", {"finding": "flac_mismatch"}).json()["tracks"]
        return [f["outdated"] for row in rows for f in row["findings"] if f["code"] == "flac_mismatch"]

    def no_checksum(self):
        return patch.object(native_flac.Check, "_add", side_effect=RuntimeError("injected"))

    def condition(self):
        track = media_review._load(self.one.pk)
        return media_review.condition(track, audio_identity.stat_source(track.filepath))["status"]

    def test_analyzing_the_same_file_again_settles_nothing(self):
        self.wrong()
        self.post(self.one)
        self.run_worker()
        self.assertEqual(self.job(self.one).state, "completed")
        self.assertEqual(self.listed(), [False])
        self.assertEqual(self.condition(), "needs_review")

    def test_an_analysis_that_could_not_compare_settles_nothing_and_a_repair_does(self):
        self.wrong()
        with self.no_checksum():
            self.reanalyze(self.one, backend="d4p")
        self.assertEqual(self.listed(), [False])
        self.scan()                                                  # nor does the next scan forget it
        self.assertEqual(self.listed(), [False])
        self.assertEqual(self.rows(condition="flac_earlier")["total"], 1)
        self.scan(all_evidence=True)
        self.assertEqual(self.listed(), [False])
        self.assertEqual(self.condition(), "needs_review")
        Path(self.one.filepath).write_bytes(self.whole)
        self.assertEqual(self.listed(), [True])                      # another file, and nothing is known about it yet
        self.reanalyze(self.one, backend="d4p")
        self.assertEqual(self.listed(), [])
        self.scan()
        self.assertEqual((self.listed(), self.rows(condition="flac_earlier")["total"]), ([], 0))
        self.assertEqual(self.condition(), "excellent")

    def test_a_changed_or_missing_waveform_settles_nothing(self):
        self.wrong(samples=44100 * 9)
        self.assertEqual(self.condition(), "damaged")
        self.cache(self.one).unlink()
        self.assertEqual(self.listed(), [False])
        self.assertEqual(self.condition(), "damaged")
        self.scan()
        self.assertEqual(self.listed(), [False])
        Path(self.one.filepath).touch()
        self.assertEqual(self.listed(), [True])
        self.scan()
        self.assertEqual(self.listed(), [True])
        self.assertEqual(self.condition(), "needs_review")

    def test_the_sample_count_does_not_depend_on_the_checksum(self):
        for samples, code, status in ((44100 * 9, "flac_short", "damaged"), (44100, "flac_long", "needs_review")):
            with self.subTest(code), self.no_checksum():
                self.wrong(samples=samples)
                self.assertTrue({code, "flac_unchecked"} <= self.codes(self.one))
                self.assertEqual(self.condition(), status)

    def test_another_recording_supersedes_it_even_without_a_checksum(self):
        self.wrong()
        other = self.track("other.flac", seconds=2)
        Path(self.one.filepath).write_bytes(Path(other.filepath).read_bytes())
        Track.objects.filter(pk=self.one.pk).update(duration_seconds=2)
        with self.no_checksum():
            self.reanalyze(self.one, backend="d4p")
        self.assertEqual(self.listed(), [])

    def test_the_page_tells_the_last_scan_from_now(self):
        self.wrong()
        Path(self.one.filepath).write_bytes(self.whole)
        self.reanalyze(self.one, backend="d4p")
        answer = self.rows(condition="flac_checksum")
        self.assertEqual((answer["total"], answer["conditions"]["flac_checksum"]), (1, 1))      # as the scan found it
        row = answer["tracks"][0]
        self.assertTrue(row["changed_since_listed"])
        self.assertNotIn("flac_checksum", row["conditions"])                                    # as it is now
        self.assertIn("flac_checksum", row["listed_conditions"])


class CheckEvidenceTests(_Evidence):
    def test_answers_of_the_integrity_check(self):
        """Real files of every kind the inspector knows, by its own answer."""
        with tempfile.TemporaryDirectory() as folder:
            cases = media_integrity_fixtures.build(folder)
            names = ["clean.flac", "base.mp3", "lyrics3v2.mp3", "flac-wrong-md5.flac"] + [
                name for name, (_verdict, codes, _truth) in cases.items() if "partial_final_frame" in codes][:1] + [
                name for name, (verdict, _codes, _truth) in cases.items() if verdict.startswith("incomplete")][:2]
            tracks = {}
            for name in dict.fromkeys(names):
                path = shutil.copy(Path(folder) / name, self.media / name)
                tracks[name] = Track.objects.create(filepath=path, filename=name, title=name, artist=self.artist, duration_seconds=8.0,
                                                    category=self.category, format=name.rpartition(".")[2], ready2air=True)
        for track in tracks.values():
            integrity_checks.request_by_operator(track, self.user)
        self.run_worker()
        self.scan()
        listed = {row["title"]: set(row["conditions"]) for row in self.rows()["tracks"]}
        for name in tracks:
            with self.subTest(name):
                report = TrackIntegrityCheck.objects.get(track=tracks[name]).report
                self.assertIn("check_current", listed[name])
                self.assertEqual("last_frame" in listed[name], report["only_last_frame"])
                self.assertEqual("damaged" in listed[name], report["completeness"] == "incomplete_or_damaged" and not report["only_last_frame"])
                self.assertEqual("unproven" in listed[name], report["completeness"] == "unproven")
        self.assertFalse({"damaged", "unproven", "last_frame"} & (listed["clean.flac"] | listed["base.mp3"] | listed["lyrics3v2.mp3"]))
        self.assertTrue(any("damaged" in codes for codes in listed.values()))
        self.assertTrue(any("last_frame" in codes for codes in listed.values()))

    def test_an_answer_about_an_earlier_file_and_one_that_failed_are_not_current(self):
        a, b, c = (self.track(f"{name}.flac") for name in "abc")
        for track in (a, b, c):
            integrity_checks.request_by_operator(track, self.user)
        self.run_worker()
        Path(a.filepath).write_bytes(Path(a.filepath).read_bytes() + b"\0")
        TrackIntegrityCheck.objects.filter(track=b).update(report={"status": "time_limit", "reason": "slow"})
        self.cache(c).unlink()
        self.scan()
        self.assertIn("check_outdated", self.codes(a))
        self.assertIn("check_unknown", self.codes(b))
        self.assertIn("check_current", self.codes(c))
        standings = {row["id"]: row["standing"] for row in self.rows()["tracks"]}
        self.assertEqual(standings, {a.pk: "stale", b.pk: "unknown", c.pk: "current"})

    def test_track_details_that_differ_from_the_file(self):
        track, fine = self.track(), self.track("fine.flac")
        for each in (track, fine):
            integrity_checks.request_by_operator(each, self.user)
        self.run_worker()
        Track.objects.filter(pk=track.pk).update(sample_rate=48000, duration_seconds=30, format="mp3")
        Track.objects.filter(pk=fine.pk).update(sample_rate=44100)
        self.scan()
        row = next(row for row in self.rows(condition="metadata")["tracks"])
        self.assertEqual((row["id"], self.rows(condition="metadata")["total"]), (track.pk, 1))
        self.assertEqual(sum(note.startswith("Details:") for note in row["notes"]), 3)

    def test_a_refused_analysis_is_listed_while_it_is_about_this_file(self):
        track = self.track()
        self.damage(track)
        self.post(track)
        self.run_worker()
        self.scan()
        self.assertTrue({"decode_failed", "damaged"} <= self.codes(track))
        self.assertEqual(self.rows(condition="decode_failed")["total"], 1)
        Path(track.filepath).write_bytes(b"another file")
        self.scan()
        self.assertEqual(self.rows(condition="decode_failed")["total"], 0)


class _Census(_Evidence):
    def begin(self, **body):
        self.scan()
        return self.post_census(action="start", filters={}, **body)["census"]

    def one(self):
        return IntegrityCensus.objects.get()


class CensusTests(_Census):
    def test_it_checks_everything_once_and_changes_nothing_else(self):
        tracks = [self.track(f"{name}.flac") for name in "abc"]
        self.damage(tracks[1])
        Path(tracks[2].filepath).unlink()
        self.begin()                                                 # the file that is missing is not in the scan
        before = self.everything()
        with self.inspections() as inspect:
            self.run_worker()
            self.assertEqual(inspect.call_count, 2)
            state = self.client.get(CENSUS).json()["census"]
            self.assertEqual((state["state"], state["position"], state["total"], state["answered"]), ("done", 2, 2, 2))
            self.assertEqual({o["code"]: o["count"] for o in state["outcomes"]}, {"complete": 1, "incomplete_or_damaged": 1})
            self.assertEqual(self.everything(), before)
            self.assertEqual(TrackAnalysisJob.objects.count(), 0)    # and asks for nothing
            self.begin()                                             # good answers are used, not made again
            self.run_worker()
            self.assertEqual(inspect.call_count, 2)
        census_now = IntegrityCensus.objects.latest("pk")
        self.assertEqual((census_now.state, census_now.counts["reused"], census_now.files_used), ("done", 2, 0))
        self.assertIn("damaged", self.codes(tracks[1]))
        self.assertEqual(Track.objects.get(pk=tracks[1].pk).ready2air, True)

    def test_an_allowance_pauses_it_and_resuming_goes_on_at_the_next_file(self):
        for name in "abcde":
            self.track(f"{name}.flac", seconds=1)
        census_id = self.begin(max_files=2, max_minutes=5)["id"]
        with self.inspections() as inspect:
            self.run_worker()
            row = self.one()
            self.assertEqual((row.state, row.position, inspect.call_count), ("paused", 2, 2))
            self.run_worker()                                        # and stays so
            self.assertEqual(inspect.call_count, 2)
            self.post_census(action="resume", census=census_id, max_files=1, max_minutes=5)
            self.run_worker()
            self.assertEqual((self.one().state, self.one().position), ("paused", 3))
            self.post_census(action="resume", census=census_id, max_files=9, max_minutes=5)
            self.run_worker()
            self.assertEqual((self.one().state, self.one().position, inspect.call_count), ("done", 5, 5))
        self.assertIsNone(self.one().slot)

    def test_the_time_allowance(self):
        for name in "ab":
            self.track(f"{name}.flac", seconds=1)
        self.begin(max_minutes=1)
        IntegrityCensus.objects.update(seconds_used=61)
        with self.inspections() as inspect:
            self.run_worker()
        self.assertEqual((self.one().state, inspect.call_count), ("paused", 0))

    def test_pause_and_cancel_while_a_file_is_read_keep_its_answer(self):
        for action, state, slot in (("pause", "paused", 1), ("cancel", "cancelled", None)):
            with self.subTest(action):
                IntegrityCensus.objects.all().delete()
                TrackIntegrityCheck.objects.all().delete()
                Track.objects.all().delete()
                first, second = self.track(f"{action}1.flac"), self.track(f"{action}2.flac")
                census_id = self.begin()["id"]
                real = media_integrity.inspect

                def inspect(*args, **kwargs):
                    IntegrityCensus.objects.filter(pk=census_id).update(state=state, slot=slot)
                    return real(*args, **kwargs)
                # In the test's own thread: another one has another connection.
                with patch.object(census, "_quietly", side_effect=lambda path, _thread: inspect(path)):
                    self.run_worker()
                self.assertEqual((self.one().state, self.one().position), (state, 1))
                self.assertEqual(TrackIntegrityCheck.objects.get().track_id, first.pk)
                self.assertFalse(TrackIntegrityCheck.objects.filter(track=second).exists())

    def test_an_analyzer_that_stops_goes_on_and_gives_up_on_a_file_that_stops_it_twice(self):
        bad, good = self.track("bad.flac"), self.track("good.flac")
        self.begin()

        class Killed(BaseException):
            pass
        real = census._quietly

        def dies(path, thread):
            if path == bad.filepath:
                raise Killed
            return real(path, thread)
        with patch.object(census, "_quietly", side_effect=dies) as read:
            for _ in range(2):
                with self.assertRaises(Killed):
                    self.run_worker()
                self.assertEqual((self.one().position, self.one().state), (0, "running"))
            self.run_worker()
            self.assertEqual(read.call_count, 3)
        row = self.one()
        self.assertEqual((row.state, row.position, row.counts["unanswered"]), ("done", 2, 1))
        self.assertEqual(row.files_used, 3)                          # each time a file was opened is charged
        self.assertEqual([entry["track"] for entry in row.unanswered], [bad.pk])
        self.assertTrue(TrackIntegrityCheck.objects.filter(track=good, state="done").exists())
        self.post_census(action="start", track_ids=[bad.pk])         # tried again on request
        self.run_worker()
        self.assertEqual(IntegrityCensus.objects.latest("pk").counts, {"complete": 1})

    def test_a_file_replaced_while_it_is_read_has_no_answer(self):
        track = self.track()
        self.begin()
        real = media_integrity.inspect

        def replaced(path, **kwargs):
            report = real(path, **kwargs)
            report.status, report.reason = media_integrity.SOURCE_CHANGED, "the file changed during the inspection"
            return report
        with patch.object(media_integrity, "inspect", side_effect=replaced):
            self.run_worker()
        self.assertFalse(TrackIntegrityCheck.objects.exists())
        self.assertEqual(self.one().unanswered, [{"track": track.pk, "reason": "the file changed during the inspection"}])
        self.assertEqual(self.client.get(CENSUS).json()["census"]["answered"], 0)

    def test_everything_else_goes_first_and_an_update_stops_it(self):
        tracks = [self.track(f"{name}.flac", seconds=1) for name in "abc"]
        self.begin()
        order = []
        real_run, real_quiet = integrity_checks.integrity.inspect, census._quietly

        def quiet(path, thread):
            order.append(("census", Path(path).name))
            if len(order) == 1:                                      # an operator asks while the census reads its first file
                integrity_checks.request_by_operator(tracks[2], self.user)
            return real_quiet(path, thread)

        def operator(path, **kwargs):
            if kwargs.get("timeout") == integrity_checks.TIMEOUT_SECONDS and ("census", Path(path).name) not in order:
                order.append(("operator", Path(path).name))
            return real_run(path, **kwargs)
        with patch.object(census, "_quietly", side_effect=quiet), patch.object(media_integrity, "inspect", side_effect=operator):
            self.run_worker()
        self.assertEqual(order, [("census", "a.flac"), ("operator", "c.flac"), ("census", "b.flac")])
        TrackIntegrityCheck.objects.all().delete()
        self.begin()
        read = []
        with patch.object(analyzer_admission, "held", side_effect=lambda: bool(read)), \
                patch.object(census, "_quietly", side_effect=lambda path, thread: read.append(path) or real_quiet(path, thread)):
            self.run_worker()
        self.assertEqual(len(read), 1)
        self.assertEqual(IntegrityCensus.objects.latest("pk").state, "running")
        self.assertTrue(self.wake.exists())                          # it goes on after the update

    def test_an_operators_later_answer_is_not_replaced(self):
        track = self.track()
        self.begin()
        real = media_integrity.inspect

        def meanwhile(path, _thread, **kwargs):
            report = real(path, **kwargs)
            TrackIntegrityCheck.objects.create(track=track, state="done", automatic=False, requested_at=timezone.now(),
                                               finished_at=timezone.now(), source=report.witness, report={"status": "inspected", "mine": 1})
            return report
        with patch.object(census, "_quietly", side_effect=meanwhile):
            self.run_worker()
        self.assertEqual(TrackIntegrityCheck.objects.get().report, {"status": "inspected", "mine": 1})

    def test_requests_that_are_refused(self):
        self.post_census(409, action="start", filters={})            # nothing was scanned
        self.track()
        self.scan()
        for body in ({"action": "start", "filters": {"condition": "x"}}, {"action": "start", "track_ids": ["1"]},
                     {"action": "start", "filters": []}, {"action": "nonsense"}, {}):
            self.post_census(400 if body.get("filters") != [] else 202, **body)
        self.post_census(409, action="start", filters={})            # one is open
        current = self.one()
        for limits in ({"max_files": 0}, {"max_files": 10 ** 6}, {"max_minutes": "5"}, {"max_files": True}):
            self.post_census(409, action="resume", census=current.pk, **limits)
        self.post_census(409, action="resume", census=current.pk)    # it runs
        self.post_census(409, action="pause", census=current.pk + 1)
        self.post_census(action="cancel", census=current.pk)
        self.post_census(409, action="cancel", census=current.pk)
        self.post_census(action="start", filters={"category": str(self.category.pk)}, max_files=3)
        self.assertEqual(IntegrityCensus.objects.latest("pk").max_files, 3)
        self.assertEqual(self.client.get(CENSUS).json()["census"]["scope"], {"category": "WAVETEST"})

    def test_a_low_priority_stays_with_the_census(self):
        seen = []
        with patch.object(media_integrity, "inspect", side_effect=lambda path, **k: seen.append(os.getpriority(os.PRIO_PROCESS, 0))):
            with ThreadPoolExecutor(1) as thread:
                self.assertEqual(thread.submit(census._lower_priority).result(), "")
                census._quietly("/nonexistent", thread)
        self.assertEqual((seen, os.getpriority(os.PRIO_PROCESS, 0) < 19), ([19], True))


class CensusAdmissionTests(_Census):
    """What must be true at the moment a file is about to be read, and what a request does to one being read."""
    def answered_then_new(self):
        """A Track with a current answer, and one without: the first is passed over, the second would be read."""
        known, new = self.track("a.flac", seconds=1), self.track("b.flac", seconds=1)
        integrity_checks.request_by_operator(known, self.user)
        self.run_worker()
        self.begin()
        return known, new

    def after_the_cached_ones(self, new, action):
        """``action`` happens when the census has just looked at the Track it would read next."""
        real, done = census._known, []

        def known(pk):
            answer = real(pk)
            if pk == new.pk and not done:
                done.append(action())
            return answer
        return patch.object(census, "_known", side_effect=known)

    def while_reading(self, action):
        """``action`` happens during the first inspection. In the test's own thread: another one has another connection."""
        real, done = media_integrity.inspect, []

        def inspect(path, **kwargs):
            report = real(path, **kwargs)
            if not done:
                done.append(path)
                action()
            return report
        return patch.object(census, "_quietly", side_effect=lambda path, *_thread: inspect(path))

    def test_a_hold_that_begins_meanwhile(self):
        _known, new = self.answered_then_new()
        hold = []
        with self.after_the_cached_ones(new, lambda: hold.append(1)), self.inspections() as inspect, \
                patch.object(analyzer_admission, "held", side_effect=lambda: bool(hold)):
            self.run_worker()
            inspect.assert_not_called()
        self.assertEqual((self.one().state, self.one().position, self.one().files_used), ("running", 1, 0))
        self.run_worker()
        self.assertEqual((self.one().state, self.one().position, self.one().files_used), ("done", 2, 1))

    def test_a_pause_or_cancellation_that_comes_meanwhile(self):
        for action, state in (("pause", "paused"), ("cancel", "cancelled")):
            with self.subTest(action):
                for model in (IntegrityCensus, TrackIntegrityCheck, Track):
                    model.objects.all().delete()
                _known, new = self.answered_then_new()
                with self.after_the_cached_ones(new, lambda: self.post_census(action=action, census=self.one().pk)), \
                        self.inspections() as inspect:
                    self.run_worker()
                    inspect.assert_not_called()
                self.assertEqual((self.one().state, self.one().files_used), (state, 0))

    def test_other_work_that_comes_meanwhile_goes_first(self):
        known, new = self.answered_then_new()
        order = []
        real = media_integrity.inspect
        with self.after_the_cached_ones(new, lambda: integrity_checks.request_by_operator(known, self.user)), \
                patch.object(media_integrity, "inspect", side_effect=lambda path, **k: order.append(Path(path).name) or real(path, **k)):
            self.run_worker()
        self.assertEqual(order, ["a.flac", "b.flac"])

    def test_without_the_low_priority_nothing_is_read(self):
        self.track("a.flac", seconds=1)
        census_id = self.begin()["id"]
        for name, broken in (("processor", patch.object(os, "setpriority", side_effect=PermissionError("no"))),
                             ("processor", patch.object(os, "setpriority")),                          # says yes, does nothing
                             ("disk", patch.object(census, "IONICE", "/bin/false")),
                             ("disk", patch.object(census, "IONICE", "/bin/true")),
                             ("disk", patch.object(census, "IONICE", "/nonexistent"))):
            with self.subTest(name), broken, self.inspections() as inspect:
                self.run_worker()
                inspect.assert_not_called()
                shown = self.client.get(CENSUS).json()["census"]
                self.assertEqual((shown["state"], shown["position"], shown["files_used"]), ("paused", 0, 0))
                self.assertIn(name, shown["pause_reason"])
            self.post_census(action="resume", census=census_id)
            self.assertEqual(self.client.get(CENSUS).json()["census"]["pause_reason"], "")
        self.run_worker()
        self.assertEqual((self.one().state, self.one().position, self.one().files_used), ("done", 1, 1))

    def test_pause_and_continue_while_a_file_is_read_does_not_charge_the_new_allowance(self):
        self.track("a.flac", seconds=1), self.track("b.flac", seconds=1)
        census_id = self.begin(max_files=1)["id"]

        def both():
            self.post_census(action="pause", census=census_id)
            self.post_census(action="resume", census=census_id, max_files=1)
        with self.while_reading(both), self.inspections():
            self.run_worker()
        row = self.one()
        self.assertEqual((row.state, row.position, row.files_used), ("done", 2, 1))
        self.assertEqual(TrackIntegrityCheck.objects.filter(state="done").count(), 2)

    def test_a_track_deleted_while_its_file_is_read(self):
        a, b = self.track("a.flac", seconds=1), self.track("b.flac", seconds=1)
        self.begin()
        with self.while_reading(lambda: Track.objects.filter(pk=a.pk).delete()):
            self.run_worker()
        self.assertEqual((self.one().state, self.one().position, self.one().counts), ("done", 2, {"gone": 1, "complete": 1}))
        self.assertEqual(TrackIntegrityCheck.objects.get().track_id, b.pk)

    def test_a_track_that_has_another_file_when_the_answer_comes(self):
        track, other = self.track("a.flac", seconds=1), self.track("z.flac", seconds=2)
        moved = str(self.media / "moved.flac")
        shutil.copy(other.filepath, moved)

        def replace():
            Path(track.filepath).write_bytes(Path(other.filepath).read_bytes())
        for number, action in enumerate((lambda: Track.objects.filter(pk=track.pk).update(filepath=moved), replace)):
            with self.subTest(number):
                IntegrityCensus.objects.all().delete()
                TrackIntegrityCheck.objects.all().delete()
                Track.objects.filter(pk=track.pk).update(filepath=track.filepath)
                self.scan()
                self.post_census(action="start", track_ids=[track.pk])
                with self.while_reading(action):
                    self.run_worker()
                self.assertFalse(TrackIntegrityCheck.objects.exists())
                row = self.one()
                self.assertEqual((row.state, row.counts, [u["track"] for u in row.unanswered]), ("done", {"unanswered": 1}, [track.pk]))
