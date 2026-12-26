"""Media Upload History (r0189, docs/MEDIA_UPLOAD_HISTORY.md): sessions, qualification, the report and its exports, and
bulk remediation of damaged Tracks.

Audio is generated into per-test temporary directories; the engine state is a file in that directory. No station media,
database or service is touched."""
import contextlib
import csv
import io
import json
import os
import shutil
import tempfile
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import Client, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from library.models import (Category, FXCart, LogItem, MediaRemediation, MediaReview, PlayEvent, Playlist, PlaylistItem,
                            PlaylistLog, Rotation, RotationSlot, Track, TrackAnalysisJob, TrackIntegrityCheck, UploadConfig,
                            UploadItem, UploadSession)
from library.services import (audio_identity, bulk_remediation, hidden_track_detection, media_review, upload_history,
                              track_deletion, upload_report, waveform_cache)
from library.services import integrity_checks, media_integrity
from library.tests import media_integrity_fixtures as fixtures
from library.tests.test_integrity_checks import _Checks
from library.tests.test_waveform_integrity_package_b import _audio
from monitoring.models import SystemEvent
from webrequests import services as engine_status

R, C, H = UploadItem.Result, UploadItem.Condition, UploadItem.Hidden


def _song_with_gap(path, *, lead=65, gap=22, tail=20):
    """Programme, silence, programme: the shape of a hidden track."""
    fixtures.ff("-f", "lavfi", "-i", f"sine=frequency=300:duration={lead}:sample_rate=22050",
                "-f", "lavfi", "-i", f"anullsrc=r=22050:cl=mono:d={gap}",
                "-f", "lavfi", "-i", f"sine=frequency=500:duration={tail}:sample_rate=22050",
                "-filter_complex", "[0:a]volume=4[a];[2:a]volume=4[c];[a][1:a][c]concat=n=3:v=0:a=1", "-ac", 2, path)
    return Path(path)


class _History(_Checks):
    def setUp(self):
        super().setUp()
        self.library = self.dir / "library"
        self.library.mkdir()
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.library)))
        self.state_path = self.dir / "engine_state.json"
        self.engine()
        self.enterContext(patch.object(engine_status, "ENGINE_STATE_PATH", self.state_path))
        self.client = Client()
        self.client.force_login(self.user)

    def engine(self, **state):
        self.state_path.write_text(json.dumps({"timestamp": time.time(), "decks": {"A": None, "B": None}, "queue": [],
                                               "log_id": None, **state}))

    # -------------------------------------------------- uploading

    def register(self, names, client=None, key=None):
        key = str(key or uuid.uuid4())
        answer = (client or self.client).post("/api/library/upload/session/", data=json.dumps(
            {"key": key, "files": [{"name": name, "size": 10} for name in names]}), content_type="application/json")
        self.assertEqual(answer.status_code, 200, answer.content)
        return answer.json()["upload_session"]

    def send(self, files, *, session=None, positions=None, client=None, category=None, status=200):
        """``files``: (name, bytes)."""
        data = {"category_id": (category or self.category).pk,
                "files": [SimpleUploadedFile(name, body) for name, body in files]}
        if session:
            data["upload_session"] = session
            data["positions"] = positions
        with self.captureOnCommitCallbacks(execute=True):
            answer = (client or self.client).post("/api/library/upload/", data)
        self.assertEqual(answer.status_code, status, answer.content)
        return answer.json()

    def tone(self, suffix="flac", **audio):
        path = _audio(self.dir / f"source-{uuid.uuid4().hex}.{suffix}", **audio)
        return path.read_bytes()

    def imported(self, name, body=None, **options):
        """One real file through the real upload; the Track it made."""
        answer = self.send([(name, body if body is not None else self.tone(name.rsplit(".", 1)[1]))], **options)
        self.assertTrue(answer["results"][0]["ok"], answer)
        return Track.objects.get(pk=answer["results"][0]["track_id"])

    def item(self, track):
        return UploadItem.objects.get(track_id=track.pk)

    def history(self, **query):
        answer = self.client.get("/api/reports/uploads/", query)
        self.assertEqual(answer.status_code, 200, answer.content)
        return answer.json()

    def row(self, track):
        return next(row for row in self.history()["rows"] if row["was_track_id"] == track.pk)

    def export(self, kind, **query):
        answer = self.client.get(f"/api/reports/uploads/export/{kind}.csv", query)
        self.assertEqual(answer.status_code, 200)
        text = b"".join(answer.streaming_content).decode("utf-8-sig")
        return answer["Content-Disposition"], list(csv.DictReader(io.StringIO(text)))


