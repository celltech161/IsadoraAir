"""Registering files and refreshing waveforms in a real browser, on generated audio, also at telephone width."""
import json
import shutil
import subprocess
import time
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings

from library.models import IntegrityCensus, Track, TrackAnalysisJob
from library.services import library_reconciliation as reconciliation, media_remediation
from library.tests.test_media_review_browser import OVERFLOW, ReviewBrowser as _Browser

FILES, EVIDENCE = "/library/reconciliation/", "/library/reconciliation/#integrity-evidence"


class _Workflow(_Browser):
    def setUp(self):
        super().setUp()
        self.root = self.folder / "music"
        (self.root / "REVIEW").mkdir(parents=True)
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.root), REPORTS_ROOT=str(self.folder / "reports")))
        self.enterContext(patch.object(reconciliation, "FRESH_SECONDS", 0))
        self.enterContext(patch.object(media_remediation, "loaded", return_value=""))       # there is no engine here

    def audio(self, name, **tags):
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "aevalsrc=0.5*sin(2*PI*440*t):d=4:s=44100",
                        "-ac", "2", *[x for k, v in tags.items() for x in ("-metadata", f"{k}={v}")], str(path)], check=True)
        return path


class RegistrationBrowserTests(_Workflow):
    def test_one_file_and_several(self):
        self.audio("REVIEW/First Band - First song.flac")
        self.audio("REVIEW/tagged.mp3", title="Second song", artist="Second Band", album="Second album", genre="Rock")
        self.audio("Loose/third.flac", title="<b>Third</b>", artist="Third Band")
        gone = self.audio("REVIEW/gone.flac", title="Gone", artist="Gone Band")
        reconciliation.run_scan()
        page = self.open(FILES)
        page.get_by_role("button", name="Unregistered file: 4", exact=True).click()
        page.get_by_role("button", name="Import REVIEW/First Band - First song.flac as a Track").click()
        form = page.locator("#registerPanel .rg-file")
        form.wait_for()
        self.assertEqual([form.locator(f"[data-field={f}]").input_value() for f in ("title", "artist")], ["First song", "First Band"])
        self.assertEqual(form.locator("[data-field=category]").input_value(), str(self.category.pk))
        form.locator("[data-field=album]").fill("My album")
        self.shot(page, "register-one")
        page.get_by_role("button", name="Import 1 Track", exact=True).click()
        page.get_by_text("1 of 1 imported").wait_for()
        first = Track.objects.get()
        self.assertEqual((first.title, first.album.title, first.ready2air), ("First song", "My album", False))
        self.assertEqual(page.locator("#registerPanel a").first.get_attribute("href"), f"/track/{first.pk}/")
        page.get_by_role("button", name="Unregistered file: 3", exact=True).wait_for()        # no new scan
        for name in ("REVIEW/tagged.mp3", "Loose/third.flac", "REVIEW/gone.flac"):
            page.get_by_label(f"Select {name}", exact=True).check()
        page.get_by_text("3 files selected").wait_for()
        page.get_by_role("button", name="Import Selected…").click()
        forms = page.locator("#registerPanel .rg-file")
        page.wait_for_function("document.querySelectorAll('#registerPanel .rg-file').length === 3")
        page.get_by_role("button", name="Import 3 Tracks", exact=True).click()
        page.get_by_text("Every file needs a Category.").wait_for()
        forms.nth(1).locator("[data-field=category]").select_option(label="REVIEW")
        self.assertEqual(forms.nth(1).locator("[data-field=title]").input_value(), "<b>Third</b>")
        self.shot(page, "register-several")
        gone.unlink()
        page.get_by_role("button", name="Import 3 Tracks", exact=True).click()
        page.get_by_text("2 of 3 imported").wait_for()
        page.get_by_text("REVIEW/gone.flac: not imported. The file is no longer there.").wait_for()
        self.shot(page, "register-result")
        page.get_by_role("button", name="Unregistered file: 1", exact=True).wait_for()
        self.assertEqual(Track.objects.count(), 3)
        page.get_by_role("link", name="Show this import in Media Upload History").click()
        page.locator("text=Library Reconciliation >> visible=true").first.wait_for()
        page.locator("text=gone.flac >> visible=true").first.wait_for()
        self.shot(page, "register-history")
        self.assertEqual(self.errors, [])

    def test_a_newer_scan_and_small_screens(self):
        name = "REVIEW/A file with a rather long name that has to wrap on a telephone somewhere in the middle of it all.flac"
        self.audio(name)
        reconciliation.run_scan()
        for width in (320, 390):
            with self.subTest(width):
                page = self.open(FILES, self.context_for(self.operator, width=width, height=800))
                page.get_by_label(f"Select {name}", exact=True).check()
                page.get_by_role("button", name="Import Selected…").click()
                page.locator("#registerPanel .rg-file [data-field=title]").wait_for()
                self.assertLessEqual(page.evaluate(OVERFLOW), 0)
                self.shot(page, f"register-{width}")
        reconciliation.run_scan()
        page.evaluate("refreshRun()")
        page.get_by_text("your 1 selected file(s) were cleared. Nothing was imported.").wait_for()
        self.assertTrue(page.locator("#registerPanel").is_hidden())
        self.assertEqual(self.errors, [])


