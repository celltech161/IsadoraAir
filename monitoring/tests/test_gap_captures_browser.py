"""r0194: Capture Audio Gap as an operator uses it, in a real browser, at desktop, tablet and phone sizes."""
import unittest
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import override_settings

from library.tests.test_analysis_jobs_browser_r7 import sync_playwright
from library.tests.test_media_review_browser import OVERFLOW, ReviewBrowser
from monitoring.services import gap_captures
from monitoring.tests.test_gap_captures import CaptureSetup

SIZES = {"desktop": (1366, 900), "tablet": (820, 1180), "mobile": (390, 844)}


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
@override_settings(SECURE_SSL_REDIRECT=False)
class GapCaptureBrowserTests(CaptureSetup, ReviewBrowser):
    def pictures(self, page, name):
        for size, (width, height) in SIZES.items():
            page.set_viewport_size({"width": width, "height": height})
            self.assertLessEqual(page.evaluate(OVERFLOW), 0, f"{name} {size}")
            self.shot(page, f"{name}-{size}")
        page.set_viewport_size({"width": 1366, "height": 900})

    def told(self, *args):
        """The page after the server's first answer about captures (it polls for ever, so it is never idle)."""
        page = (args[0] if args else self.context).new_page()
        page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        with page.expect_response(lambda response: response.url.endswith("/api/audio-gaps/")):
            page.goto(self.live_server_url + "/monitoring/")
        page.wait_for_timeout(300)
        return page

    def ready(self):
        page = self.open("/monitoring/")
        page.locator("#gapCapture:enabled").wait_for()
        return page

    def test_one_click_notes_details_download_and_delete(self):
        page = self.ready()
        page.on("dialog", lambda dialog: dialog.accept())
        for size, (width, height) in SIZES.items():
            page.set_viewport_size({"width": width, "height": height})
            button, line = page.locator("#gapCapture").bounding_box(), page.locator("#monRelease").bounding_box()
            self.assertLess(button["y"] + button["height"], height, size)
            self.assertLess(button["y"] - (line["y"] + line["height"]), 24, f"not beside the version at {size}")
            self.assertGreaterEqual(button["height"], 44 if size == "mobile" else 30)
        self.pictures(page, "1-ready")
        page.click("#gapCapture")
        page.locator("#gapPanel").wait_for()
        (capture,) = gap_captures.listing()                    # saved by the click alone
        self.assertIn("you may leave this page", page.inner_text("#gapPanelState"))
        page.select_option("#gapPanelSource", "hd")
        page.fill("#gapPanelNotes", "<b>about half a second</b>")
        page.click("#gapPanelSave")
        page.get_by_text("Notes saved.").wait_for()
        self.pictures(page, "2-collecting")
        self.assertEqual(gap_captures.load(capture["id"])["requested_at"], capture["requested_at"])
        page.reload()                                          # the browser is not needed
        self.collect(capture["id"])
        page.reload()
        row = page.locator("#gapRows .gap-row")
        row.get_by_role("link", name="Download").wait_for()
        self.assertIn("<b>about half a second</b>", row.inner_text())
        self.assertIn("HD stream", row.inner_text())
        row.get_by_role("button", name="Details").click()
        row.locator("pre").get_by_text("samples=").wait_for()
        self.pictures(page, "3-details")
        with page.expect_download() as download:
            row.get_by_role("link", name="Download").click()
        self.assertEqual(download.value.suggested_filename, f"audio-gap-{capture['id']}.zip")
        row.get_by_role("button", name="Edit notes").click()
        row.locator("textarea").fill("second thoughts")
        row.get_by_role("button", name="Save notes").click()
        row.locator(".gap-row-text", has_text="second thoughts").wait_for()
        row.get_by_role("checkbox").check()
        page.get_by_role("button", name="Delete selected").click()
        page.get_by_text("No captures yet.").wait_for()
        self.assertEqual(gap_captures.listing(), [])
        self.assertEqual(self.errors, [])

    def test_fast_clicks_make_one_capture(self):
        page = self.ready()
        page.evaluate("() => { const b = document.getElementById('gapCapture'); for (let i = 0; i < 5; i++) b.click(); }")
        page.locator("#gapPanel").wait_for()
        other = self.ready()                                   # a second operator, seconds later
        other.click("#gapCapture")
        other.get_by_text("this press was added to it").wait_for()
        (capture,) = gap_captures.listing()
        self.assertEqual(len(capture["presses"]), 2)

    def test_hidden_disabled_and_failing(self):
        page = self.ready()
        with mock.patch.object(gap_captures, "copy_history", side_effect=OSError(28, "No space left on device")):
            page.click("#gapCapture")
            page.get_by_text("Not saved: No space left on device.").wait_for()
        self.assertTrue(page.is_hidden("#gapPanel"))
        self.pictures(page, "4-failed")
        self.writer.close()
        page = self.open("/monitoring/")
        page.get_by_text("start with the next engine restart").wait_for()
        self.assertTrue(page.is_disabled("#gapCapture"))
        self.pictures(page, "5-awaiting-restart")
        self.settings(audio_gap_diagnostics_enabled=False)
        page = self.told()
        self.assertTrue(page.is_hidden("#gapCapture"))
        self.assertTrue(page.is_hidden("#gapHistory"))
        self.shot(page, "6-diagnostics-off-desktop")
        self.settings(audio_gap_diagnostics_enabled=True)
        helper = get_user_model().objects.create_user("helper", password="x")
        helper.groups.add(Group.objects.get_or_create(name="remote_dj")[0])      # may open the page, no more
        page = self.told(self.context_for(helper))
        self.assertEqual(page.locator("#monRelease").count(), 1)
        self.assertTrue(page.is_hidden("#gapCapture"))
        self.assertEqual(self.errors, [])