class SessionTests(_History):
    def files(self, count, start=0):
        return [(f"song {n:03}.mp3", b"not audio %d" % n) for n in range(start, start + count)]

    def upload_in_groups(self, files, group=25):
        session = self.register([name for name, _ in files])
        for start in range(0, len(files), group):
            part = files[start:start + group]
            self.send(part, session=session, positions=list(range(start, start + len(part))))
        return session

    def test_one_session_however_many_requests(self):
        for count in (99, 100, 101, 350):
            with self.subTest(count):
                Track.objects.all().delete()
                UploadSession.objects.all().delete()
                self.upload_in_groups(self.files(count))
                session = UploadSession.objects.get()
                self.assertEqual((session.selected_count, session.items.count(), session.items.filter(result=R.IMPORTED).count()),
                                 (count, count, count))
                self.assertIsNotNone(session.closed_at)
                self.assertEqual(Track.objects.count(), count)
                data = self.history()
                self.assertEqual((data["summary"]["submitted"], data["summary"]["imported"], data["summary"]["analyzing"]),
                                 (count, count, count))
                self.assertEqual((data["sessions"]["rows"][0]["state"], data["total"], len(data["rows"])),
                                 ("qualifying", count, min(count, upload_report.PAGE_SIZE)))

    def test_a_repeated_request_imports_nothing_twice(self):
        files = self.files(3)
        session = self.register([name for name, _ in files])
        first = self.send(files, session=session, positions=[0, 1, 2])
        self.assertEqual(self.register([name for name, _ in files], key=session), session)
        again = self.send(files, session=session, positions=[0, 1, 2])
        self.assertEqual([r["track_id"] for r in again["results"]], [r["track_id"] for r in first["results"]])
        self.assertEqual((Track.objects.count(), UploadItem.objects.count(), UploadSession.objects.count()), (3, 3, 1))
        self.assertEqual(len(list((self.library / self.category.code).iterdir())), 3)

    def test_the_same_files_again_are_imported_as_before_and_named_duplicates(self):
        body = self.tone("mp3")
        first = self.imported("Twice.mp3", body)
        second = self.imported("Twice.mp3", body)
        other = self.imported("Another name.mp3", body)
        self.assertEqual((self.item(first).duplicate_of, self.item(second).duplicate_of, self.item(other).duplicate_of),
                         (None, first.pk, first.pk))
        self.assertEqual(Track.objects.count(), 3)
        self.assertEqual(self.history(duplicate="yes")["total"], 2)

    def test_a_namesake_already_in_the_library_is_recognised_without_history(self):
        body = self.tone("mp3")
        (self.library / self.category.code).mkdir()
        path = self.library / self.category.code / "Old.mp3"
        path.write_bytes(body)
        old = Track.objects.create(filepath=str(path), filename=path.name, title="Old", artist=self.artist,
                                   category=self.category, format="mp3")
        self.assertEqual(self.item(self.imported("Old.mp3", body)).duplicate_of, old.pk)
        self.assertEqual(self.item(self.imported("Old.mp3", self.tone("mp3", freq=600))).duplicate_of, None)

    def test_partial_failure_keeps_every_files_result_and_no_stray_file(self):
        real = Track.objects.create

        def create(**values):
            if values["title"] == "breaks":
                raise RuntimeError("database said no")
            return real(**values)
        files = [("fine.mp3", b"a"), ("notes.txt", b"b"), ("breaks.mp3", b"c"), ("also fine.mp3", b"d")]
        session = self.register([name for name, _ in files])
        with patch.object(Track.objects, "create", side_effect=create), self.assertLogs("library.views", "ERROR"):
            answer = self.send(files, session=session, positions=[0, 1, 2, 3])
        self.assertEqual([r["ok"] for r in answer["results"]], [True, False, False, True])
        self.assertEqual(list(UploadItem.objects.order_by("position").values_list("result", flat=True)),
                         [R.IMPORTED, R.REJECTED, R.FAILED, R.IMPORTED])
        self.assertEqual(sorted(p.name for p in (self.library / self.category.code).iterdir()), ["also_fine.mp3", "fine.mp3"])
        failed = self.history(result="not_imported")
        self.assertEqual((failed["total"], failed["summary"]["not_imported"]), (2, 2))
        self.assertEqual({row["filename"] for row in failed["rows"]}, {"notes.txt", "breaks.mp3"})
        self.assertIn("Unsupported file type", next(r["message"] for r in failed["rows"] if r["filename"] == "notes.txt"))
        # A later attempt at the failed one belongs to the same entry.
        self.send([files[2]], session=session, positions=[2])
        self.assertEqual(UploadItem.objects.get(position=2).result, R.IMPORTED)

    def test_a_refused_batch_is_recorded(self):
        UploadConfig.load()
        UploadConfig.objects.update(max_batch_size_mb=1)
        session = self.register(["big.mp3"])
        self.send([("big.mp3", b"0" * (2 * 1024 * 1024))], session=session, positions=[0], status=413)
        item = UploadItem.objects.get()
        self.assertEqual(item.result, R.FAILED)
        self.assertIn("Batch too large", item.message)
        self.assertFalse(Track.objects.exists())

    def test_interrupted_stopped_and_abandoned_uploads_say_so(self):
        files = self.files(5)
        session = self.register([name for name, _ in files])
        self.send(files[:2], session=session, positions=[0, 1])
        self.assertEqual(self.history()["sessions"]["rows"][0]["state"], "uploading")
        # Nothing more arrives: the browser was closed.
        UploadSession.objects.update(last_activity_at=timezone.now() - upload_history.IDLE - timedelta(minutes=1))
        row = self.history()["sessions"]["rows"][0]
        self.assertEqual((row["state"], row["imported"], row["pending"], row["deletable"]), ("interrupted", 2, 3, True))
        # The page reports that it gave up, and later sends the rest.
        answer = self.client.post(f"/api/library/upload/session/{session}/stop/", data=json.dumps(
            {"reason": "The connection was lost."}), content_type="application/json")
        self.assertEqual(answer.json(), {"not_uploaded": 3})
        row = self.history()["sessions"]["rows"][0]
        self.assertEqual((row["not_received"], row["note"]), (3, "The connection was lost."))
        self.send(files[2:], session=session, positions=[2, 3, 4])
        row = self.history()["sessions"]["rows"][0]
        self.assertEqual((row["imported"], row["not_received"], row["note"], row["selected"]), (5, 0, "", 5))

    def test_a_request_must_match_the_list_and_belong_to_the_uploader(self):
        session = self.register(["a.mp3", "b.mp3"])
        answer = self.send([("other.mp3", b"x")], session=session, positions=[0])
        self.assertFalse(answer["results"][0]["ok"])
        self.send([("a.mp3", b"x")], session=session, positions=[0, 1], status=409)
        other = User.objects.create_superuser("second", "second@example.invalid", "pw")
        client = Client()
        client.force_login(other)
        self.send([("a.mp3", b"x")], session=session, positions=[0], client=client, status=403)
        self.send([("a.mp3", b"x")], session=str(uuid.uuid4()), positions=[0], status=404)
        self.assertFalse(Track.objects.exists())

    def test_different_operators_have_their_own_sessions(self):
        other = User.objects.create_superuser("second", "second@example.invalid", "pw")
        client = Client()
        client.force_login(other)
        one, two = self.register(["same.mp3"]), self.register(["same.mp3"], client=client)
        self.send([("same.mp3", b"first")], session=one, positions=[0])
        self.send([("same.mp3", b"second")], session=two, positions=[0], client=client)
        self.assertEqual(Track.objects.count(), 2)
        self.assertEqual(self.history(uploader="second")["total"], 1)
        self.assertEqual(self.history(session=one)["rows"][0]["uploader"], "wave-op")
        self.assertEqual(self.history()["sessions"]["total"], 2)

    def test_a_request_without_a_list_is_its_own_session(self):
        self.send([("a.mp3", b"a"), ("b.mp3", b"b")])
        session = UploadSession.objects.get()
        self.assertEqual((session.selected_count, session.source, session.items.count()), (2, "browser", 2))

    def test_a_contributor_is_recorded_and_sees_no_report(self):
        group, _ = Group.objects.get_or_create(name="Contributor")
        user = User.objects.create_user("wavetest", password="pw")
        user.groups.add(group)
        client = Client()
        client.force_login(user)
        session = self.register(["mine.mp3"], client=client)
        data = {"files": [SimpleUploadedFile("mine.mp3", b"m")], "upload_session": session, "positions": [0]}
        answer = client.post("/api/library/upload/", data)
        self.assertEqual(answer.status_code, 200, answer.content)
        self.assertEqual(UploadSession.objects.get().uploaded_by, user)
        for url in ("/reports/uploads/", "/api/reports/uploads/", "/api/reports/uploads/export/full.csv"):
            self.assertIn(client.get(url).status_code, (302, 403), url)
        for url in ("/api/reports/uploads/delete/", "/api/tracks/bulk-remediation/select/"):
            self.assertEqual(client.post(url, data="{}", content_type="application/json").status_code, 403, url)

    def test_the_upload_page_and_reports_render(self):
        self.assertContains(self.client.get("/library/import/"), "library/upload/session/")
        self.assertContains(self.client.get("/reports/uploads/"), "Media Upload History")
        self.assertContains(self.client.get("/reports/"), "/reports/uploads/")


