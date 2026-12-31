"""The Integrity evidence section in a real browser, on generated audio: filters, the review panel, a census, small screens."""
import base64
import os
from unittest.mock import patch

from django.test import override_settings

from library.models import IntegrityCensus
from library.services import integrity_census, library_reconciliation as reconciliation
from library.tests.test_media_review_browser import OVERFLOW, ReviewBrowser as _Browser

EVIDENCE = "/library/reconciliation/#integrity-evidence"


class EvidenceBrowser(_Browser):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.folder), REPORTS_ROOT=str(self.folder / "reports")))
        self.enterContext(patch.object(reconciliation, "FRESH_SECONDS", 0))

    def shot(self, page, name):
        """Printed only on request: the validation runner keeps nothing else."""
        if os.environ.get("MEDIA_REVIEW_SHOTS"):
            data = base64.b64encode(page.screenshot(full_page=True)).decode()
            for start in range(0, len(data), 4000):
                print(f"SHOT {name} {data[start:start + 4000]}")

    def test_evidence_filters_panel_and_census(self):
        page = self.open(EVIDENCE)
        page.get_by_text("No scan has collected this yet").wait_for()
        self.assertTrue(page.locator("#cnGo").is_disabled())
        bad, other = self.suspect("Damaged song"), self.suspect("Another song")
        reconciliation.run_scan()
        page.reload()
        page.locator("#evList .rc-card").nth(1).wait_for()
        self.assertEqual(page.locator("#tabEvidence").get_attribute("aria-selected"), "true")
        self.assertTrue(page.locator("#filesSection").is_hidden() and page.locator("#reviewSection").is_hidden())
        self.assertIn("Audio missing or damaged (2)", page.locator("#evCondition").inner_text())
        page.locator("#evSearch").fill("Damaged")
        page.get_by_text("1 Track(s).", exact=True).wait_for()
        with page.expect_response(lambda r: "condition=damaged" in r.url):      # the list that comes closes an open panel
            page.locator("#evCondition").select_option("damaged")
        page.wait_for_function("document.getElementById('evStatus').textContent === '1 Track(s).'")
        page.get_by_role("button", name=f"Review Track {bad.pk}").click()
        page.locator("#evList [data-panel] audio").first.wait_for()
        self.shot(page, "evidence-panel")
        page.get_by_role("button", name=f"Review Track {bad.pk}").click()
        self.assertEqual(page.locator("#evList [data-panel] audio").count(), 0)
        page.locator("#cnFiles").fill("1")
        page.get_by_role("button", name="Start a census of 1 Track(s)").click()
        page.get_by_text("Running, after any other work of the analyzer.").wait_for()
        census = IntegrityCensus.objects.get()
        self.assertEqual((census.track_ids, census.max_files, census.requested_by), ([bad.pk], 1, self.operator))
        page.get_by_role("button", name="Pause").click()
        page.get_by_role("button", name="Continue").wait_for()
        self.shot(page, "evidence-census")
        page.get_by_role("button", name="Continue").click()
        page.get_by_role("button", name="Pause").wait_for()
        integrity_census.cancel(census.pk, self.operator)            # elsewhere, so this page is told
        page.get_by_role("button", name="Pause").click()
        page.get_by_text("The census has changed meanwhile").wait_for()
        page.get_by_text("Cancelled. Its answers are kept.").wait_for()
        page.locator("#tabReview").click()
        page.locator("#rvList .rc-card").first.wait_for()
        self.assertTrue(page.locator("#evidenceSection").is_hidden())
        page.locator("#tabFiles").click()
        self.assertTrue(page.locator("#filesSection").is_visible())
        self.assertEqual(self.errors, [])
        self.assertNotEqual(bad.pk, other.pk)

    def test_what_changed_since_the_scan_and_why_a_census_paused(self):
        track = self.suspect("Changed song")
        reconciliation.run_scan()
        os.utime(track.filepath)
        page = self.open(EVIDENCE)
        page.get_by_text("Each Track below is shown as it is now, which can differ.").wait_for()
        card = page.locator("#evList .rc-card").first
        self.assertIn("This changed since the last scan; shown as it is now. Listed for:", card.inner_text())
        self.assertIn("checked, but the file changed since", card.locator(".ev-codes").inner_text().lower())
        self.assertIn("Checked as it is now", card.inner_text())     # what it is listed for
        page.get_by_role("button", name="Start a census of 1 Track(s)").click()
        page.get_by_role("button", name="Pause").wait_for()
        with patch.object(integrity_census, "IONICE", "/bin/false"):
            self.assertFalse(integrity_census.run_next())
        page.get_by_text("Paused: The low disk priority was not granted.").wait_for()        # the page asks by itself
        page.get_by_role("button", name="Continue").wait_for()
        self.shot(page, "evidence-paused")
        self.assertEqual(self.errors, [])

    def test_small_screens(self):
        self.suspect("A song with a rather long title that has to wrap on a telephone somewhere")
        reconciliation.run_scan()
        for width in (320, 390, 768):
            with self.subTest(width):
                page = self.open(EVIDENCE, self.context_for(self.operator, width=width, height=800))
                page.locator("#evList .rc-card").first.wait_for()
                page.locator("#evList summary").first.click()
                self.assertLessEqual(page.evaluate(OVERFLOW), 0)
                self.shot(page, f"evidence-{width}")
        self.assertEqual(self.errors, [])


del _Browser
