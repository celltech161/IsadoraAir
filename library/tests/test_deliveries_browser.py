"""Refused deliveries in Media review, and Track Detail of an MP3 whose last frame is incomplete, in a real browser."""
from contextlib import redirect_stdout
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from library.models import MediaReview, RecurringDelivery, Track
from library.tests import media_integrity_fixtures as fixtures
from library.tests.test_incomplete_last_frame import refused_cut
from library.tests.test_media_review_browser import OVERFLOW, ReviewBrowser
from library.tests.test_track_detail_browser import TrackDetailBrowserTests as _Detail

MP3 = ("-c:a", "libmp3lame", "-b:a", "128k", "-id3v2_version", "0")


class DeliveryBrowserTests(ReviewBrowser):
    worker, detail, pill = _Detail.worker, _Detail.detail, _Detail.pill

    def mp3(self, name, keep=None):
        path = self.folder / name
        fixtures.ff("-f", "lavfi", "-i", "anoisesrc=r=44100:d=8:a=0.3:seed=3,tremolo=f=3:d=0.8", "-ac", 2, *MP3, path)
        path.write_bytes(path.read_bytes()[:keep])
        return path

    def refuse(self, name="weekly.mp3", program="The Weekly Show"):
        """What an ingest script does when both copies are damaged."""
        library = self.folder / "music"
        (library / "REVIEW").mkdir(parents=True, exist_ok=True)
        token = ""
        for _attempt in range(2):
            source = self.mp3("half.mp3", keep=60_000)
            with redirect_stdout(StringIO()), self.assertRaises(CommandError):
                call_command("publish_media", item=[[str(source), str(library / "REVIEW" / name)]], program=program,
                             fetch_again=True, delivery=token, stdout=StringIO())
            token = RecurringDelivery.objects.latest("pk").folder

    def test_refused_deliveries(self):
        with override_settings(LIBRARY_ROOT=str(self.folder / "music")):
            self.refuse()
            page = self.open("/library/reconciliation/")
            page.click("#tabReview")
            page.wait_for_function("document.getElementById('rdCount').textContent === '(1)'")
            page.click("#rdBox > summary")
            box = page.locator("#rdList > div")
            for text in ("The Weekly Show", "weekly.mp3", "A fresh copy was fetched, and has the problem, too.", "Audio is missing or damaged", "Kept until"):
                self.assertIn(text, box.inner_text())
            self.assertIn("Prefer playable fresh audio", page.inner_text("#rdPolicy"))
            box.locator("details summary").click()
            self.assertIn("First copy, weekly.mp3", box.inner_text())
            box.locator("audio").evaluate("a => a.play()")
            page.wait_for_function("document.querySelector('#rdList audio').currentTime > 0.2")
            with page.expect_download() as download:
                box.get_by_role("link", name="Download").click()
            self.assertEqual(download.value.path().read_bytes(), (self.folder / "half.mp3").read_bytes())
            for name, width in (("desktop", 1280), ("mobile", 390)):
                page.set_viewport_size({"width": width, "height": 900})
                self.assertLessEqual(page.evaluate(OVERFLOW), 0, name)
                self.shot(page, f"refused-{name}")
            box.get_by_role("button", name="Delete the kept file").click()
            page.locator("#rdList audio").wait_for(state="detached")
            self.assertEqual((RecurringDelivery.objects.get().state, Track.objects.count()), ("refused", 0))
            self.assertEqual(self.errors, [])

    def test_an_incomplete_last_frame(self):
        path = refused_cut(self.mp3("whole.mp3"), self.folder / "cut.mp3")
        track = Track.objects.create(filepath=str(path), filename=path.name, title="Cut song", artist=self.artist, category=self.category,
                                     duration_seconds=8.0, format="mp3", channels=2, sample_rate=44100, ready2air=True)
        original = path.read_bytes()
        self.worker()
        page = self.detail(track)
        self.pill(page, "Needs Review")
        text = page.inner_text("#fileInfoSection")
        self.assertIn("The final MP3 frame is incomplete. The preceding audio was verified and analyzed. The original file was not modified. "
                      "Audition the recording before accepting it.", " ".join(text.split()))
        self.assertIn("Audio verified except the last frame", page.inner_text("body"))
        track.refresh_from_db()
        self.assertTrue(track.next_start_seconds and track.ready2air)
        for name, width in (("desktop", 1280), ("mobile", 390)):
            page.set_viewport_size({"width": width, "height": 900})
            self.assertLessEqual(page.evaluate(OVERFLOW), 0, name)
            self.shot(page, f"cut-{name}")
        self.assertFalse(MediaReview.objects.exists())
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.errors, [])


del _Detail