class OtherImportTests(_History):
    def test_the_import_command_records_new_and_refused_files_only(self):
        folder = self.library / self.category.code
        folder.mkdir()
        _audio(folder / "good.flac")
        (folder / "broken.mp3").write_bytes(b"nothing of the kind")
        call_command("import_songs", str(self.library), stdout=io.StringIO(), stderr=io.StringIO())
        session = UploadSession.objects.get()
        self.assertEqual((session.source, session.selected_count, bool(session.closed_at)), ("command", 2, True))
        self.assertEqual(sorted(session.items.values_list("original_filename", "result")),
                         [("broken.mp3", "rejected"), ("good.flac", "imported")])
        (folder / "broken.mp3").unlink()
        call_command("import_songs", str(self.library), stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(UploadSession.objects.count(), 1)          # a rescan of what is there records nothing
        call_command("import_songs", str(self.library), "--dry-run", stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(UploadSession.objects.count(), 1)

    def test_a_cd_rip_lists_the_tracks_asked_for(self):
        from library.models import CDRipJob
        job = CDRipJob.objects.create(state="pending", category=self.category, album_meta={"tracks": [
            {"position": 1, "title": "One"}, {"position": 2, "title": "Two"}]})
        upload_history.cd_rip_started(job, self.user)
        upload_history.cd_rip_track(job.pk, 1, self.track("ripped.flac"))
        upload_history.cd_rip_ended(job.pk, "Cancelled by operator.")
        session = UploadSession.objects.get()
        self.assertEqual((session.source, session.uploaded_by, session.selected_count), ("cd_rip", self.user, 2))
        self.assertEqual(list(session.items.order_by("position").values_list("result", "message")),
                         [("imported", ""), ("not_received", "Cancelled by operator.")])

    def test_an_import_is_not_failed_by_its_history(self):
        with patch.object(upload_history, "register", side_effect=RuntimeError("no")), \
                self.assertLogs("library.services.upload_history", "WARNING"):
            upload_history.cd_rip_started(type("Job", (), {"album_meta": {}, "pk": 1})(), self.user)

    def test_recurring_delivery_registration_leaves_no_entry(self):
        folder = self.library / self.category.code
        folder.mkdir()
        path = _audio(folder / "show.flac")
        call_command("sync_track_file", str(path), stdout=io.StringIO())
        self.assertFalse(UploadSession.objects.exists())


class QualificationTests(_History):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.cases = Path(folder.name)
        fixtures.build(cls.cases)

    def case(self, name, title=None):
        return self.imported(title or name, (self.cases / name).read_bytes())

    def test_what_each_kind_of_file_is_found_to_be(self):
        tracks = {name: self.case(name) for name in (
            "base.mp3", "clean.flac", "terminal-lyrics.mp3", "cut-between-frames.mp3", "flac-id3-both.flac",
            "flac-damaged.flac", "partial-last-frame.mp3")}
        self.run_worker()
        found = {name: self.item(track) for name, track in tracks.items()}
        states = {name: (item.condition, item.analysis) for name, item in found.items()}
        self.assertEqual(states["base.mp3"], (C.EXCELLENT, "complete"))
        self.assertEqual(states["clean.flac"], (C.EXCELLENT, "complete"))
        self.assertEqual(states["terminal-lyrics.mp3"], (C.NEEDS_REVIEW, "complete"))
        self.assertIn("final MP3 frame is incomplete", found["terminal-lyrics.mp3"].summary)
        self.assertEqual(found["cut-between-frames.mp3"].condition, C.DAMAGED)
        # Cut exactly between two frames it decodes without an error: found by its frame headers, then checked.
        self.assertIn("damaged", found["cut-between-frames.mp3"].codes)
        self.assertEqual(states["partial-last-frame.mp3"], (C.NEEDS_REVIEW, "complete"))
        self.assertEqual(sorted(TrackIntegrityCheck.objects.filter(automatic=True).values_list("track_id", flat=True)),
                         sorted(tracks[n].pk for n in ("terminal-lyrics.mp3", "cut-between-frames.mp3", "flac-damaged.flac",
                                                       "partial-last-frame.mp3", "flac-id3-both.flac")))
        self.assertEqual(states["flac-id3-both.flac"], (C.NEEDS_REVIEW, "complete"))
        self.assertIn("Foreign metadata", found["flac-id3-both.flac"].summary)
        self.assertEqual(found["flac-damaged.flac"].condition, C.DAMAGED)
        for name, item in found.items():
            with self.subTest(name):
                # What the report says is what Track Detail says, and the original findings are kept.
                described = media_review.describe(tracks[name].pk)["condition"]
                self.assertEqual((item.condition, item.summary), (described["status"], described["summary"]))
                self.assertEqual((item.original_condition, item.original_codes, bool(item.qualified_at)),
                                 (item.condition, item.codes, True))
        summary = self.history()["summary"]
        self.assertEqual([summary[k] for k in ("imported", "excellent", "review", "damaged", "unknown", "analyzing")],
                         [7, 2, 3, 2, 0, 0])
        self.assertEqual(self.history()["sessions"]["rows"][0]["state"], "complete")

    def test_the_classes_stay_apart_and_doubt_is_never_read_as_clean(self):
        broken = media_integrity.Report("x", media_integrity.OPERATIONAL_FAILURE, "the tool failed")

        def classed(track):
            self.run_worker()
            item = self.item(track)
            check = TrackIntegrityCheck.objects.filter(track_id=track.pk).first()
            self.assertEqual(item.condition, media_review.describe(track.pk)["condition"]["status"], track.title)
            return item, check

        for name, condition, checked in (
                ("base.mp3", C.EXCELLENT, False), ("clean.flac", C.EXCELLENT, False),
                ("clean.wav", C.EXCELLENT, False), ("clean-aac.m4a", C.EXCELLENT, False),
                ("terminal-lyrics.mp3", C.NEEDS_REVIEW, True), ("partial-last-frame.mp3", C.NEEDS_REVIEW, True),
                ("cut-between-frames.mp3", C.DAMAGED, True), ("junk-tail.mp3", C.NEEDS_REVIEW, True),
                # A stray signature in a file that decodes as a whole: nothing inspects it, as before this release.
                ("sign-tag.mp3", C.EXCELLENT, False)):
            with self.subTest(name):
                item, check = classed(self.case(name, f"as-{name.replace('.', '-')}{Path(name).suffix}"))
                self.assertEqual((item.condition, check is not None), (condition, checked), item.summary)

        with self.subTest("the confirming check cannot be made"), patch.object(media_integrity, "inspect",
                                                                              return_value=broken):
            track = self.case("cut-between-frames.mp3", "check-fails.mp3")
            item, check = classed(track)
            self.assertEqual((item.condition, item.original_condition), (C.UNKNOWN, C.UNKNOWN))
            self.assertIn("Audio may be missing", item.summary)
            # Asking again, and failing again, does not turn it into a clean file.
            media_review.verify(track.pk, self.user)
            item, check = classed(track)
            self.assertEqual((item.condition, check.report["screen"]["codes"]), (C.UNKNOWN, ["frames_missing"]))
        with self.subTest("and once it can"):
            media_review.verify(track.pk, self.user)
            item, check = classed(track)
            self.assertEqual((item.condition, item.original_condition, "screen" in check.report),
                             (C.DAMAGED, C.UNKNOWN, False))
        with self.subTest("the analyzer stops in the middle of every attempt"):
            with patch.object(media_integrity, "inspect", side_effect=SystemExit):
                track = self.case("cut-between-frames.mp3", "stops.mp3")
                for _ in range(integrity_checks.MAX_ATTEMPTS + 1):
                    with contextlib.suppress(SystemExit):
                        self.run_worker()
            item, check = classed(track)
            self.assertEqual((item.condition, check.report["status"]), (C.UNKNOWN, media_integrity.OPERATIONAL_FAILURE))
        with self.subTest("the screen itself cannot read the file"), patch.object(media_integrity, "missing_audio",
                                                                                return_value=broken):
            item, check = classed(self.case("cut-between-frames.mp3", "unscreened.mp3"))
            self.assertEqual((item.condition, check is not None), (C.DAMAGED, True))
            item, check = classed(self.case("base.mp3", "unscreened-clean.mp3"))
            self.assertEqual((item.condition, check is not None), (C.EXCELLENT, True))
        with self.subTest("a replaced file is not doubted for the old one"), patch.object(media_integrity, "inspect",
                                                                                        return_value=broken):
            track = self.case("cut-between-frames.mp3", "replaced.mp3")
            classed(track)
            shutil.copyfile(self.cases / "base.mp3", track.filepath)
            self.assertNotIn("Audio may be missing", media_review.describe(track.pk)["condition"]["summary"])

    def test_flac_that_does_not_match_its_own_header(self):
        from library.tests.test_native_flac import edit, flac
        for label, change, code in (("checksum", {"md5": b"\x01" * 16}, "flac_mismatch"),
                                    ("length", {"samples": 44100 * 1 + 5}, "flac_short")):
            with self.subTest(label):
                path = self.dir / f"{label}.flac"
                flac(path, seconds=1)
                track = self.imported(f"{label}.flac", edit(path, **change).read_bytes())
                self.run_worker()
                item = self.item(track)
                self.assertIn(code, item.codes)
                self.assertEqual(item.condition, C.DAMAGED if code == "flac_short" else C.NEEDS_REVIEW)
                self.assertEqual(self.history(finding=code)["total"], 1)

    def test_nothing_known_is_not_damage(self):
        track = self.imported("unknown.flac")
        with self.failing("unexpected", "the analyzer broke"):
            for _ in range(8):
                self.run_worker()
                TrackAnalysisJob.objects.update(next_attempt_at=timezone.now())
        item = self.item(track)
        self.assertEqual((item.analysis, item.condition, item.original_condition), ("failed", C.UNKNOWN, C.UNKNOWN))

    def test_waiting_retrying_and_interrupted_analysis_is_analyzing(self):
        track = self.imported("wait.flac")
        upload_history.reconcile()
        self.assertEqual((self.item(track).condition, self.item(track).qualified_at), (C.ANALYZING, None))
        with self.failing("unexpected"):
            self.run_worker()                                    # fails, and waits for another try
        self.assertEqual((self.item(track).analysis, self.item(track).condition), ("pending", C.ANALYZING))
        TrackAnalysisJob.objects.update(state="running", started_at=timezone.now())      # killed in the middle
        self.run_worker()
        TrackAnalysisJob.objects.update(next_attempt_at=timezone.now())
        self.run_worker()
        item = self.item(track)
        self.assertEqual((item.analysis, item.condition, item.original_condition), ("complete", C.EXCELLENT, C.EXCELLENT))

    def test_hidden_track_from_the_envelope_just_written(self):
        hidden = self.imported("hidden.flac", _song_with_gap(self.dir / "g.flac").read_bytes())
        quiet = self.imported("quiet.flac", _song_with_gap(self.dir / "q.flac", gap=5).read_bytes())
        with patch.object(hidden_track_detection, "load_envelope",
                          side_effect=AssertionError("the waveform was read back")):
            self.run_worker()
        item = self.item(hidden)
        self.assertEqual((item.hidden_state, item.condition), (H.FOUND, C.EXCELLENT))
        span = item.hidden["spans"][0]
        self.assertAlmostEqual(span["gap_start"], 65, delta=1)
        self.assertAlmostEqual(span["resumed_at"], 87, delta=1)
        self.assertEqual((item.hidden["version"], item.hidden["verified"], item.hidden["settings"]["min_silence_seconds"]),
                         (1, True, 20.0))
        self.assertTrue(audio_identity.same_witness(item.hidden["source"], audio_identity.stat_source(hidden.filepath)))
        self.assertEqual(self.item(quiet).hidden_state, H.NONE)
        track = Track.objects.get(pk=hidden.pk)
        self.assertFalse(track.ready2air)
        self.assertFalse(MediaReview.objects.exists())
        self.assertEqual(self.history(hidden="found")["rows"][0]["hidden_spans"], item.hidden["spans"])
        # Read from the file, the same answer; and an unchanged file is not scanned again.
        UploadItem.objects.filter(pk=item.pk).update(checked_at=None)
        with patch.object(hidden_track_detection, "scan_envelope", side_effect=AssertionError("scanned twice")):
            upload_history.reconcile()
        self.assertEqual(self.item(hidden).hidden, item.hidden)

    def test_hidden_track_in_a_range_verified_file_and_in_mono(self):
        from mutagen.id3 import ID3, TIT2
        flac = self.dir / "range.flac"
        _song_with_gap(flac)
        tag = self.dir / "id3.tag"
        id3 = ID3()
        id3.add(TIT2(encoding=3, text="Wrapped"))
        id3.save(str(tag))
        wrapped = self.imported("wrapped.flac", tag.read_bytes() + flac.read_bytes() + fixtures.id3v1())
        fixtures.ff("-i", flac, "-ac", 1, self.dir / "mono.flac")
        mono = self.imported("mono.flac", (self.dir / "mono.flac").read_bytes())
        self.run_worker()
        self.assertTrue(waveform_cache.validate(Track.objects.get(pk=wrapped.pk)).range_verified)
        for track in (wrapped, mono):
            item = self.item(track)
            self.assertEqual((item.hidden_state, item.hidden["verified"]), (H.FOUND, True), track.title)
            self.assertAlmostEqual(item.hidden["spans"][0]["resumed_at"], 87, delta=1)
        self.assertEqual(self.item(wrapped).condition, C.NEEDS_REVIEW)          # both facts, side by side

    def test_detection_switched_off(self):
        UploadConfig.load()
        UploadConfig.objects.update(hidden_track_detection=False)
        track = self.imported("off.flac", _song_with_gap(self.dir / "g.flac").read_bytes())
        with patch.object(hidden_track_detection, "scan_envelope", side_effect=AssertionError("it is off")):
            self.run_worker()
        self.assertEqual((self.item(track).hidden_state, self.item(track).original_hidden_state), (H.DISABLED, H.DISABLED))

    def test_a_waveform_of_another_file_says_nothing_about_hidden_tracks(self):
        track = self.imported("changed.flac")
        self.run_worker()
        _audio(Path(track.filepath), freq=700)
        UploadItem.objects.update(checked_at=None, hidden_state=H.PENDING, hidden={})
        upload_history.reconcile()
        self.assertEqual((self.item(track).hidden_state, self.item(track).hidden), (H.UNAVAILABLE, {}))

    def test_a_replaced_file_updates_what_is_current_and_keeps_what_was_found(self):
        track = self.case("cut-between-frames.mp3")
        self.run_worker()
        shutil.copyfile(self.cases / "base.mp3", track.filepath)
        self.post(track)
        self.run_worker()
        item = self.item(track)
        self.assertEqual((item.condition, item.original_condition), (C.EXCELLENT, C.DAMAGED))
        self.assertIn("damaged", item.original_codes)
        row = self.row(track)
        self.assertEqual((row["condition"], row["original"]["condition_label"]), ("excellent", "Damaged"))

    def test_decisions_and_deletion_show_without_rewriting_history(self):
        track = self.case("cut-between-frames.mp3")
        self.run_worker()
        described = media_review.describe(track.pk)
        media_review.decide(track.pk, "accept", user=self.user, token=described["token"])
        row = self.row(track)
        self.assertEqual((row["condition"], row["disposition_label"], row["disposition_stale"]),
                         ("damaged", "Accepted as-is", False))
        os.utime(track.filepath, ns=(1, 1))
        self.assertTrue(self.row(track)["disposition_stale"])
        media_review.decide(track.pk, "hold", user=self.user, token=media_review.describe(track.pk)["token"], need="replace")
        self.assertEqual(self.row(track)["disposition_label"], "On Hold")
        self.assertEqual(self.history(disposition="held")["total"], 1)
        MediaReview.objects.all().delete()
        MediaRemediation.objects.create(track_id=track.pk, kind="replace", state="completed", folder=uuid.uuid4().hex,
                                        created_at=timezone.now(), finished_at=timezone.now())
        self.assertEqual(self.row(track)["disposition_label"], "Replaced")
        Track.objects.get(pk=track.pk).delete()
        row = self.row(track)
        self.assertEqual((row["track_id"], row["disposition_label"], row["artist"], row["condition"]),
                         (None, "Track deleted", self.item(track).artist_name, "damaged"))
        self.assertEqual((self.history()["summary"]["deleted"], self.history(disposition="deleted")["total"]), (1, 1))
        upload_history.reconcile()                               # nothing left to look at
        self.assertEqual(self.history()["summary"]["analyzing"], 0)

    def test_qualification_and_the_report_decode_nothing(self):
        track = self.imported("plain.flac")
        self.run_worker()
        UploadItem.objects.update(checked_at=None)
        boom = AssertionError("audio was read")
        from library.services import media_integrity
        with patch.object(audio_identity.subprocess, "run", side_effect=boom), \
                patch.object(audio_identity.subprocess, "Popen", side_effect=boom), \
                patch.object(media_integrity, "inspect", side_effect=boom):
            self.assertEqual(upload_history.reconcile(), 1)
        jobs = list(TrackAnalysisJob.objects.values()), list(TrackIntegrityCheck.objects.values())
        rows = list(UploadItem.objects.values()), self.full_row(track)
        with patch.object(waveform_cache, "read", side_effect=boom), \
                patch.object(hidden_track_detection, "load_envelope", side_effect=boom), \
                patch.object(audio_identity.subprocess, "run", side_effect=boom):
            self.history(options="1")
            self.export("full")
            self.export("adds", ready="any")
        self.assertEqual((list(TrackAnalysisJob.objects.values()), list(TrackIntegrityCheck.objects.values())), jobs)
        self.assertEqual((list(UploadItem.objects.values()), self.full_row(track)), rows)

    def test_a_fault_in_the_history_does_not_stop_analysis(self):
        track = self.imported("survives.flac")
        with patch.object(upload_history, "qualify", side_effect=RuntimeError("broken")), \
                self.assertLogs("library.services.upload_history", "WARNING"):
            self.run_worker()
        self.assertEqual(TrackAnalysisJob.objects.get(track_id=track.pk).state, "completed")


class ReportTests(_History):
    def setUp(self):
        super().setUp()
        self.tracks = [self.imported(f"{artist} - {title}.mp3", b"%d" % n) for n, (artist, title) in enumerate((
            ("Charlie", "Zebra"), ("alpha", "Mango"), ("Bravo", "Apple")))]

    def names(self, **query):
        return [row["artist"] for row in self.history(**query)["rows"]]

    def test_search_sort_filter_and_pages(self):
        self.assertEqual(self.names(), ["Bravo", "alpha", "Charlie"])
        self.assertEqual(self.names(sort="artist"), ["alpha", "Bravo", "Charlie"])
        self.assertEqual(self.names(sort="-title"), ["Charlie", "alpha", "Bravo"])
        self.assertEqual(self.names(sort="nonsense"), self.names())
        self.assertEqual(self.names(q="mang"), ["alpha"])
        self.assertEqual(self.names(format="flac"), [])
        self.assertEqual(self.names(category=self.category.code, sort="artist"), ["alpha", "Bravo", "Charlie"])
        Track.objects.filter(pk=self.tracks[0].pk).update(ready2air=True)
        self.assertEqual(self.names(ready="yes"), ["Charlie"])
        today = timezone.localdate()
        self.assertEqual(len(self.names(date_from=today.isoformat(), date_to=today.isoformat())), 3)
        self.assertEqual(self.names(date_to=(today - timedelta(days=1)).isoformat()), [])
        self.assertEqual(self.client.get("/api/reports/uploads/", {"date_from": "soon"}).status_code, 400)
        self.assertEqual(self.client.get("/api/reports/uploads/", {"session": "x"}).status_code, 400)
        with patch.object(upload_report, "PAGE_SIZE", 2):
            data = self.history(sort="artist", page=2)
        self.assertEqual((data["pages"], data["page"], [row["artist"] for row in data["rows"]]), (2, 2, ["Charlie"]))
        self.assertIn(self.category.code, self.history(options=1)["options"]["categories"])

    def test_the_queries_do_not_grow_with_the_rows(self):
        def count():
            with CaptureQueriesContext(connection) as seen:
                self.history()
            return len(seen)
        before = count()
        session = UploadSession.objects.first()
        now = timezone.now()
        UploadItem.objects.bulk_create([UploadItem(session=session, position=100 + n, created_at=now, original_filename="x",
                                                   result=R.FAILED) for n in range(300)])
        self.assertEqual(count(), before)

    def test_full_report_csv(self):
        Track.objects.filter(pk=self.tracks[0].pk).update(title="=HYPERLINK(\"evil\")", year=1999)
        self.send([("bad.txt", b"x")])
        name, rows = self.export("full")
        self.assertRegex(name, r'upload-report-\d{4}-\d\d-\d\d\.csv')
        self.assertEqual(len(rows), 4)
        first = rows[0]
        self.assertEqual(first["Title"], "'=HYPERLINK(\"evil\")")
        self.assertEqual((first["Artist"], first["Year"], first["Track ID"]), ("Charlie", "1999", str(self.tracks[0].pk)))
        self.assertEqual(rows[-1]["Import result"], "Rejected")
        self.assertEqual(list(first), list(upload_report.FULL_HEADERS))
        session = str(UploadSession.objects.order_by("pk").first().key)
        name, rows = self.export("full", session=session)
        self.assertIn(f"-session-{UploadSession.objects.order_by('pk').first().pk}.csv", name)
        self.assertEqual(len(rows), 1)
        day = timezone.localdate().isoformat()
        self.assertIn(f"upload-report-{day}-to-{day}.csv", self.export("full", date_from=day, date_to=day)[0])

    def test_music_adds_csv(self):
        Track.objects.filter(pk__in=[self.tracks[0].pk, self.tracks[1].pk]).update(ready2air=True)
        from library.models import CategoryKind
        imaging, _ = CategoryKind.objects.get_or_create(code="imaging", defaults={"name": "Imaging"})
        sweepers = Category.objects.create(code="SWEEP", name="Sweepers", kind=imaging)
        Track.objects.filter(pk=self.tracks[1].pk).update(category=sweepers)
        name, rows = self.export("adds")
        self.assertIn("music-adds-", name)
        self.assertEqual([row["Artist"] for row in rows], ["Charlie"])
        self.assertEqual(list(rows[0]), list(upload_report.ADDS_HEADERS))
        self.assertNotIn(str(self.library), json.dumps(rows))
        Track.objects.get(pk=self.tracks[1].pk).additional_categories.add(self.category)      # also music
        self.assertEqual([row["Artist"] for row in self.export("adds")[1]], ["alpha", "Charlie"])
        self.assertEqual(len(self.export("adds", ready="any")[1]), 3)
        self.assertEqual([row["Artist"] for row in self.export("adds", ready="no")[1]], ["Bravo"])

    def test_deleting_reports_deletes_nothing_else(self):
        track = self.tracks[0]
        session = self.item(track).session
        MediaReview.objects.create(track=track, decision="held", need="repair", created_at=timezone.now(),
                                   ready_before=False, ready_after=False)
        PlayEvent.objects.create(track=track, started_at=timezone.now(), track_title="t", track_artist="a")

        def delete(*ids):
            answer = self.client.post("/api/reports/uploads/delete/", data=json.dumps({"sessions": list(ids)}),
                                      content_type="application/json")
            self.assertEqual(answer.status_code, 200, answer.content)
            return answer.json()
        # Still being analyzed: its results have somewhere to go.
        self.assertEqual(delete(session.pk), {"deleted": [], "refused": [session.pk]})
        self.run_worker()
        UploadItem.objects.update(condition=C.UNKNOWN)     # as when every retry of the analysis has been used up
        arriving = self.register(["later.mp3"])
        arriving = UploadSession.objects.get(key=arriving)
        jobs = list(TrackAnalysisJob.objects.values_list("pk", flat=True))
        others = [s.pk for s in UploadSession.objects.exclude(pk=arriving.pk)]
        self.assertEqual(delete(*others, arriving.pk), {"deleted": others, "refused": [arriving.pk]})
        self.assertEqual((UploadSession.objects.count(), UploadItem.objects.count()), (1, 1))
        self.assertEqual(Track.objects.count(), 3)
        self.assertTrue(all(Path(t.filepath).exists() for t in self.tracks))
        self.assertEqual(MediaReview.objects.filter(current=True, decision="held").count(), 1)
        self.assertEqual(PlayEvent.objects.count(), 1)
        self.assertEqual(list(TrackAnalysisJob.objects.values_list("pk", flat=True)), jobs)
        self.assertEqual(self.client.get("/api/reports/uploads/delete/").status_code, 405)


class BulkTests(_History):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.cases = Path(folder.name)
        fixtures.build(cls.cases)

    def setUp(self):
        super().setUp()
        self.number = 0
        # The deletion authority keeps audio that changed in the last minute; these files were just made.
        self.enterContext(patch.object(track_deletion, "SOURCE_FRESHNESS_GRACE_SECONDS", 0))

    def damaged(self):
        self.number += 1
        body = (self.cases / "cut-between-frames.mp3").read_bytes()
        return self.imported(f"Damaged {self.number}.mp3", body)

    def post_step(self, step, body, client=None, status=200):
        with self.captureOnCommitCallbacks(execute=True):
            answer = (client or self.client).post(f"/api/tracks/bulk-remediation/{step}/", data=json.dumps(body),
                                                  content_type="application/json")
        self.assertEqual(answer.status_code, status, answer.content)
        return answer.json()

    def preview(self, action, *tracks):
        return self.post_step("preview", {"action": action, "ids": [t.pk for t in tracks]})["tracks"]

    def apply(self, action, rows, **extra):
        tokens = [row["token"] for row in rows if row["eligible"]]
        return self.post_step("apply", {"action": action, "tokens": tokens, "count": len(tokens), **extra})["results"]

    def test_only_confirmed_damage_and_nothing_referenced_or_on_air(self):
        free, listed, slotted, loaded, queued, scheduled, carted, accepted, needs = [self.damaged() for _ in range(9)]
        shutil.copyfile(self.cases / "terminal-lyrics.mp3", needs.filepath)
        healthy = self.imported("healthy.flac")
        self.run_worker()
        PlaylistItem.objects.create(playlist=Playlist.objects.create(name="Morning"), track=listed, position=1)
        RotationSlot.objects.create(rotation=Rotation.objects.create(name="Clock"), track=slotted, position=1)
        self.engine(decks={"A": {"track_id": loaded.pk}, "B": None}, queue=[{"track_id": queued.pk}])
        now = timezone.localtime() + timedelta(hours=2)
        log = PlaylistLog.objects.create(date=now.date(), hour=now.hour)
        LogItem.objects.create(playlist_log=log, position=1, track=scheduled, scheduled_time=now)
        FXCart.objects.create(name="cart", filepath=carted.filepath)
        media_review.decide(accepted.pk, "accept", user=self.user, token=media_review.describe(accepted.pk)["token"])
        unknown = self.imported("unchecked.flac")
        tracks = [free, listed, slotted, loaded, queued, scheduled, carted, accepted, needs, healthy, unknown]
        rows = {row["track_id"]: row for row in self.preview("delete", *tracks)}
        self.assertEqual([t.pk for t in tracks if rows[t.pk]["eligible"]], [free.pk])
        for track, said in ((listed, "playlist 'Morning'"), (slotted, "'Clock'"), (loaded, "loaded on a playback deck"),
                            (queued, "upcoming queue"), (scheduled, "current or upcoming log hour"),
                            (carted, "sound effects cart"), (accepted, "accepted it as-is"), (needs, "Needs Review"),
                            (healthy, "Excellent"), (unknown, "Analyzing")):
            self.assertIn(said, "; ".join(rows[track.pk]["reasons"]), track.title)
            self.assertEqual(rows[track.pk]["token"], "")
        PlayEvent.objects.create(track=free, started_at=timezone.now() - timedelta(days=1), ended_at=timezone.now(),
                                 track_title=free.title, track_artist="a")
        results = self.apply("delete", list(rows.values()))
        self.assertEqual([(r["track_id"], r["outcome"]) for r in results], [(free.pk, "done")])
        self.assertFalse(Track.objects.filter(pk=free.pk).exists())
        self.assertEqual(Track.objects.count(), len(tracks) - 1)
        # ("pending" here only because a TestCase never commits; the browser test sees the finished answer.)
        self.assertIn(results[0]["cleanup"], ("removed", "pending"), results)
        self.assertFalse(Path(free.filepath).exists())
        self.assertFalse((self.waves / f"{free.pk}.json").exists())
        self.assertEqual(PlayEvent.objects.get().track_title, free.title)
        self.assertEqual(UploadItem.objects.get(track_id=free.pk).title, free.title)
        self.assertTrue(SystemEvent.objects.filter(detail__action="bulk_damaged_delete").exists())

    def test_what_changed_after_the_preview_is_left_alone_and_others_still_go(self):
        repaired, scheduled, good, gone = [self.damaged() for _ in range(4)]
        self.run_worker()
        rows = self.preview("delete", repaired, scheduled, good, gone)
        self.assertTrue(all(row["eligible"] for row in rows), rows)
        shutil.copyfile(self.cases / "base.mp3", repaired.filepath)       # repaired, not yet analyzed again
        self.engine(queue=[{"track_id": scheduled.pk}])
        Track.objects.get(pk=gone.pk).delete()
        results = {r["track_id"]: r for r in self.apply("delete", rows)}
        self.assertEqual([results[t.pk]["outcome"] for t in (repaired, scheduled, good, gone)],
                         ["blocked", "blocked", "done", "blocked"])
        self.assertIn("not confirmed damaged", results[repaired.pk]["message"])
        self.assertTrue(Path(repaired.filepath).exists())
        self.assertEqual(Track.objects.count(), 2)
        # Nothing runs twice.
        self.assertEqual({r["outcome"] for r in self.apply("delete", rows)}, {"blocked"})

    def test_a_repair_in_progress_and_storage_that_is_not_there(self):
        track, lost = self.damaged(), self.damaged()
        self.run_worker()
        MediaRemediation.objects.create(track_id=track.pk, kind="replace", state="ready", folder=uuid.uuid4().hex,
                                        created_at=timezone.now())
        self.assertIn("in progress", "; ".join(self.preview("delete", track)[0]["reasons"]))
        folder = Path(lost.filepath).parent
        folder.rename(folder.with_name("unmounted"))
        self.assertIn("storage", "; ".join(self.preview("delete", lost)[0]["reasons"]))

    def test_a_missing_file_can_be_deleted_when_its_storage_is_there(self):
        track, other = self.damaged(), self.damaged()
        self.run_worker()
        os.unlink(track.filepath)
        rows = self.preview("delete", track)
        self.assertEqual((rows[0]["eligible"], rows[0]["condition"]), (True, "damaged"), rows)
        self.assertEqual(self.apply("delete", rows)[0]["outcome"], "done")
        self.assertTrue(Track.objects.filter(pk=other.pk).exists())

    def test_bulk_hold(self):
        one, two = self.damaged(), self.damaged()
        self.run_worker()
        Track.objects.filter(pk__in=(one.pk, two.pk)).update(ready2air=True)
        rows = self.preview("hold", one, two)
        results = self.apply("hold", rows, need="repair", reason="batch")
        self.assertEqual([r["outcome"] for r in results], ["done", "done"], results)
        self.assertEqual(list(MediaReview.objects.filter(current=True).values_list("decision", "need", "reason")),
                         [("held", "repair", "batch")] * 2)
        self.assertFalse(Track.objects.filter(ready2air=True).exists())
        self.assertIn("already held", self.preview("hold", one)[0]["reasons"][0])
        self.assertTrue(self.preview("delete", one)[0]["eligible"])

    def test_selecting_all_that_match_a_filter(self):
        damaged = [self.damaged(), self.damaged()]
        healthy = self.imported("healthy.flac")
        self.run_worker()
        ids = [t.pk for t in damaged]
        answer = self.post_step("select", {"selection": {"upload_filters": {"condition": "damaged"}}})
        self.assertEqual((answer["ids"], answer["total"]), (ids, 2))
        self.assertEqual(sorted(self.post_step("select", {"selection": {"upload_filters": {}}})["ids"]), [*ids, healthy.pk])
        for finding in ("damaged", media_review.CONFIRMED):
            with self.subTest(finding):
                answer = self.post_step("select", {"selection": {"review_filters": {"finding": finding}}})
                self.assertEqual(answer["ids"], ids)
                listed = self.client.get("/api/tracks/media-review/", {"finding": finding}).json()
                self.assertEqual(sorted(t["id"] for t in listed["tracks"]), ids)
        self.post_step("select", {"selection": {}}, status=400)
        self.post_step("select", {"selection": {"review_filters": {"state": "anything"}}}, status=400)
        with patch.object(bulk_remediation, "SELECTION_MAX", 1):
            self.post_step("select", {"selection": {"upload_filters": {}}}, status=400)

    def test_authority_counts_and_tokens(self):
        track = self.damaged()
        self.run_worker()
        rows = self.preview("delete", track)
        token = rows[0]["token"]
        self.post_step("apply", {"action": "delete", "tokens": [token], "count": 2}, status=409)
        self.post_step("apply", {"action": "hold", "tokens": [token], "count": 1}, status=409)
        self.post_step("apply", {"action": "delete", "tokens": [token + "x"], "count": 1}, status=409)
        self.post_step("apply", {"action": "delete", "tokens": [token] * 11, "count": 11}, status=400)
        self.post_step("preview", {"action": "delete", "ids": list(range(1, 40))}, status=400)
        other = Client()
        other.force_login(User.objects.create_superuser("second", "second@example.invalid", "pw"))
        self.post_step("apply", {"action": "delete", "tokens": [token], "count": 1}, client=other, status=409)
        nobody = Client()
        nobody.force_login(User.objects.create_user("plain", password="pw"))
        for step, body in (("preview", {"action": "delete", "ids": [track.pk]}),
                           ("apply", {"action": "delete", "tokens": [token], "count": 1})):
            answer = nobody.post(f"/api/tracks/bulk-remediation/{step}/", data=json.dumps(body), content_type="application/json")
            self.assertIn(answer.status_code, (302, 403), step)
        self.assertTrue(Track.objects.filter(pk=track.pk).exists())
        self.assertContains(self.client.get("/library/reconciliation/"), "rvBulk")


class RestoresOverContentTypes:
    """For a class with ``serialized_rollback``, in any run. An earlier class that flushed leaves content types behind,
    recreated under new keys, and restoring the migrated rows over them is a duplicate key."""

    @classmethod
    def _fixture_setup(cls):
        ContentType.objects.all().delete()
        ContentType.objects.clear_cache()
        super()._fixture_setup()


class ConcurrentUploadTests(RestoresOverContentTypes, TransactionTestCase):
    serialized_rollback = True        # leaves the database as the browser tests, which run after it, expect it

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(override_settings(LIBRARY_ROOT=folder.name, SECURE_SSL_REDIRECT=False))
        from library.models import CategoryKind
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category = Category.objects.create(code="CONC", name="Concurrent", kind=kind)
        self.user = User.objects.create_superuser("op", "op@example.invalid", "pw")

    def test_the_same_batch_sent_twice_at_once(self):
        key = uuid.uuid4()
        upload_history.register(self.user, [(f"{n}.mp3", 1) for n in range(6)], key=key)
        answers = []

        def send():
            client = Client()
            client.force_login(self.user)
            try:
                answers.append(client.post("/api/library/upload/", {
                    "category_id": self.category.pk, "upload_session": str(key), "positions": list(range(6)),
                    "files": [SimpleUploadedFile(f"{n}.mp3", b"%d" % n) for n in range(6)]}).json())
            finally:
                connection.close()
        threads = [threading.Thread(target=send) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual([all(r["ok"] for r in a["results"]) for a in answers], [True, True], answers)
        self.assertEqual((Track.objects.count(), UploadItem.objects.filter(result=R.IMPORTED).count()), (6, 6))

    def test_different_operators_at_the_same_time(self):
        other = User.objects.create_superuser("second", "second@example.invalid", "pw")
        keys = {self.user: uuid.uuid4(), other: uuid.uuid4()}
        for user, key in keys.items():
            upload_history.register(user, [(f"{n}.mp3", 1) for n in range(6)], key=key)
        answers = []

        def send(user, key):
            client = Client()
            client.force_login(user)
            try:
                answers.append(client.post("/api/library/upload/", {
                    "category_id": self.category.pk, "upload_session": str(key), "positions": list(range(6)),
                    "files": [SimpleUploadedFile(f"{n}.mp3", f"{user.username} {n}".encode()) for n in range(6)]}).json())
            finally:
                connection.close()
        threads = [threading.Thread(target=send, args=pair) for pair in keys.items()]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual([all(r["ok"] for r in a["results"]) for a in answers], [True, True], answers)
        # Same names, neither overwrote the other: twelve files, each with its own content.
        paths = list(Track.objects.values_list("filepath", flat=True))
        self.assertEqual((len(paths), len({Path(path).read_bytes() for path in paths})), (12, 12))
        self.assertEqual(sorted(UploadSession.objects.values_list("uploaded_by_name", flat=True)), ["op", "second"])
