"""r0199 in a real browser, desktop and phone: the hour-log warning in Monitoring and the bitrate in Track Detail."""
from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from library.models import Category, Rotation, RotationSlot, Track
from library.services import log_builder
from library.tests.test_bitrate import make
from library.tests.test_media_review_browser import OVERFLOW, ReviewBrowser

PHONE = {"width": 390, "height": 844}


class R0199BrowserTests(ReviewBrowser):
    def views(self, path):
        for name, size in (("desktop", {"width": 1280, "height": 900}), ("phone", PHONE)):
            yield name, self.open(path, self.context_for(self.operator, **size))

    def test_the_hour_log_warning(self):
        empty = Category.objects.create(code="EMPTY", name="Empty <b>one</b>", kind=self.category.kind)
        rotation = Rotation.objects.create(name="Morning drive")
        RotationSlot.objects.create(rotation=rotation, position=0, category=empty)
        day = timezone.localdate() + timedelta(days=2)
        with patch.object(log_builder, "print", create=True):
            log_builder._build_from_rotation(day, 7, rotation)
        for name, page in self.views("/monitoring/"):
            row = page.locator(".mon-events-row", has_text=log_builder.ATTENTION_TITLE)
            row.wait_for()
            self.assertIn(f"{day.day}, 07:00: 1 slot left empty", row.inner_text())
            row.click()
            summary = page.locator(".mon-event-summary")
            self.assertIn("Rotation 'Morning drive', slot 1 of 1, due at 07:00:00: Empty <b>one</b> left empty", summary.inner_text())
            self.assertFalse(page.locator(".mon-event-more pre").is_visible())
            page.click(".mon-event-more summary")
            self.assertIn('"unfilled_slots"', page.inner_text(".mon-event-more pre"))
            page.evaluate("loadRecentEvents()")
            page.wait_for_timeout(700)
            self.assertTrue(page.locator(".mon-event-more pre").is_visible())          # a refresh closes nothing
            self.assertFalse(page.evaluate(OVERFLOW))
            row.scroll_into_view_if_needed()
            self.shot(page, f"r0199-warning-{name}")
        page.click("text=Hour log >> nth=-1")
        page.wait_for_url(f"**/logs/?date={day}&hour=7")
        self.assertEqual(self.errors, [])

    def test_the_bitrate(self):
        path = make(self.folder / "song.mp3", "-q:a", "4")
        track = Track.objects.create(filepath=str(path), filename=path.name, title="Song", artist=self.artist, category=self.category,
                                     duration_seconds=6, format="mp3", sample_rate=44100, channels=2)
        for name, page in self.views(f"/track/{track.pk}/"):
            self.assertRegex(page.inner_text("#fileBitrate"), r"^\d+ kbps average, variable$")
            self.assertFalse(page.evaluate(OVERFLOW))
            page.locator("#fileBitrate").scroll_into_view_if_needed()
            self.shot(page, f"r0199-bitrate-{name}")
        self.assertEqual(self.errors, [])
