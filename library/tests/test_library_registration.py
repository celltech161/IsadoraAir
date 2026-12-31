"""Registering unregistered files from Library Reconciliation: in place, checked twice, never twice. Generated audio only."""
import os
import subprocess
import threading
import time
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase, override_settings

from library.models import Album, Track, UploadItem, UploadSession
from library.services import library_registration, library_reconciliation as reconciliation, media_publication, media_review
from library.tests.test_library_reconciliation_b import _ReconFixture

PREVIEW, APPLY = "/api/tracks/reconciliation/register/preview/", "/api/tracks/reconciliation/register/apply/"


class _Registration(_ReconFixture):
    def audio(self, rel, **tags):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "aevalsrc=0.5*sin(2*PI*440*t):d=3:s=44100", "-ac", "2",
                        *[x for k, v in tags.items() for x in ("-metadata", f"{k}={v}")], str(path)], check=True)
        return path

    def scanned(self):
        self.report = reconciliation.run_scan()
        return self.report

    def ids(self, *rels):
        return [f["id"] for rel in rels for f in self.of(self.report, "unregistered") if f["file"]["rel"] == rel]

    def ask(self, url, body, status=200, client=None):
        answer = (client or self.client).post(url, body, content_type="application/json")
        self.assertEqual(answer.status_code, status, answer.content)
        return answer.json()

    def preview(self, *rels, status=200):
        return self.ask(PREVIEW, {"scan_id": self.report["scan_id"], "finding_ids": self.ids(*rels)}, status)

    @staticmethod
    def values(shown, **changes):
        return {f["finding"]: {**{k: f[k] for k in ("title", "artist", "album", "genre", "year", "category")}, **changes}
                for f in shown["files"] if "error" not in f}

    def register(self, *rels, status=200, **changes):
        shown = self.preview(*rels)
        return self.ask(APPLY, {"token": shown["token"], "files": self.values(shown, **changes)}, status)

    def listed(self):
        answer = self.client.get("/api/tracks/reconciliation/findings/?type=unregistered").json()
        return [f["file"]["rel"] for f in answer["items"]]


