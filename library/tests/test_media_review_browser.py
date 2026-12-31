"""Media review in a real browser: the Reconciliation section and the same panel on Track Detail, on generated audio."""
import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.db import connections
from django.test import Client, override_settings
from django.utils import timezone

from library.models import Artist, Category, CategoryKind, MediaReview, Track, TrackAnalysisJob, TrackIntegrityCheck
from library.services import analysis_jobs, audio_identity, media_integrity, media_review
from library.tests.test_analysis_jobs_browser_r7 import BROWSERS, sync_playwright
from library.tests.test_upload_history import RestoresOverContentTypes
from library.tests.test_waveform_integrity_package_b import _audio

OVERFLOW = "document.documentElement.scrollWidth - document.documentElement.clientWidth"


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
@override_settings(SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False)
class ReviewBrowser(RestoresOverContentTypes, StaticLiveServerTestCase):
    serialized_rollback = True

    def setUp(self):
        environment = {"DJANGO_ALLOW_ASYNC_UNSAFE": "true"}
        if BROWSERS.is_dir():
            environment["PLAYWRIGHT_BROWSERS_PATH"] = str(BROWSERS)
        self.enterContext(patch.dict(os.environ, environment))
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.folder / "waves").mkdir()
        self.enterContext(override_settings(WAVEFORMS_DIR=str(self.folder / "waves")))
        self.enterContext(patch.object(analysis_jobs, "WAKE_PATH", self.folder / "wake"))
        self.operator = User.objects.create_superuser("operator", "o@example.invalid", "pw")
        self.artist = Artist.objects.create(name="Fixture")
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category = Category.objects.create(code="REVIEW", name="Review", kind=kind)
        self.errors = []
        self.addCleanup(lambda: self.errors and print("PAGE ERRORS", self.errors))
        playwright = self.enterContext(sync_playwright())
        self.addCleanup(connections.close_all)
        self.browser = playwright.chromium.launch()
        self.addCleanup(self.browser.close)
        self.context = self.context_for(self.operator)

    def context_for(self, user, **size):
        context = self.browser.new_context(viewport=size or {"width": 1280, "height": 1000})
        client = Client()
        client.force_login(user)
        context.add_cookies([{"name": "sessionid", "value": client.cookies["sessionid"].value, "url": self.live_server_url}])
        return context

    def suspect(self, name, **fields):
        path = _audio(self.folder / f"{name}.wav", seconds=25)
        now = timezone.now()
        track = Track.objects.create(**{"filepath": str(path), "filename": path.name, "title": name, "artist": self.artist,
                                        "category": self.category, "duration_seconds": 25.0, "format": "wav", "ready2air": True,
                                        **fields})
        source = audio_identity.stat_source(path)
        TrackAnalysisJob.objects.create(track=track, state="failed", origin="import", requested_at=now, finished_at=now,
                                        error_code="undecodable", error_class="source", reason="The audio does not decode cleanly.",
                                        source=source)
        TrackIntegrityCheck.objects.create(track=track, state="done", requested_at=now, finished_at=now, source=source, report={
            "status": "inspected", "completeness": media_integrity.INCOMPLETE, "method": media_integrity.NO_METHOD, "strict": False, "findings": [],
            "only_last_frame": False, "repairable": False})
        return track

    def open(self, path, context=None):
        page = (context or self.context).new_page()
        page.set_default_timeout(10000)
        page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        page.goto(self.live_server_url + path)
        return page

    def shot(self, page, name):
        if os.environ.get("MEDIA_REVIEW_SHOTS"):
            data = base64.b64encode(page.screenshot(full_page=True)).decode()
            for start in range(0, len(data), 4000):
                print(f"SHOT {name} {data[start:start + 4000]}", flush=True)


