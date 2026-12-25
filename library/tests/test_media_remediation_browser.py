"""Repair and replacement as an operator does them, in a real browser with the real background worker, on generated audio."""
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings

from library.models import MediaRemediation, Track
from library.services import library_duplicate_resolution as engine_view, media_publication as mp, waveform_cache
from library.tests import media_integrity_fixtures as fx
from library.tests.test_analysis_jobs_browser_r7 import sync_playwright
from library.tests.test_media_publication import MP3, corrupt, make
from library.tests.test_media_review_browser import OVERFLOW, ReviewBrowser

SIZES = {"desktop": (1366, 900), "tablet": (820, 1180), "mobile": (390, 844)}


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
@override_settings(ANALYZE_STAGE_TIMEOUT=60)
class RemediationChromiumTests(ReviewBrowser):
    def setUp(self):
        super().setUp()
        self.pages = []
        self.lib, self.src = self.folder / "lib", self.folder / "src"
        (self.lib / "REVIEW").mkdir(parents=True)
        self.src.mkdir()
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.lib)))
        self.engine = {"decks": {"A": None, "B": None}, "queue": [], "log_id": None}
        self.enterContext(patch.object(engine_view, "_engine_state", side_effect=lambda: (self.engine, "")))

    def tearDown(self):
        if self.pages:
            self.shot(self.pages[-1], f"end-{self._testMethodName}")
        super().tearDown()

    def open(self, *args):
        self.pages.append(super().open(*args))
        return self.pages[-1]

    def worker(self):
        call_command("analyze_tracks", stdout=StringIO())

    def library(self, name, args, change=None, **audio):
        path = make(self.lib / "REVIEW" / name, *args, **audio)
        track = Track.objects.create(title="Fixture Song", artist=self.artist, category=self.category, filepath=str(path), filename=name,
                                     duration_seconds=0, format=path.suffix[1:], ready2air=True)
        self.client.force_login(self.operator)
        self.client.post(f"/api/tracks/{track.pk}/reanalyze/")
        self.worker()
        if change:
            change(path)
            self.client.post(f"/api/tracks/{track.pk}/reanalyze/")
            self.client.post(f"/api/tracks/{track.pk}/check-integrity/")
            self.worker()
        return Track.objects.get(pk=track.pk)

    def pictures(self, page, name):
        for size, (width, height) in SIZES.items():
            page.set_viewport_size({"width": width, "height": height})
            self.assertLessEqual(page.evaluate(OVERFLOW), 0, f"{name} {size}")
            self.shot(page, f"{name}-{size}")
        page.set_viewport_size({"width": 1366, "height": 900})

    def test_replace_a_damaged_file_and_release_its_hold(self):
        track = self.library("song.mp3", MP3, corrupt, seconds=24)
        new = make(self.src / "clean copy.mp3", *MP3, seconds=27, lead=1.5)
        page = self.open(f"/track/{track.pk}/")
        desk = page.locator("#reviewDesk")
        page.get_by_role("button", name="Hold: needs repair").click()
        desk.locator("form button[type=submit]").click()
        page.get_by_role("button", name="Replace file…").first.wait_for()
        self.pictures(page, "1-damaged-and-held")
        page.get_by_role("button", name="Replace file…").first.click()
        self.assertEqual(desk.locator("input[type=file]").get_attribute("accept"), ".mp3")
        desk.locator("input[type=file]").set_input_files(str(new))
        self.pictures(page, "2-upload")
        desk.get_by_role("button", name="Upload and check").click()
        desk.get_by_text("Preparing a candidate").wait_for()
        self.pictures(page, "3-preparing")
        page.reload()                                                       # the operation is still there
        desk.get_by_text("Preparing a candidate").wait_for()
        before = Path(track.filepath).read_bytes()
        self.worker()
        desk.get_by_text("Awaiting operator approval").wait_for()
        self.assertIn("Duration, now and new", desk.inner_text())
        self.assertIn("does not prove that the recording is complete", desk.inner_text())
        self.pictures(page, "4-ready")
        desk.get_by_role("button", name="Last 20 seconds").click()
        page.wait_for_function("(() => { const a = document.querySelector('#reviewDesk audio'); return a.currentTime > 6 && !a.paused; })()")
        self.assertEqual(Path(track.filepath).read_bytes(), before)
        desk.get_by_role("button", name="Replace the Track's file").click()
        desk.get_by_text("Waiting to be applied").first.wait_for()
        self.assertTrue(desk.locator("audio").count() == 0)
        self.worker()
        desk.get_by_text("Completed").first.wait_for()
        page.wait_for_function("document.getElementById('integrityPill').innerText.includes('Excellent')")
        self.assertIn("still on hold", desk.inner_text())
        self.pictures(page, "5-replaced")
        desk.get_by_role("button", name="Release hold…").click()
        desk.locator("form input[type=checkbox]").check()
        desk.locator("form button[type=submit]").click()
        page.wait_for_function("!document.getElementById('integrityPill').innerText.includes('Held')")
        track.refresh_from_db()
        self.assertTrue(track.ready2air)
        self.assertEqual((track.title, track.pk), ("Fixture Song", MediaRemediation.objects.get().track_id))
        self.assertAlmostEqual(track.duration_seconds, 27, delta=0.3)
        self.assertTrue(waveform_cache.validate(track).trusted)
        self.assertEqual(self.errors, [])

    def test_repair_foreign_metadata(self):
        def wrap(path):
            path.write_bytes(fx.id3v2([(b"TIT2", b"\0Fixture Song"), (b"TPUB", b"\0Only Here")]) + path.read_bytes() + fx.id3v1())
        track = self.library("wrapped.flac", (), wrap, seconds=12)
        markers = Track.objects.filter(pk=track.pk).values_list("cue_in_seconds", "next_start_seconds", "cue_out_seconds").get()
        page = self.open(f"/track/{track.pk}/")
        desk = page.locator("#reviewDesk")
        page.get_by_role("button", name="Prepare repair").first.wait_for()
        self.pictures(page, "6-repairable")
        page.get_by_role("button", name="Prepare repair").first.click()
        desk.get_by_text("Preparing a candidate").wait_for()
        self.worker()
        desk.get_by_text("Awaiting operator approval").wait_for()
        self.assertIn("Only Here", desk.inner_text())
        self.pictures(page, "7-repair-ready")
        desk.get_by_role("button", name="Apply repair").click()
        desk.get_by_text("Waiting to be applied").first.wait_for()
        self.worker()
        desk.get_by_text("The audio is identical").wait_for()
        self.pictures(page, "8-repaired")
        self.assertEqual(Track.objects.filter(pk=track.pk).values_list("cue_in_seconds", "next_start_seconds", "cue_out_seconds").get(), markers)
        self.assertEqual(self.errors, [])

    def test_from_the_list_with_a_failure_and_a_discard(self):
        track = self.library("listed.mp3", MP3, corrupt, seconds=8)
        page = self.open("/library/reconciliation/")
        page.click("#tabReview")
        page.get_by_role("button", name=f"Review Track {track.pk}", exact=True).click()
        panel = page.locator(f'[data-track="{track.pk}"]')
        bad = corrupt(make(self.src / "bad.mp3", *MP3, tone=700))
        for upload, words in ((bad, "clean copy"), (make(self.src / "good.mp3", *MP3), "Awaiting operator approval")):
            page.get_by_role("button", name="Replace file…").first.click()
            page.locator("input[type=file]:visible").set_input_files(str(upload))
            page.get_by_role("button", name="Upload and check").click()
            panel.get_by_text("Preparing a candidate").wait_for()
            self.worker()
            panel.get_by_text(words).first.wait_for()
        panel.get_by_role("button", name="Discard").click()
        page.get_by_role("button", name="Replace file…").first.wait_for()
        self.assertEqual(list((self.lib / mp.CONTROL_DIRNAME / "remediation").glob("*")), [])
        self.assertEqual(self.errors, [])
        self.assertTrue(track.pk)