class ScanStatusBrowserTests(_Workflow):
    """A scan that runs elsewhere, and a sign-in that expires meanwhile."""

    def setUp(self):
        super().setUp()
        self.audio("REVIEW/song.flac")
        self.report = reconciliation.run_scan()
        self.running = {"pid": 1, "started": time.time() - 760, "heartbeat": time.time(), "phase": "duplicates", "done": 120, "total": 3400,
                        "bytes": 4 << 30, "total_bytes": 31 << 30, "allowance_bytes": 20 << 30}
        self.file = reconciliation.report_dir() / "running.json"

    def test_progress_and_an_expired_sign_in(self):
        with reconciliation.scan_lock():
            self.file.write_text(json.dumps(self.running))
            page = self.open(FILES)
            words = "reading files of equal size to find identical ones, 120 of 3,400 files, 4.0 of 31.0 GiB (allowance 20.0 GiB)"
            page.locator("#runStatus", has_text=words).wait_for()
            page.locator("#findings .rc-card").wait_for()
            self.shot(page, "scan-progress")
            cookies = self.context.cookies()
            self.context.clear_cookies()                                    # this site's own sign-in page: a redirect
            page.locator("#runStatus", has_text="Your sign-in has expired. The scan status could not be refreshed").wait_for()
            said = page.locator("#runStatus").inner_text()
            self.assertIn(words, said)                                      # the last known progress, with its time
            self.assertIn("A running scan goes on by itself", said)
            self.assertIn("120 of 3,400", page.locator("#scanStatus").inner_text())
            self.assertEqual(page.locator("#findings .rc-card").count(), 1)
            self.assertTrue(page.locator("#runBtn").is_disabled())
            link = page.get_by_role("link", name="Sign in again")
            self.assertEqual((link.get_attribute("href"), link.get_attribute("target")), (FILES, "_blank"))
            self.shot(page, "scan-signin")
            page.set_viewport_size({"width": 360, "height": 800})
            self.assertLessEqual(page.evaluate(OVERFLOW), 0)
            self.context.add_cookies(cookies)                               # signed in again, in another tab
            self.file.write_text(json.dumps({**self.running, "done": 900, "heartbeat": time.time()}))
            page.locator("#runStatus", has_text="900 of 3,400 files").wait_for()
            self.assertEqual(page.get_by_role("link", name="Sign in again").count(), 0)
        self.file.unlink()
        page.wait_for_function("!document.getElementById('runBtn').disabled")
        self.assertEqual(self.errors, [])

    def test_a_service_in_front_and_lost_connections(self):
        status = "**/api/tracks/reconciliation/"
        for answer, words in (
                (lambda route: route.fulfill(status=302, headers={"location": "https://sign-in.example.invalid/x"}), "Your sign-in has expired."),
                (lambda route: route.fulfill(status=200, content_type="text/html", body="<p>Sign in</p>"), "Your sign-in has expired."),
                (lambda route: route.fulfill(status=502, content_type="text/html", body="Bad gateway"), "did not answer properly (HTTP 502)"),
                (lambda route: route.abort(), "The server did not answer.")):
            with self.subTest(words):
                page = self.open(FILES)
                page.get_by_text("Latest completed scan").wait_for()
                page.route(status, answer)
                page.evaluate("refreshRun()")
                page.locator("#runStatus", has_text=words).wait_for()
                said = page.locator("#runStatus").inner_text()
                self.assertFalse(any(word in said for word in ("finished", "failed", "stopped before")), said)
                self.assertIn(self.report["scan_id"], page.locator("#scanStatus").inner_text())
                page.unroute(status)
                page.wait_for_function("document.getElementById('runStatus').textContent === ''")       # by itself
                self.assertFalse(page.locator("#runBtn").is_disabled())
        self.assertEqual(self.errors, [])

    def test_an_import_whose_sign_in_expired(self):
        page = self.open(FILES)
        page.get_by_role("button", name="Import REVIEW/song.flac as a Track").click()
        page.locator("#registerPanel [data-field=title]").fill("Kept title")
        cookies = self.context.cookies()
        session = [c for c in cookies if c["name"] == "sessionid"]
        self.context.clear_cookies(name="sessionid")
        page.get_by_role("button", name="Import 1 Track", exact=True).click()
        page.get_by_text("Sign in again in another tab, then repeat this.").wait_for()
        self.assertFalse(Track.objects.exists())
        self.context.add_cookies(session)
        page.get_by_role("button", name="Import 1 Track", exact=True).click()
        page.get_by_text("1 of 1 imported").wait_for()
        self.assertEqual(Track.objects.get().title, "Kept title")
        self.assertEqual(self.errors, [])


