"""r0199 in a real browser, desktop and phone: the hour-log warning in Monitoring, the bitrate in Track Detail, the stages of Hybrid."""
from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from library.models import Category, NewMusicTrack, PlayEvent, Rotation, RotationPolicy, RotationSlot, Track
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

    def test_the_stages_of_hybrid(self):
        now = timezone.now()
        for n, (title, days, plays) in enumerate((("Owed", 1, 0), ("Done", 10, 3), ("Late", 35, 1))):
            track = Track.objects.create(filepath=f"/srv/h{n}.flac", filename=f"h{n}.flac", title=title, artist=self.artist, category=self.category,
                                         ready2air=True, duration_seconds=200, format="flac")
            NewMusicTrack.objects.filter(track=track).delete()          # Ready to Air enrolled it today
            NewMusicTrack.objects.create(track=track, identities=[f"h{n}"], title=title, origin="approved", started_at=now - timedelta(days=days))
            for play in range(plays):
                PlayEvent.objects.create(track=track, track_title=title, track_artist="x", started_at=now - timedelta(days=days - 1, hours=play))
        RotationPolicy.objects.update_or_create(pk=1, defaults={"promotion": "hybrid", "window_days": 40, "max_share": 100})
        name = self.category.name
        for view, page in self.views("/reports/new-music/"):
            page.wait_for_function("document.body.innerText.includes('Late')")
            text = page.inner_text("main") if page.locator("main").count() else page.inner_text("body")
            self.assertIn(f"Targeted now in {name}", text)
            self.assertIn(f"Preferred now in {name}", text)
            for state in ("Awaiting its debut", "Target reached, weighted preference continues", "Target period over, weighted preference continues"):
                self.assertIn(state, text)
            self.assertFalse(page.evaluate(OVERFLOW))
            # The page clips what is too wide, so its own scroll width does not tell.
            self.assertTrue(page.evaluate("""[...document.querySelectorAll('.rp-input')].every(e =>
                e.getBoundingClientRect().right <= e.closest('.rp-panel').getBoundingClientRect().right)"""))
            self.shot(page, f"r0199-hybrid-{view}")
        for view, page in self.views("/admin/library/rotationpolicy/1/change/"):
            self.assertIn("Hybrid: targeted exposure, followed by weighted preference", page.inner_text("#id_promotion"))
            self.assertEqual(page.input_value("#id_promotion"), "hybrid")
            self.shot(page, f"r0199-hybrid-admin-{view}")
        self.assertEqual(self.errors, [])
