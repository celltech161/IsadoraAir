"""Reviewed duplicate presentation in the real page and report endpoints."""
import copy
import unittest

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse

from library.models import DuplicateCandidate
from library.services import library_reconciliation as reconciliation
from library.tests.test_console_browser_2_23 import sync_playwright
from library.tests.test_library_reconciliation_b import _ReconFixture


class _ReviewedDuplicateBrowser:
    def reports_for_review(self):
        for index in range(16):
            a = self.track(f"ROCK/red-{index}.flac", title=f"Mix {index}")
            b = self.track(f"POP/green-{index}.flac", title=f"Mix {index}", category=self.pop)
            DuplicateCandidate.objects.create(track_a=a, track_b=b, confidence="probable", resolution="keep_both")
        self.file("INBOX/unrelated.flac", b"unrelated delivery")
        closed = reconciliation.run_scan()
        self.assertEqual((closed["counts"]["duplicate"], closed["counts"]["duplicate_groups_open"]), (16, 0))
        self.assertEqual(closed["counts"]["unregistered"], 1)

        a = self.track("ROCK/pending-a.flac", title="Pending deletion")
        b = self.track("POP/pending-b.flac", title="Pending deletion", category=self.pop)
        DuplicateCandidate.objects.create(track_a=a, track_b=b, confidence="probable", resolution="keep_a")
        trio = [self.track(f"ROCK/part-{index}.flac", title="Partial review") for index in range(3)]
        DuplicateCandidate.objects.create(
            track_a=trio[0], track_b=trio[1], confidence="probable", resolution="keep_both",
        )
        same_bytes = b"registered recording" * 50
        self.track("ROCK/registered.flac", title="File review", data=same_bytes)
        self.file("INBOX/unregistered-copy.flac", same_bytes)
        mixed = reconciliation.run_scan()
        self.assertEqual((mixed["counts"]["duplicate"], mixed["counts"]["duplicate_groups_open"]), (19, 3))

        historical = copy.deepcopy(closed)
        historical["scan_id"] = "historical-retained"
        for key in ("duplicate_groups_file_review_open", "duplicate_groups_track_pair_review_open"):
            historical["counts"].pop(key)
        for finding in self.of(historical, "duplicate"):
            for key in ("pair_count", "keep_both_decision_count", "track_pair_review_open", "file_review_open"):
                finding.pop(key)
        return closed, mixed, historical

    def test_open_counter_reviewed_cards_and_authoritative_scan_refresh(self):
        closed, mixed, historical = self.reports_for_review()
        reconciliation.write_report(closed)
        session = self.client.cookies["sessionid"].value
        with sync_playwright() as playwright:
            with getattr(playwright, self.BROWSER).launch() as browser:
                context = browser.new_context()
                context.add_cookies([{"name": "sessionid", "value": session, "url": self.live_server_url}])
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.clock.install()
                page.goto(self.live_server_url + reverse("library:library-reconciliation"))
                open_only = page.get_by_label("Open duplicate groups only")
                self.assertTrue(open_only.is_checked())
                duplicate_chip = page.locator('#counts button[data-type="duplicate"]')
                page.get_by_role("button", name="Possible duplicate: 0", exact=True).click()
                page.get_by_text("No findings match.", exact=True).wait_for()
                page.get_by_text("16 previously reviewed duplicate group(s).", exact=True).wait_for()
                open_only.uncheck()
                cards = page.locator("#findings .rc-card")
                page.wait_for_function("document.querySelectorAll('#findings .rc-card').length === 16")
                self.assertEqual(cards.locator(".t-duplicate").all_text_contents(), ["Reviewed — closed"] * 16)
                self.assertEqual(duplicate_chip.inner_text(), "Possible duplicate: 0")

                reconciliation.write_report(mixed)
                page.clock.run_for(15_100)  # the existing idle status poll
                page.get_by_role("button", name="Possible duplicate: 3", exact=True).wait_for(timeout=12000)
                open_only.check()
                page.wait_for_function("document.querySelectorAll('#findings .rc-card').length === 3")
                self.assertEqual(cards.locator(".t-duplicate").all_text_contents(), ["Possible duplicate"] * 3)
                self.assertIn("1 of 3 pairs reviewed", cards.filter(has_text="Track-pair review pending (1 of 3").inner_text())
                self.assertEqual(cards.filter(has_text="A recorded keep/delete decision exists").count(), 1)
                self.assertEqual(cards.filter(has_text="File review only").count(), 1)

                reconciliation.write_report(historical)
                page.clock.run_for(15_100)
                page.get_by_role("button", name="Possible duplicate: 0", exact=True).wait_for(timeout=12000)
                self.assertEqual(page.get_by_text("16 previously reviewed duplicate group(s).", exact=True).count(), 0)
                open_only.uncheck()
                page.wait_for_function("document.querySelectorAll('#findings .rc-card').length === 16")
                self.assertEqual(cards.locator(".t-duplicate").all_text_contents(), ["Reviewed — closed"] * 16)
                self.assertEqual(errors, [])


@unittest.skipIf(sync_playwright is None, "Playwright not available")
@override_settings(SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False)
class ReviewedDuplicateChromiumTests(_ReviewedDuplicateBrowser, _ReconFixture, StaticLiveServerTestCase):
    BROWSER = "chromium"


@unittest.skipIf(sync_playwright is None, "Playwright not available")
@override_settings(SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False)
class ReviewedDuplicateFirefoxTests(_ReviewedDuplicateBrowser, _ReconFixture, StaticLiveServerTestCase):
    BROWSER = "firefox"