class RegistrationTests(_Registration, TestCase):
    def test_a_file_becomes_a_track_where_it_is(self):
        path = self.audio("ROCK/Some Band - A Song.flac", title="Real title", artist="Real artist", album="An album", year="1987")
        self.audio("POP/other.mp3")
        self.scanned()
        before = path.read_bytes(), os.stat(path)
        shown = self.preview("ROCK/Some Band - A Song.flac")
        self.assertEqual(before[1], os.stat(path))
        self.assertFalse(Track.objects.exists() or UploadSession.objects.exists())
        file = shown["files"][0]
        self.assertEqual((file["title"], file["artist"], file["album"], file["year"], file["category"], file["format"], file["notes"]),
                         ("Real title", "Real artist", "An album", 1987, self.rock.pk, "flac", []))
        with self.captureOnCommitCallbacks(execute=True):
            done = self.ask(APPLY, {"token": shown["token"], "files": self.values(shown, title="My title", category=self.pop.pk)})
        track = Track.objects.get()
        self.assertEqual((done["registered"], done["results"][0]["track_id"]), (1, track.pk))
        self.assertEqual((track.filepath, track.title, track.artist.name, track.category, track.ready2air, track.uploaded_by),
                         (str(path), "My title", "Real artist", self.pop, False, self.admin))
        self.assertEqual((path.read_bytes(), os.stat(path)), before)
        item = UploadItem.objects.get()
        self.assertEqual((item.result, item.track_id, item.session.source, item.session.uploaded_by),
                         ("imported", track.pk, "register", self.admin))
        self.assertIn(f"session={item.session.key}", done["history"])
        self.assertEqual(self.listed(), ["POP/other.mp3"])           # without another scan
        summary = self.client.get("/api/tracks/reconciliation/").json()["report"]["counts"]
        self.assertEqual(summary["unregistered"], 1)
        from monitoring.models import SystemEvent
        self.assertTrue(SystemEvent.objects.filter(detail__action="reconciliation.register", detail__outcome="applied").exists())

    def test_the_background_analysis_and_media_review(self):
        path = self.audio("ROCK/good.flac")
        bad = self.audio("ROCK/bad.flac")
        bad.write_bytes(bad.read_bytes()[:-9000])
        self.scanned()
        self.register("ROCK/good.flac", "ROCK/bad.flac")
        with override_settings(TRACK_ANALYSIS_BACKEND="d4p"):
            call_command("analyze_tracks", stdout=StringIO())
        good = Track.objects.get(filepath=str(path))
        self.assertEqual((good.analysis_job.state, good.ready2air), ("completed", False))
        self.assertIsNotNone(good.next_start_seconds)
        broken = Track.objects.get(filepath=str(bad))
        self.assertEqual((broken.analysis_job.state, broken.ready2air), ("failed", False))
        self.assertIn(broken.pk, [t["id"] for t in media_review.listing()["tracks"]])

    def test_several_each_with_its_own_answer(self):
        for name in "abc":
            self.audio(f"ROCK/{name}.flac")
        self.scanned()
        shown = self.preview("ROCK/a.flac", "ROCK/b.flac", "ROCK/c.flac")
        (self.root / "ROCK/b.flac").unlink()
        values = self.values(shown)
        values[self.ids("ROCK/c.flac")[0]]["title"] = " "
        done = self.ask(APPLY, {"token": shown["token"], "files": values})
        self.assertEqual([r.get("error") for r in done["results"]],
                         [None, "The file is no longer there.", "A title and an artist are required."])
        self.assertEqual(list(UploadItem.objects.order_by("position").values_list("result", flat=True)), ["imported", "rejected", "rejected"])
        self.assertIsNotNone(UploadSession.objects.get().closed_at)
        self.assertEqual(sorted(self.listed()), ["ROCK/b.flac", "ROCK/c.flac"])       # these stay

    def test_what_changed_or_is_not_free_any_more(self):
        path = self.audio("ROCK/x.flac")
        self.scanned()

        def refused(words):
            self.assertIn(words, self.preview("ROCK/x.flac")["files"][0]["error"])
            self.assertIsNone(self.preview("ROCK/x.flac")["token"])
        info = path.stat()
        shown = self.preview("ROCK/x.flac")
        with mock.patch.object(reconciliation, "FRESH_SECONDS", 60):
            refused("may still be arriving")
        with mock.patch.object(media_publication, "blocked", return_value="a delivery of this file is not settled"):
            refused("not settled")
        with mock.patch.object(reconciliation, "_protection_predicates", return_value=(lambda *a: "Active Messages", lambda t: None)):
            refused("Active Messages")
        with open(path, "r+b") as f:                                 # same size and time
            f.write(b"XXXX")
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        refused("changed since the scan")
        done = self.ask(APPLY, {"token": shown["token"], "files": self.values(shown)})
        self.assertIn("changed since the scan", done["results"][0]["error"])
        self.assertFalse(Track.objects.exists())

    def test_symbolic_links_do_not_lead_outside(self):
        path = self.audio("ROCK/x.flac")
        self.scanned()
        shown = self.preview("ROCK/x.flac")
        outside = self.base / "outside"
        outside.mkdir()
        os.rename(path, outside / "x.flac")
        for link, target in ((path, outside / "x.flac"), (self.root / "ROCK", outside)):
            if link.name == "ROCK":
                path.unlink()
                link.rmdir()
            link.symlink_to(target)
            done = self.ask(APPLY, {"token": shown["token"], "files": self.values(shown)})
            self.assertIn("not at a plain path", done["results"][0]["error"])
        self.assertFalse(Track.objects.exists())

    def test_requests_that_are_not_from_a_preview(self):
        self.audio("ROCK/x.flac")
        self.audio("ROCK/y.flac")
        self.scanned()
        shown = self.preview("ROCK/x.flac")
        values = self.values(shown)
        good = {"token": shown["token"], "files": values}
        self.ask(APPLY, {**good, "token": shown["token"][:-3] + "abc"}, 400)
        self.ask(APPLY, {**good, "files": {self.ids("ROCK/y.flac")[0]: next(iter(values.values()))}}, 400)
        self.ask(APPLY, {**good, "files": {}}, 400)
        self.ask(APPLY, [1], 400)
        self.ask(PREVIEW, {"scan_id": self.report["scan_id"], "finding_ids": ["../../etc/passwd"]}, 400)
        self.ask(PREVIEW, {"scan_id": self.report["scan_id"], "finding_ids": []}, 400)
        self.ask(PREVIEW, {"scan_id": "another", "finding_ids": self.ids("ROCK/x.flac")}, 409)
        other = get_user_model().objects.create_superuser("other", "o@example.invalid", "pw")
        client = Client()
        client.force_login(other)
        self.ask(APPLY, good, 403, client)
        plain = Client()
        plain.force_login(get_user_model().objects.create_user("plain"))
        for url in (PREVIEW, APPLY):
            self.assertEqual(plain.post(url, good, content_type="application/json").status_code, 403)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.admin)
        self.assertEqual(strict.post(APPLY, good, content_type="application/json").status_code, 403)
        with mock.patch.object(library_registration, "TOKEN_MAX_AGE_SECONDS", -1):
            self.ask(APPLY, good, 409)
        for bad in ({"category": None}, {"category": 999999}, {"category": True}, {"year": "19x"}, {"title": "x" * 5000}, {"artist": 7}):
            done = self.ask(APPLY, {**good, "files": {k: {**v, **bad} for k, v in values.items()}})
            self.assertIn("error", done["results"][0], bad)
        self.scanned()                                               # a newer report
        self.ask(APPLY, good, 409)
        self.assertFalse(Track.objects.exists())

    def test_a_report_of_an_earlier_release(self):
        self.audio("ROCK/x.flac")
        report = self.scanned()
        for finding in self.of(report, "unregistered"):
            finding["file"].pop("witness")
        reconciliation.write_report({**report, "scan_id": "earlier"})
        self.report = reconciliation.load_report()
        self.assertIn("earlier release", self.preview("ROCK/x.flac")["files"][0]["error"])

    def test_the_witness_is_not_shown(self):
        self.audio("ROCK/x.flac")
        self.scanned()
        self.assertNotIn("witness", self.client.get("/api/tracks/reconciliation/findings/").content.decode())

    def test_notes_about_conversion_category_and_relink(self):
        self.audio("Unknown/x.wav")
        self.scanned()
        file = self.preview("Unknown/x.wav")["files"][0]
        self.assertIsNone(file["category"])
        self.assertEqual(["converts" in file["notes"][0], "no Category" in file["notes"][1]], [True, True])
        moved = {**self.report, "findings": [{**f, "relink_candidate": True} for f in self.report["findings"]]}
        shown = library_registration.preview(moved, self.ids("Unknown/x.wav"), user=self.admin)
        self.assertIn("Relink that Track", shown["files"][0]["notes"][-1])

    def test_a_failure_in_the_middle_leaves_nothing_of_that_file(self):
        self.audio("ROCK/x.flac", album="New album")
        self.scanned()
        from library.services import upload_history
        with mock.patch.object(upload_history, "imported", side_effect=OSError(5, "simulated")):
            done = self.register("ROCK/x.flac")
        self.assertIn("Try again", done["results"][0]["error"])
        self.assertFalse(Track.objects.exists() or Album.objects.exists())
        self.assertEqual(self.register("ROCK/x.flac")["registered"], 1)
        self.assertIn("registered already", self.preview("ROCK/x.flac")["files"][0]["error"])


class ConcurrentRegistrationTests(_Registration, TransactionTestCase):
    def test_two_at_once_make_one_track(self):
        self.audio("ROCK/x.flac")
        self.scanned()
        shown, answers = self.preview("ROCK/x.flac"), []
        values, real = self.values(shown), library_registration._described

        def slow(*args):
            time.sleep(0.5)
            return real(*args)

        def one():
            try:
                answers.append(library_registration.apply(shown["token"], values, user=self.admin)["results"][0])
            finally:
                connection.close()
        with mock.patch.object(library_registration, "_described", side_effect=slow):
            threads = [threading.Thread(target=one) for _ in range(3)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        self.assertEqual(Track.objects.count(), 1)
        self.assertEqual(sum("track_id" in a for a in answers), 1)
        self.assertEqual(sum("registered already" in a.get("error", "") for a in answers), 2, answers)