class RefreshBrowserTests(_Workflow):
    def tracks(self, count):
        made = []
        for number in range(count):
            path = self.audio(f"REVIEW/song {number}.flac")
            made.append(Track.objects.create(filepath=str(path), filename=path.name, title=f"Song {number}", artist=self.artist,
                                             category=self.category, duration_seconds=4.0, format="flac", ready2air=True))
        call_command("analyze_tracks", stdout=StringIO())
        for wave in (self.folder / "waves").iterdir():
            wave.unlink() if wave.is_file() else shutil.rmtree(wave)
        return made

    def test_from_track_detail(self):
        track, = self.tracks(1)
        track.refresh_from_db()
        cues = track.next_start_seconds
        page = self.open(f"/track/{track.pk}/")
        with page.expect_response(lambda answer: "refresh-waveform" in answer.url):
            page.get_by_role("button", name="Refresh Waveform", exact=True).click()
        self.assertTrue(page.get_by_role("button", name="Refresh Waveform", exact=True).is_disabled())
        self.assertTrue(TrackAnalysisJob.objects.get(track=track).refresh_only)
        call_command("analyze_tracks", stdout=StringIO())
        page.get_by_text("Waveform refreshed").first.wait_for()
        self.shot(page, "refresh-track-detail")
        track.refresh_from_db()
        self.assertEqual((track.next_start_seconds, track.ready2air), (cues, True))
        self.assertEqual(self.errors, [])

    def test_selected_in_the_evidence_list(self):
        first, second, _third = self.tracks(3)
        reconciliation.run_scan()
        page = self.open(EVIDENCE)
        page.locator("#evList .rc-card").nth(2).wait_for()
        for track in (first, second):
            page.get_by_label(f"Select Track {track.pk}", exact=True).check()
        self.shot(page, "refresh-selection")
        page.get_by_role("button", name="Refresh the selected waveforms").click()
        page.get_by_text("Waveform refresh: ").wait_for()
        census = IntegrityCensus.objects.get()
        self.assertEqual((census.kind, sorted(census.track_ids)), ("refresh", sorted([first.pk, second.pk])))
        self.shot(page, "refresh-running")
        small = self.open(EVIDENCE, self.context_for(self.operator, width=360, height=800))
        small.locator("#evList .rc-card").first.wait_for()
        self.assertLessEqual(small.evaluate(OVERFLOW), 0)
        self.assertEqual(self.errors, [])


del _Browser
