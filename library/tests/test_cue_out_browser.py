"""Cue Out on Track Detail and the Categories page, in a real browser against the live test server and generated audio."""
import unittest
from io import StringIO

from django.core.management import call_command

from library.models import AnalysisConfig, Category, Track
from library.services import cue_markers
from library.tests.test_analysis_jobs_browser_r7 import TrackDetailAnalysisTests as _Browser, sync_playwright
from library.tests.test_cue_out import RATE, np, silence, tone, write


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class CueOutPageTests(_Browser):
    def setUp(self):
        super().setUp()
        write(self.track.filepath, np.concatenate([tone(8, -20), silence(4)]), RATE, 2, "-sample_fmt", "s32")
        Track.objects.filter(pk=self.track.pk).update(duration_seconds=12)
        AnalysisConfig.load()
        AnalysisConfig.objects.update(cue_out_mode="threshold")

    def badge(self, page, text):
        page.wait_for_function("t => document.getElementById('cueBadge_cue_out_seconds').textContent.includes(t)", arg=text)

    def reanalyze(self, page):
        page.click("#reanalyzeBtn")
        self.says(page, "pending")
        call_command("analyze_tracks", stdout=StringIO())
        self.says(page, "Updated")
        page.wait_for_function("document.getElementById('f_next_start_seconds').value !== ''")      # refreshed in place

    def test_automatic_locked_to_the_end_and_unlocked(self):
        page = self.open()
        self.badge(page, "Not set")
        self.assertNotIn("Automatic Cue Out:", page.inner_text("#cuePointsSection"))     # its configuration is in Admin
        page.click("#cueLock_cue_out_seconds")                                     # lock an empty one
        self.badge(page, "plays to end")
        self.reanalyze(page)
        self.badge(page, "plays to end")
        page.click("#cueLock_cue_out_seconds")
        self.badge(page, "Not set")
        page.click("#repickCueBtn")
        self.badge(page, "Auto")
        self.assertEqual(page.input_value("#f_cue_out_seconds"), "8.05")
        self.assertTrue(page.evaluate("waveformDuration > 11.9"))                  # the whole file stays visible
        page.click("#cueLock_cue_out_seconds")
        self.badge(page, "Approved")
        page.click("#cueLock_cue_out_seconds")
        self.badge(page, "Unlocked")
        page.fill("#f_cue_out_seconds", "")                                        # clearing it means the same as locking
        page.click("#cuePointsSection .js-save")
        page.wait_for_function("document.getElementById('saveMsg').textContent.startsWith('Saved')")
        self.badge(page, "plays to end")
        self.assertIsNone(Track.objects.get(pk=self.track.pk).cue_out_seconds)
        self.assertEqual(self.errors, [])

    def test_off_and_a_later_next_start_moves_the_automatic_value(self):
        AnalysisConfig.objects.update(cue_out_mode="off")
        page = self.open()
        self.badge(page, "Not set")
        AnalysisConfig.objects.update(cue_out_mode="threshold")
        self.reanalyze(page)
        self.badge(page, "Auto")
        page.fill("#f_next_start_seconds", "10")
        page.click("#cuePointsSection .js-save")
        page.wait_for_function("document.getElementById('saveMsg').textContent.startsWith('Saved')")
        page.wait_for_function("document.getElementById('f_cue_out_seconds').value === '10'")
        self.badge(page, "Auto")
        self.assertEqual(self.errors, [])

    def test_the_categories_page(self):
        category = self.track.category
        page = self.context.new_page()
        page.set_default_timeout(10000)
        page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        page.on("dialog", lambda dialog: dialog.accept())
        page.goto(f"{self.live_server_url}/categories/")
        page.wait_for_function("categories.length > 0")
        page.evaluate("id => editCategory(id)", category.pk)
        self.assertEqual((page.input_value("#fCueOutMode"), page.input_value("#fCueOutThresh")), ("", ""))
        page.select_option("#fCueOutMode", "threshold")
        page.fill("#fCueOutThresh", "-72")
        page.evaluate("saveCategory()")
        page.wait_for_function("id => (categories.find(c => c.id === id) || {}).cue_out_threshold_db_override === -72",
                               arg=category.pk)
        page.evaluate("id => editCategory(id)", category.pk)
        self.assertEqual((page.input_value("#fCueOutMode"), page.input_value("#fCueOutThresh")), ("threshold", "-72"))
        saved = Category.objects.get(pk=category.pk)
        self.assertEqual((saved.cue_out_mode_override, saved.cue_out_threshold_db_override), ("threshold", -72.0))
        self.assertIsNone(cue_markers.snapshot(self.track.pk)["cue_out_seconds"])
        self.assertEqual(self.errors, [])


for _name in [name for name in dir(_Browser) if name.startswith("test_")]:
    setattr(CueOutPageTests, _name, None)                    # only the fixture is reused
del _Browser