class MediaReviewBrowserTests(ReviewBrowser):

    def test_review_from_the_list(self):
        first, second, third = (self.suspect(name) for name in ("alpha", "beta", "gamma"))
        page = self.open("/library/reconciliation/")
        self.assertTrue(page.is_hidden("#reviewSection"))
        page.click("#tabReview")
        page.get_by_role("button", name="Needs review: 3").wait_for()
        self.assertTrue(page.is_hidden("#filesSection"))
        page.select_option("#rvSort", "title")
        page.wait_for_function("document.getElementById('rvStatus').textContent === '3 Track(s).'")
        self.assertEqual(page.locator("#rvList .rc-card").count(), 3)
        page.get_by_role("button", name=f"Review Track {first.pk}", exact=True).click()
        card = page.locator(f'[data-track="{first.pk}"]')
        card.get_by_role("button", name="Accept as-is…").wait_for()
        self.shot(page, "list")
        # Listening: starts near the end, and what plays is this file.
        card.get_by_role("button", name="Last 20 seconds").click()
        page.wait_for_function("document.querySelector('.mr-panel audio').currentTime > 5")
        card.get_by_role("button", name="Accept as-is…").click()
        self.assertIn("does not verify", card.locator("form").inner_text())
        card.get_by_label("Reason (optional)").fill("Ends normally <b>x</b>")
        card.get_by_role("button", name="Accept as-is", exact=True).click()
        page.locator(f'[data-track="{second.pk}"] form, [data-track="{second.pk}"] .mr-panel').first.wait_for()   # goes on
        self.assertEqual(card.locator("[data-state]").text_content(), "Accepted as-is")
        review = MediaReview.objects.get()
        self.assertEqual((review.decision, review.track_id, review.ready_after), ("accepted", first.pk, True))

        card = page.locator(f'[data-track="{second.pk}"]')
        card.get_by_role("button", name="Hold: needs repair or replacement…").click()
        text = card.locator("form").inner_text()
        for limit in ("not loaded for air", "hours that are already built",
                      "New deliveries still replace its file", "sound effects carts", "already loaded it or is playing it is not interrupted"):
            self.assertIn(limit, text)
        self.shot(page, "hold")
        card.get_by_role("button", name="Hold", exact=True).click()
        page.locator(f'[data-track="{third.pk}"] .mr-panel').wait_for()
        second.refresh_from_db()
        self.assertFalse(second.ready2air)
        page.get_by_role("button", name="Held: 0").click()
        page.get_by_role("button", name="Held: 1").wait_for()
        page.get_by_role("button", name=f"Review Track {second.pk}", exact=True).click()
        page.get_by_role("button", name="Release hold…").click()
        self.assertTrue(page.get_by_label("Switch Ready to Air on again").is_checked())        # a visible choice
        self.shot(page, "release")
        page.get_by_role("button", name="Release", exact=True).click()
        page.get_by_text("Recorded.").wait_for()
        second.refresh_from_db()
        self.assertTrue(second.ready2air)
        page.get_by_role("button", name="Accepted as-is: 1").click()
        page.get_by_text("Ends normally <b>x</b>").wait_for()
        self.assertIn("Strict decoding: Failed.", page.locator("#rvList .rc-card").inner_text())
        self.assertEqual(self.errors, [])

    def test_a_file_that_changes_while_it_is_open_is_not_accepted(self):
        track = self.suspect("changing")
        page = self.open("/library/reconciliation/#media-review")
        page.get_by_role("button", name=f"Review Track {track.pk}", exact=True).click()
        page.get_by_role("button", name="Accept as-is…").click()
        _audio(Path(track.filepath), seconds=24)
        page.get_by_role("button", name="Accept as-is", exact=True).click()
        page.get_by_text("Nothing was recorded.").wait_for()
        self.assertFalse(MediaReview.objects.exists())
        self.assertEqual(self.errors, [])

    def test_a_form_decides_only_about_what_it_was_opened_for(self):
        track = self.suspect("shared")
        page = self.open("/library/reconciliation/#media-review")
        page.get_by_role("button", name=f"Review Track {track.pk}", exact=True).click()
        page.get_by_role("button", name="Accept as-is…").click()
        Track.objects.filter(pk=track.pk).update(ready2air=False)                # withdrawn by somebody else
        page.evaluate("review.panel.refresh()")                                  # as the panel's own polling does
        page.get_by_text("Look again before you decide.").wait_for()
        self.assertEqual(page.locator(".mr-form").count(), 0)
        # A later answer that arrives without closing the form does not lend it a newer token either.
        page.get_by_role("button", name="Accept as-is…").click()
        Track.objects.filter(pk=track.pk).update(ready2air=True)
        page.evaluate("""async () => { const r = await fetch(`/api/tracks/${review.panel.id}/review/`);
                                       review.panel.data = await r.json(); }""")
        page.get_by_role("button", name="Accept as-is", exact=True).click()
        page.get_by_text("Nothing was recorded.").wait_for()
        self.assertFalse(MediaReview.objects.exists())
        self.assertEqual(self.errors, [])

    def test_track_detail(self):
        track = self.suspect("detail", ready2air=False)
        page = self.open(f"/track/{track.pk}/")
        panel, save = page.locator("#waveformWrap"), page.locator(".js-save").first
        panel.get_by_role("button", name="Accept as-is…").wait_for()
        asked = []
        page.once("dialog", lambda d: (asked.append(d.message), d.dismiss()))
        page.check("#f_ready2air")
        save.click()
        page.get_by_text("Ready to Air was not switched on").first.wait_for()
        self.assertIn("needs media review", asked[0])
        track.refresh_from_db()
        self.assertFalse(track.ready2air)
        page.once("dialog", lambda d: d.accept())
        save.click()                                                                       # only a reminder
        page.wait_for_function("document.getElementById('saveMsg').textContent.startsWith('Saved')")
        track.refresh_from_db()
        self.assertTrue(track.ready2air)

        other = self.open(f"/track/{track.pk}/")
        other.get_by_role("button", name="Accept as-is…").wait_for()
        panel.get_by_role("button", name="Hold: needs repair or replacement…").click()
        panel.get_by_role("button", name="Hold", exact=True).click()
        page.locator("#integrityPill").get_by_text("Damaged · Held").wait_for()
        self.assertFalse(page.is_checked("#f_ready2air"))
        self.shot(page, "detail")
        # The second page still shows Ready to Air: saving it must not undo the hold.
        other.locator(".js-save").first.click()
        other.wait_for_function("document.getElementById('saveMsg').textContent.includes('hold')")
        track.refresh_from_db()
        self.assertFalse(track.ready2air)
        self.assertEqual(self.errors, [])

    def test_replaced_audio_waits_for_its_analysis(self):
        track = self.suspect("replaced", ready2air=False)
        TrackIntegrityCheck.objects.all().delete()
        now, source = timezone.now(), audio_identity.stat_source(track.filepath)
        TrackAnalysisJob.objects.filter(track=track).update(
            error_code="waveform_failed", reason="simulated", outstanding={"other_audio": {
                "how": "replaced", "source": source, "revision": "sha256:x", "was_ready": True, "analyze": True, "at": now.isoformat()}})
        page = self.open(f"/track/{track.pk}/")
        button = page.get_by_role("button", name="Analyze this file now")
        button.wait_for()
        panel = page.locator("#waveformWrap")
        self.assertIn("its complete analysis did not succeed (simulated)", panel.inner_text())
        self.assertEqual(page.get_by_role("button", name="Accept as-is…").count(), 0)
        self.shot(page, "replaced-owed")
        page.check("#f_ready2air")
        page.locator(".js-save").first.click()
        page.wait_for_function("document.getElementById('saveMsg').textContent.includes('complete analysis')")
        self.assertFalse(Track.objects.get().ready2air)
        button.click()
        panel.get_by_text("The background analyzer does it").wait_for()
        self.assertEqual(TrackAnalysisJob.objects.get().state, "pending")
        self.assertEqual(page.get_by_role("button", name="Accept as-is…").count(), 0)
        # The analysis has succeeded, and somebody still has to listen.
        with patch.object(media_review, "analysis_owed", return_value=None):
            TrackAnalysisJob.objects.update(state="completed", finished_at=timezone.now(), error_code="", reason="")
            page.reload()
            page.get_by_role("button", name="Accept as-is…").wait_for()
        self.assertEqual(self.errors, [])

    def test_a_phone_and_a_contributor(self):
        track = self.suspect("a-very-long-title-without-any-space-" + "x" * 80, ready2air=False)
        phone = self.context_for(self.operator, width=375, height=740)
        page = self.open("/library/reconciliation/#media-review", phone)
        page.get_by_role("button", name=f"Review Track {track.pk}", exact=True).click()
        page.get_by_role("button", name="Hold: needs repair or replacement…").click()
        self.assertLessEqual(page.evaluate(OVERFLOW), 0)
        self.shot(page, "phone-list")
        page = self.open(f"/track/{track.pk}/", phone)
        page.get_by_text("Review…").wait_for()
        box = page.locator("#fileInfoSection").bounding_box()
        self.assertLessEqual(box["x"] + box["width"], 376)
        self.shot(page, "phone-detail")

        contributor = User.objects.create_user("contributor", password="pw")
        contributor.groups.add(Group.objects.get(name="Contributor"))
        Track.objects.filter(pk=track.pk).update(uploaded_by=contributor)
        page = self.open(f"/track/{track.pk}/", self.context_for(contributor))
        page.get_by_text("Needs review by the station").wait_for()
        self.assertEqual(page.get_by_role("button", name="Accept as-is…").count(), 0)
        self.assertEqual(page.locator("#mediaReview, .mr-panel").count(), 0)
        self.assertEqual(self.errors, [])
