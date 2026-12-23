"""R7: Track Detail follows a background analysis, in a real browser against the live test server. The analyzer
runs beside it as the station's does (another thread and database connection), on generated audio."""
import os
import sys
import tempfile
import threading
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.management import call_command
from django.db import connection, connections
from django.test import Client, override_settings

from library.models import Artist, Category, CategoryKind, Track, TrackAnalysisJob
from library.services import cue_markers, stereo_analysis
from library.tests.test_waveform_integrity_package_b import _audio

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None
BROWSERS = Path(sys.prefix) / "browsers"


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
@override_settings(SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False,
                   TRACK_ANALYSIS_BACKEND="d4p")
class TrackDetailAnalysisTests(StaticLiveServerTestCase):
    serialized_rollback = True                                   # the pages need the rows migrations seed

    def setUp(self):
        environment = {"DJANGO_ALLOW_ASYNC_UNSAFE": "true"}
        if BROWSERS.is_dir():
            environment["PLAYWRIGHT_BROWSERS_PATH"] = str(BROWSERS)
        self.enterContext(patch.dict(os.environ, environment))
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "waves").mkdir()
        self.enterContext(override_settings(WAVEFORMS_DIR=str(folder / "waves")))
        self.user = User.objects.create_superuser("operator", "o@example.invalid", "pw")
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        path = _audio(folder / "song.flac")
        self.track = Track.objects.create(
            filepath=str(path), filename=path.name, title="Generated song", artist=Artist.objects.create(name="Fixture"),
            category=Category.objects.create(code="R7", name="R7", kind=kind), duration_seconds=3.0, format="flac")
        self.errors = []
        playwright = self.enterContext(sync_playwright())
        self.addCleanup(connections.close_all)
        self.browser = playwright.chromium.launch()
        self.addCleanup(self.browser.close)
        self.context = self.browser.new_context(viewport={"width": 1280, "height": 1000})
        client = Client()
        client.force_login(self.user)
        self.context.add_cookies([{"name": "sessionid", "value": client.cookies["sessionid"].value,
                                   "url": self.live_server_url}])

    def open(self):
        page = self.context.new_page()
        page.set_default_timeout(10000)
        page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        page.goto(f"{self.live_server_url}/track/{self.track.pk}/")
        return page

    def says(self, page, text):
        page.wait_for_function("t => document.getElementById('reanalyzeStatus').textContent.includes(t)", arg=text)

    def worker(self):
        def body():
            try:
                call_command("analyze_tracks", stdout=StringIO())
            finally:
                connection.close()
        thread = threading.Thread(target=body)
        thread.start()
        self.addCleanup(thread.join, 20)
        return thread

    def held(self):
        """The decode waits for ``release``, so every state can be looked at."""
        release, real = threading.Event(), stereo_analysis.analyze
        self.addCleanup(release.set)

        def analyze(*args, **kwargs):
            release.wait(20)
            return real(*args, **kwargs)
        self.enterContext(patch.object(stereo_analysis, "analyze", side_effect=analyze))
        return release

    def test_from_the_first_analysis_to_a_refreshed_page_without_a_reload(self):
        page = self.open()
        self.says(page, "Waiting for its first analysis.")
        self.assertEqual(page.input_value("#f_next_start_seconds"), "")
        page.evaluate("window.sameDocument = true")
        release = self.held()
        page.click("#reanalyzeBtn")
        self.says(page, "Analysis pending, requested by operator.")
        self.assertTrue(page.is_disabled("#reanalyzeBtn"))
        thread = self.worker()
        self.says(page, "Analyzing: decoding and analyzing, D4-P")
        self.assertNotIn("%", page.inner_text("#reanalyzeStatus"))
        other = self.open()                                          # navigation or refresh loses nothing
        self.says(other, "Analyzing: decoding and analyzing, D4-P")
        release.set()
        self.says(page, "Waveform verified for the current audio.")
        thread.join(20)
        page.wait_for_function("document.getElementById('f_next_start_seconds').value !== ''")
        self.assertAlmostEqual(float(page.input_value("#f_next_start_seconds")), 2.5, delta=0.1)
        self.assertTrue(page.is_visible("#waveformWrap"))
        self.assertGreater(page.evaluate("waveformSamplesLeft.length"), 10)
        self.assertTrue(page.evaluate("window.sameDocument"))
        self.assertFalse(page.is_disabled("#reanalyzeBtn"))
        self.says(self.open(), "Analyzed ")
        self.assertEqual(self.errors, [])

    def test_a_failure_keeps_the_earlier_analysis_and_the_same_button_tries_again(self):
        call_command("analyze_tracks", stdout=StringIO())
        page = self.open()
        self.says(page, "Analyzed ")
        page.click("#reanalyzeBtn")
        for code, text in (("time_limit", "Retry scheduled in about"), ("undecodable", "Analysis failed (D4-P")):
            with patch.object(stereo_analysis, "analyze",
                              side_effect=stereo_analysis.AnalysisFailed("<b>bad frame", code)):
                self.worker().join(20)
            page.evaluate("followAnalysis()")
            self.says(page, text)
            shown = page.inner_text("#reanalyzeStatus")
            self.assertIn("<b>bad frame", shown)                 # text, never markup
            self.assertIn("The earlier waveform and cue points are kept.", shown)
            self.assertFalse(page.is_disabled("#reanalyzeBtn"))
            page.click("#reanalyzeBtn")
            self.says(page, "Analysis pending")
        self.assertEqual(TrackAnalysisJob.objects.get().attempts, 0)
        self.worker().join(20)
        self.says(page, "Waveform verified")
        self.assertEqual(self.errors, [])

    def test_unsaved_cue_points_are_never_overwritten(self):
        call_command("analyze_tracks", stdout=StringIO())
        page = self.open()
        self.says(page, "Analyzed ")
        page.fill("#f_next_start_seconds", "1.25")
        page.click("#reanalyzeBtn")
        self.says(page, "Save or revert your changes to Next Start before reanalyzing.")
        cue_markers.request_analysis(Track.objects.filter(pk=self.track.pk))     # from somewhere else
        page.evaluate("followAnalysis()")
        self.says(page, "Analysis pending")
        with patch("library.services.analysis_jobs.analyzed_since", return_value=False):
            self.worker().join(20)
        self.says(page, "Your unsaved changes to Next Start are still here")
        self.assertEqual(page.input_value("#f_next_start_seconds"), "1.25")
        self.assertEqual(self.errors, [])

    def test_a_damaged_file_is_explained_on_the_page_and_can_be_checked_by_hand(self):
        path = Path(self.track.filepath)
        whole = path.read_bytes()
        call_command("analyze_tracks", stdout=StringIO())
        page = self.open()
        self.says(page, "Analyzed ")

        def shows(text):
            page.wait_for_function("t => document.getElementById('integrityStatus').textContent.includes(t)", arg=text)
        shows("Not checked")
        path.write_bytes(whole[:len(whole) * 2 // 3])
        page.click("#reanalyzeBtn")
        self.says(page, "Analysis pending")
        self.worker().join(20)
        self.says(page, "Analysis failed (D4-P")
        shows("Audio completeness: Damaged or cut short.")
        shows("Strict decoding: Refused")
        shows("Verification method: None")
        shows("after the failed analysis.")
        self.assertNotIn("check_media_integrity", page.inner_text("#reanalyzeStatus"))
        path.write_bytes(whole)
        page.reload()
        shows("The file has changed since this check; check it again.")
        page.click("#integrityBtn")
        shows("Waiting to be checked")
        self.assertTrue(page.is_disabled("#integrityBtn"))
        self.worker().join(20)
        shows("Audio completeness: Complete")
        shows("Strict decoding: Passed")
        shows("Verification method: The whole file")
        self.assertNotIn("changed since", page.inner_text("#integrityStatus"))
        self.assertFalse(page.is_disabled("#integrityBtn"))
        self.assertEqual(self.errors, [])

    def test_a_whole_category_is_reanalyzed_from_its_page(self):
        from library.models import TrackAnalysisJob as Job
        call_command("analyze_tracks", stdout=StringIO())
        page = self.context.new_page()
        page.set_default_timeout(10000)
        page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        asked = []
        page.on("dialog", lambda dialog: (asked.append(dialog.message), dialog.accept()))
        page.goto(f"{self.live_server_url}/categories/")
        page.wait_for_function("categories.length > 0")
        self.assertFalse(page.is_visible("#reanalyzeAllBtn"))
        page.evaluate("id => editCategory(id)", self.track.category_id)
        page.click("#reanalyzeAllBtn")
        page.wait_for_function("document.body.innerText.includes('queued for reanalysis in the background')")
        self.assertIn('Reanalyze all 1 track(s) in "R7"?', asked[0])
        self.track.refresh_from_db()
        self.assertIsNotNone(self.track.analysis_requested_at)
        call_command("analyze_tracks", stdout=StringIO())
        self.assertEqual(Job.objects.get(track=self.track).state, "completed")
        self.assertEqual(self.errors, [])
