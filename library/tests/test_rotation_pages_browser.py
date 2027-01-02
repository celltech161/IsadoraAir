"""The Library's weights, the two reports and the Admin page in a real browser, desktop and phone (roadmap 2.8-A)."""
from datetime import timedelta

from django.utils import timezone

from library.models import (Artist, Category, LogItem, NewMusicTrack, PlayEvent, PlaylistLog, Rotation, RotationPolicy, RotationSlot,
                            Track)
from library.tests.test_media_review_browser import OVERFLOW, ReviewBrowser

PHONE = {"width": 390, "height": 844}


class RotationBrowserTests(ReviewBrowser):
    def setUp(self):
        super().setUp()
        artists = [Artist.objects.create(name=f"Band {i}") for i in range(12)]
        self.tracks = [Track.objects.create(
            filepath=f"/srv/isadoraair/music/rb{i}.flac", filename=f"rb{i}.flac", title=f"Song {i:02d}", artist=artists[i % 12],
            category=self.category, ready2air=True, rotation_weight=i % 6, duration_seconds=200, format="flac") for i in range(60)]
        now = timezone.now()
        NewMusicTrack.objects.all().delete()
        for i, days in enumerate((1, 3, 12, 20, 40, 5)):
            NewMusicTrack.objects.create(track=self.tracks[i], identities=[f"b{i}"], title="x", origin="approved",
                                         started_at=now - timedelta(days=days))
        log = PlaylistLog.objects.create(date=timezone.localdate(), hour=0, status="approved")
        for i, track in enumerate((self.tracks[2], *[self.tracks[5]] * 3)):
            when = now - timedelta(hours=5 * i + 2)
            PlayEvent.objects.create(track=track, track_title=track.title, track_artist=track.artist.name, started_at=when)
            LogItem.objects.create(playlist_log=log, position=i, category=self.category, track=track, scheduled_time=when, played_at=when)
        LogItem.objects.bulk_create(LogItem(playlist_log=log, position=10 + i, category=self.category, track=self.tracks[30],
                                            scheduled_time=now - timedelta(hours=i + 1)) for i in range(60))
        Track.objects.filter(pk=self.tracks[1].pk).update(ready2air=False)
        empty = Category.objects.create(code="EMPTY", name="Empty one", kind=self.category.kind)
        RotationSlot.objects.create(rotation=Rotation.objects.create(name="R"), position=0, category=empty)

    def phone(self, path):
        context = self.context_for(self.operator, **PHONE)
        return self.open(path, context)

    def listed(self, page, count):
        page.wait_for_function(f"document.querySelectorAll('#trackBody tr').length === {count}")

    def test_library_weights(self):
        page = self.open("/library/")
        self.listed(page, 50)
        page.click("th[data-sort=weight]")
        page.wait_for_function("document.querySelector('#trackBody .col-weight').textContent === '0'")
        page.click("th[data-sort=weight]")
        page.wait_for_function("document.querySelector('#trackBody .col-weight').textContent === '5'")
        page.check("#weightFilter input[value='0']")
        page.check("#weightFilter input[value='5']")
        self.listed(page, 20)
        self.shot(page, "library-desktop")
        page.reload()                                                          # the filter is remembered
        self.listed(page, 20)
        self.assertTrue(page.is_checked("#weightFilter input[value='0']"))
        page.check("#trackBody tr:nth-child(1) input")
        page.check("#trackBody tr:nth-child(2) input")
        page.select_option("#bulkWeightSelect", "4")
        page.locator("#bulkPreview.visible").wait_for()
        text = page.inner_text("#bulkPreview")
        self.assertIn("Hours that are already built stay as they are", text)
        self.assertIn("2 Track(s) found", text)
        self.shot(page, "library-bulk")
        page.click("#beApplyBtn")
        page.locator("#bulkResult.visible").wait_for()
        self.listed(page, 18)                                                  # the filter stands; the two no longer match
        self.assertEqual(Track.objects.filter(rotation_weight=4).count(), 12)
        self.assertEqual(self.errors, [])

    def test_library_days_added(self):
        noon = timezone.localtime().replace(hour=12, minute=0)
        for i, track in enumerate(self.tracks):
            Track.objects.filter(pk=track.pk).update(created_at=noon - timedelta(days=i))
        day = [(noon - timedelta(days=i)).date().isoformat() for i in range(60)]
        page = self.open("/library/")
        self.listed(page, 50)
        first = "document.querySelector('#trackBody .col-added').textContent"
        page.click("th[data-sort=added]")
        page.wait_for_function(f"{first} === '{day[0]}'")                      # the newest first
        page.click("th[data-sort=added]")
        page.wait_for_function(f"{first} === '{day[59]}'")
        page.fill("#addedFrom", day[9])
        self.listed(page, 10)
        page.fill("#addedTo", day[5])
        self.listed(page, 5)
        self.shot(page, "library-added")
        page.fill("#addedTo", day[20])                                         # before the first day: said, and nothing is loaded
        page.wait_for_timeout(500)
        self.assertEqual(page.eval_on_selector("#addedTo", "box => box.validationMessage"), "The last day is before the first.")
        self.listed(page, 5)
        page.fill("#addedTo", day[5])
        page.evaluate("document.getElementById('addedFrom').value = '0002-01-01'")
        page.dispatch_event("#addedFrom", "change")                            # half typed
        page.wait_for_timeout(300)
        self.listed(page, 5)
        page.reload()                                                          # remembered
        self.listed(page, 5)
        self.assertEqual(page.input_value("#addedFrom"), day[9])
        page.fill("#addedTo", "")
        self.listed(page, 10)
        page.check("#weightFilter input[value='0']")
        self.listed(page, 2)
        phone = self.phone("/library/")
        self.listed(phone, 50)
        self.assertLessEqual(phone.evaluate(OVERFLOW), 0)
        self.shot(phone, "library-added-phone")
        self.assertEqual(self.errors, [])

    def test_a_large_change_of_weights_needs_a_confirmation(self):
        Track.objects.bulk_create(Track(filepath=f"/srv/isadoraair/music/rx{i}.flac", filename=f"rx{i}.flac", title=f"More {i}",
                                        artist=self.artist, category=self.category, rotation_weight=3) for i in range(60))
        page = self.open("/library/")
        self.listed(page, 50)
        page.check("#selectAll")
        page.get_by_role("button", name="Select all 120 Tracks matching this filter").click()
        self.assertFalse(page.is_visible("#bulkNewMusicBtn"))
        page.select_option("#bulkWeightSelect", "1")
        page.locator("#beConfirmWeights").wait_for()
        self.assertTrue(page.is_disabled("#beApplyBtn"))
        page.check("#beConfirmWeights")
        page.click("#beApplyBtn")
        page.locator("#bulkResult.visible").wait_for()
        self.assertEqual(Track.objects.filter(rotation_weight=1).count(), 120)

    def test_promoting_existing_tracks(self):
        page = self.open("/library/")
        self.listed(page, 50)
        page.fill("#searchInput", "Song 30")
        self.listed(page, 1)
        page.check("#trackBody input")
        said = []
        page.on("dialog", lambda dialog: (said.append(dialog.message), dialog.accept()))
        with page.expect_response("**/api/tracks/new-music/"):
            page.click("#bulkNewMusicBtn")
        page.wait_for_timeout(300)
        self.assertEqual(NewMusicTrack.objects.get(track=self.tracks[30]).origin, "enrolled")
        self.assertIn("1 Track(s) are new music from now.", said[-1])

    def test_new_music_report(self):
        RotationPolicy.objects.update_or_create(pk=1, defaults={"promotion": "targeted"})
        page = self.open("/reports/")
        page.click("text=New Music Performance")
        page.wait_for_function("document.querySelectorAll('#nmRows tr').length === 6")
        text = page.inner_text("#nmRows")
        for state in ("Awaiting its debut", "Behind its target", "Target reached", "Window over", "Cannot be promoted", "Not Ready to Air"):
            self.assertIn(state, text)
        # Nothing is preferred while new music has its share of the category, and the report says that instead of the factor.
        self.assertIn("New music has its share of Review for now", text)
        self.assertNotIn("Preferred now in", text)
        self.assertNotIn("Targeted now in", text)
        LogItem.objects.filter(played_at__isnull=True).update(played_at=timezone.now())                  # 60 slots with older music
        page.reload()
        page.wait_for_function("document.querySelectorAll('#nmRows tr').length === 6")
        text = page.inner_text("#nmRows")
        self.assertIn("Targeted now in Review", text)
        page.locator("#nmRows tr", has_text="Targeted now in").locator("details summary").first.click()
        self.assertIn("new music 6", page.inner_text("#nmRows"))
        self.shot(page, "new-music-desktop")
        page.select_option("#nmState", "achieved")
        page.wait_for_function("document.querySelectorAll('#nmRows tr').length === 1")
        self.assertIn("state=achieved", page.get_attribute("#nmCsv", "href"))
        page.reload()
        page.wait_for_function("document.querySelectorAll('#nmRows tr').length === 1")
        self.assertEqual(self.errors, [])
        phone = self.phone("/reports/new-music/")
        phone.wait_for_function("document.querySelectorAll('#nmRows tr').length === 6")
        self.assertLessEqual(phone.evaluate(OVERFLOW), 0)
        self.shot(phone, "new-music-phone")

    def test_ending_a_promotion(self):
        page = self.open("/reports/new-music/?q=Song 00")
        page.wait_for_function("document.querySelectorAll('#nmRows tr').length === 1")
        page.on("dialog", lambda dialog: dialog.accept())
        page.locator("#nmRows summary").click()
        page.get_by_role("button", name="End promotion").click()
        page.locator("#nmRows strong", has_text="Window over").wait_for()
        self.assertIsNotNone(NewMusicTrack.objects.get(track=self.tracks[0]).ended_at)

    def test_category_health(self):
        page = self.open("/reports/category-health/")
        self.assertIn("1 rotation slot(s) name this category, and nothing can play in them", page.inner_text("[data-category=EMPTY]"))
        review = page.locator("[data-category=REVIEW]")
        review.locator("summary").click()
        self.assertIn("59 of 60", review.inner_text())
        self.shot(page, "health-desktop")
        phone = self.phone("/reports/category-health/")
        self.assertLessEqual(phone.evaluate(OVERFLOW), 0)
        self.shot(phone, "health-phone")

    def test_library_on_a_phone(self):
        page = self.phone("/library/")
        self.listed(page, 50)
        page.check("#weightFilter input[value='3']")
        self.listed(page, 10)
        page.check("#trackBody tr:nth-child(1) input")
        self.assertLessEqual(page.evaluate(OVERFLOW), 0)
        self.shot(page, "library-phone")

    def test_admin(self):
        page = self.open("/admin/library/rotationpolicy/")
        self.shot(page, "admin-desktop")
        page.fill("#id_weight_5", "2")
        page.click("[name=_save]")
        self.assertIn("Must not be less than weight 4", page.inner_text("body"))
        page.on("dialog", lambda dialog: dialog.accept())
        page.goto(self.live_server_url + "/admin/library/rotationpolicy/1/change/")
        page.get_by_role("button", name="Load the weighting from before r0198").click()
        page.get_by_text("It applies from the next hour that is built").wait_for()
        self.assertEqual(RotationPolicy.objects.get().weight_5, 2)
        phone = self.phone("/admin/library/rotationpolicy/1/change/")
        self.shot(phone, "admin-phone")
