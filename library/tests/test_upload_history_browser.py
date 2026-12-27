"""Media Upload History in a real browser, on generated audio: desktop, tablet and phone, filters, sorting, the one player,
decisions, bulk delete and report deletion.

Set MEDIA_REVIEW_SHOTS to print screenshots as base64 (the test sandbox cannot write outside its own directory)."""
import json
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from library.models import MediaReview, Playlist, PlaylistItem, Track, UploadItem, UploadSession
from library.services import media_review, track_deletion, upload_history
from library.tests.test_media_review_browser import OVERFLOW, ReviewBrowser
from library.tests.test_upload_history import RestoresOverContentTypes
from library.tests.test_waveform_integrity_package_b import _audio
from webrequests import services as engine_status


#: The page with both dates cleared, so that the older session of these tests is listed too.
EVERY_DAY = "/reports/uploads/?date_from=&date_to="


class UploadHistoryBrowserTests(RestoresOverContentTypes, ReviewBrowser):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(track_deletion, "SOURCE_FRESHNESS_GRACE_SECONDS", 0))
        # What a deletion needs to see: the files in the Library, and a playout engine that says what it has loaded.
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.folder)))
        state = self.folder / "engine_state.json"
        state.write_text(json.dumps({"timestamp": time.time(), "decks": {"A": None, "B": None}, "queue": [], "log_id": None}))
        self.enterContext(patch.object(engine_status, "ENGINE_STATE_PATH", state))
        now = timezone.now()
        session = upload_history.register(self.operator, [(f"file {n}.wav", 10) for n in range(7)])
        older = upload_history.register(self.operator, [("older.wav", 10)])
        UploadSession.objects.filter(pk=older.pk).update(created_at=now - timedelta(days=40), closed_at=now,
                                                         last_activity_at=now)
        UploadItem.objects.filter(session=older).update(result="rejected", message="Unsupported file type",
                                                        created_at=now - timedelta(days=40))
        self.tracks = {}
        for position, name in enumerate(("Damaged one", "Damaged two", "Clean", "Hidden", "Amber", "Waiting")):
            if name.startswith("Damaged"):
                track = self.suspect(name, ready2air=False)
            else:
                path = _audio(self.folder / f"{name}.wav", seconds=25)
                track = Track.objects.create(filepath=str(path), filename=path.name, title=name, artist=self.artist,
                                             category=self.category, duration_seconds=25.0, format="wav",
                                             ready2air=name != "Waiting")
            self.tracks[name] = track
            item = session.items.get(position=position)
            upload_history.imported(item, track, size=Path(track.filepath).stat().st_size)
            if name.startswith("Damaged"):
                upload_history.qualify(track.pk)
        for name, values in (
                ("Clean", {"condition": "excellent"}),
                ("Hidden", {"condition": "excellent", "hidden_state": "found", "hidden": {"spans": [
                    {"gap_start": 4.0, "gap_seconds": 8.0, "resumed_at": 12.0, "resumed_seconds": 13.0, "strength": "strong"}]}}),
                ("Amber", {"condition": "needs_review", "summary": "Non-audio foreign metadata around the audio",
                           "codes": ["foreign_metadata"]})):
            UploadItem.objects.filter(track=self.tracks[name]).update(analysis="complete", qualified_at=now,
                                                                      checked_at=now + timedelta(days=1), **values)
        item = session.items.get(position=6)
        upload_history.not_imported(item, "rejected", "Unsupported file type: .txt")
        upload_history.settle(session)

    def test_opens_on_the_last_seven_days_and_keeps_a_cleared_date(self):
        page = self.open("/reports/uploads/")
        today = timezone.localdate()
        self.wait_rows(page, 7)                                                # the 40 day old session is not listed
        self.assertEqual(page.input_value("#fFrom"), (today - timedelta(days=7)).isoformat())
        self.assertEqual(page.input_value("#fTo"), today.isoformat())
        self.assertIn(f"date_from={today - timedelta(days=7)}", page.get_attribute("#uhCsvFull", "href"))
        page.fill("#fFrom", "")                                                # one end alone
        self.wait_rows(page, 8)
        self.assertEqual(page.input_value("#fTo"), today.isoformat())
        page.fill("#fFrom", (today - timedelta(days=50)).isoformat())
        page.click("[data-sort]")
        page.fill("#fQ", "older")
        self.wait_rows(page, 1)
        self.assertEqual(page.input_value("#fFrom"), (today - timedelta(days=50)).isoformat())
        page.click("#uhClear")
        self.wait_rows(page, 8)
        self.assertEqual((page.input_value("#fFrom"), page.input_value("#fTo"), page.input_value("#fQ")), ("", "", ""))
        self.assertNotIn("date_", page.get_attribute("#uhCsvAdds", "href"))
        page.reload()
        self.wait_rows(page, 8)
        self.assertEqual((page.input_value("#fFrom"), page.input_value("#fTo")), ("", ""))
        page.goto(page.url.split("?")[0])                                       # from the menu: a new view
        self.wait_rows(page, 7)

    def rows(self, page):
        return page.locator("#uhRows tr.uh-file")

    def wait_rows(self, page, count):
        page.wait_for_function("n => document.querySelectorAll('#uhRows tr.uh-file').length === n", arg=count)

    def row(self, page, title):
        return self.rows(page).filter(has=page.locator(f"td.col-title:text-is('{title}')"))

    def chip(self, page, key):
        return page.locator(f'[data-chip="{key}"] b').text_content()

    def test_desktop_counts_filters_sorting_player_and_a_decision(self):
        page = self.open(EVERY_DAY)
        self.wait_rows(page, 8)
        self.assertEqual([self.chip(page, k) for k in ("submitted", "imported", "excellent", "review", "damaged", "not_imported",
                                                       "hidden")], ["8", "6", "2", "1", "2", "2", "1"])
        self.assertLessEqual(page.evaluate(OVERFLOW), 0)
        self.shot(page, "desktop")
        page.click('[data-chip="damaged"]')
        self.wait_rows(page, 2)
        self.assertEqual(self.chip(page, "submitted"), "8")          # the counts are of the period, not of the chip
        page.click('[data-chip="damaged"]')
        self.wait_rows(page, 8)
        page.fill("#fQ", "Amb")
        self.wait_rows(page, 1)
        page.click("#uhClear")
        self.wait_rows(page, 8)
        page.click('th.col-title [data-sort="title"]')
        page.wait_for_function("document.querySelector('#uhRows td.col-title').textContent === ''"
                               " || document.querySelector('#uhRows td.col-title').textContent === 'Amber'")
        today = timezone.localdate()
        page.fill("#fFrom", (today - timedelta(days=1)).isoformat())
        page.locator("#fFrom").dispatch_event("change")
        self.wait_rows(page, 7)
        self.assertIn("date_from=", page.get_attribute("#uhCsvFull", "href"))
        with page.expect_download() as download:
            page.click("#uhCsvAdds")
        text = Path(download.value.path()).read_text(encoding="utf-8-sig")
        self.assertEqual(sorted(line.split(",")[1] for line in text.splitlines()[1:]), ["Amber", "Clean", "Hidden"])

        # One player; a second file takes it over, and the hidden part can be jumped to.
        self.row(page, "Clean").get_by_role("button", name="Play Fixture Clean").click()
        page.wait_for_function("!document.getElementById('uhAudio').paused")
        page.click("#uhLast")
        page.wait_for_function("document.getElementById('uhAudio').currentTime >= 5")
        self.row(page, "Hidden").get_by_role("button", name="Play Fixture Hidden").click()
        page.get_by_role("button", name="Hidden part at 0:12").click()
        page.wait_for_function("document.getElementById('uhAudio').currentTime >= 10")
        self.assertEqual(page.evaluate("[...document.querySelectorAll('audio')].filter(a => !a.paused).length"), 1)
        self.shot(page, "desktop-player")

        # Review opens Media Review's own panel; a decision shows in the list, the findings unchanged.
        track = self.tracks["Damaged one"]
        self.row(page, "Damaged one").get_by_role("button", name="Review").click()
        detail = page.locator("#uhRows tr.uh-detail")
        detail.get_by_role("button", name="Accept as-is…").click()
        detail.get_by_role("button", name="Accept as-is", exact=True).click()
        self.row(page, "Damaged one").get_by_text("Accepted as-is").wait_for()
        self.assertEqual(MediaReview.objects.get().decision, "accepted")
        self.assertIn("Damaged", self.row(page, "Damaged one").locator("td.col-integrity").inner_text())
        self.shot(page, "desktop-review")

        # Hold, and release again: the same panel, and the row follows.
        self.row(page, "Damaged one").get_by_role("button", name="Less").click()
        self.row(page, "Damaged two").get_by_role("button", name="Review").click()
        detail.get_by_role("button", name="Hold: needs repair or replacement…").click()
        detail.get_by_role("button", name="Hold", exact=True).click()
        self.row(page, "Damaged two").get_by_text("On Hold").wait_for()
        detail.get_by_role("button", name="Release hold…").click()
        detail.get_by_role("button", name="Release", exact=True).click()
        self.row(page, "Damaged two").get_by_text("On Hold").wait_for(state="detached")
        self.assertFalse(MediaReview.objects.filter(current=True, decision="held").exists())

    def test_bulk_hold_and_delete_say_what_happened(self):
        page = self.open(EVERY_DAY)
        self.wait_rows(page, 8)
        self.assertTrue(page.get_by_role("button", name="Delete…").is_disabled())
        for name in ("Damaged one", "Damaged two", "Clean"):
            self.row(page, name).get_by_role("checkbox").check()
        page.get_by_role("button", name="Delete…").click()
        form = page.locator('form[data-confirm="delete"]')
        form.wait_for()
        self.assertIn("3 selected: 2 can be deleted, 1 cannot.", form.inner_text())
        go = form.get_by_role("button", name="Delete 2 Tracks")
        self.assertTrue(go.is_disabled())
        self.shot(page, "desktop-bulk-preview")
        form.locator("input[data-count]").fill("2")
        go.click()
        outcome = page.locator('[data-outcome="delete"]')
        outcome.wait_for()
        self.assertIn("2 deleted, 0 blocked, 0 failed.", outcome.inner_text())
        outcome.get_by_text("Done", exact=True).click()
        self.assertEqual(outcome.inner_text().count("Track and audio file deleted."), 2)
        self.row(page, "Damaged one").get_by_text("Track deleted").wait_for()
        self.assertTrue(outcome.is_visible())                       # the refresh does not take it away
        self.assertEqual(Track.objects.filter(title__startswith="Damaged").count(), 0)
        self.shot(page, "desktop-bulk-outcome")

    def test_select_all_matching_and_hold(self):
        page = self.open(EVERY_DAY)
        self.wait_rows(page, 8)
        page.click('[data-chip="damaged"]')
        self.wait_rows(page, 2)
        page.get_by_role("button", name="Select all matching the filters").click()
        page.get_by_text("All 2 matching Tracks selected").wait_for()
        page.get_by_role("button", name="Hold…").click()
        page.locator('form[data-confirm="hold"]').get_by_role("button", name="Hold 2 Tracks").click()
        page.get_by_text("2 held, 0 blocked, 0 failed.").wait_for()
        self.assertEqual(MediaReview.objects.filter(current=True, decision="held").count(), 2)

    def test_file_names_a_browser_or_the_server_rewrites_still_match_their_entry(self):
        UploadSession.objects.all().delete()
        page = self.open("/library/import/")
        page.select_option("#impCategory", str(self.category.pk))
        sound = (self.folder / "Clean.wav").read_bytes()
        names = ['12" Mix.wav', "Rock &amp; Roll.wav", "A\\B Side.wav", "Caf\u00e9 d'\u00c9t\u00e9.wav", "x" * 300 + ".wav"]
        page.set_input_files("#impFileInput", [{"name": name, "mimeType": "audio/wav", "buffer": sound} for name in names])
        page.wait_for_function("document.querySelector('.imp-summary')?.textContent.startsWith('5 of 5')")
        session = UploadSession.objects.get()
        self.assertEqual(list(session.items.order_by("position").values_list("original_filename", "result")),
                         [(name, "imported") for name in names])

    def test_library_and_track_detail_delete_say_what_cannot_be_deleted(self):
        busy, free, shown = self.tracks["Clean"], self.tracks["Hidden"], self.tracks["Amber"]
        PlaylistItem.objects.create(playlist=Playlist.objects.create(name="Morning"), track=busy, position=1)
        said, answer = [], []

        def dialog(box):
            said.append(box.message)
            box.accept() if box.type == "alert" or answer.pop(0) else box.dismiss()

        page = self.open("/library/")
        page.on("dialog", dialog)
        for track in (busy, free):
            page.locator(f"#trackBody tr[data-id='{track.pk}'] input[type=checkbox]").check()
        answer.append(False)                                   # read the confirmation, and say no
        page.click("#bulkDeleteBtn")
        page.wait_for_function("() => true")
        self.until(lambda: said)
        self.assertIn("Delete 1 track permanently?", said[0])
        self.assertIn("playlist 'Morning'", said[0])
        self.assertTrue(Track.objects.filter(pk=free.pk).exists())
        answer.append(True)
        page.click("#bulkDeleteBtn")
        page.locator(f"#trackBody tr[data-id='{free.pk}']").wait_for(state="detached")
        self.assertFalse(Track.objects.filter(pk=free.pk).exists())
        self.assertTrue(Track.objects.filter(pk=busy.pk).exists())

        detail = self.open(f"/track/{shown.pk}/")
        detail.on("dialog", dialog)
        path = Path(shown.filepath)
        data = path.read_bytes()
        path.write_bytes(data + b"\0\0")                        # replaced while the page is open
        answer.append(True)
        del said[:]
        detail.click("#deleteTrackBtn")
        self.until(lambda: len(said) == 2)
        self.assertIn("its file changed", said[1])
        self.assertTrue(Track.objects.filter(pk=shown.pk).exists())
        detail.reload()
        answer.append(True)
        detail.click("#deleteTrackBtn")
        detail.wait_for_url("**/library/")
        self.assertFalse(Track.objects.filter(pk=shown.pk).exists())
        self.assertEqual(self.errors, [])

    def until(self, true, timeout=10):
        end = time.monotonic() + timeout
        while not true():
            self.assertLess(time.monotonic(), end, "waited too long")
            self.context.pages[-1].wait_for_timeout(50)

    def test_report_deletion_asks_first_and_keeps_the_media(self):
        page = self.open(EVERY_DAY)
        self.wait_rows(page, 8)
        older = UploadSession.objects.order_by("created_at").first()
        box = page.locator(f'[data-session="{older.key}"] input[type=checkbox]')
        box.check()
        page.once("dialog", lambda dialog: dialog.dismiss())
        page.click("#uhDelete")
        self.assertEqual(UploadSession.objects.count(), 2)
        page.once("dialog", lambda dialog: dialog.accept())
        page.click("#uhDelete")
        self.wait_rows(page, 7)
        self.assertEqual((UploadSession.objects.count(), Track.objects.count()), (1, 6))

    def test_phone_and_tablet(self):
        for name, size in (("phone", {"width": 390, "height": 844}), ("tablet", {"width": 820, "height": 1180})):
            with self.subTest(name):
                page = self.open(EVERY_DAY, self.context_for(self.operator, **size))
                self.wait_rows(page, 8)
                self.assertLessEqual(page.evaluate(OVERFLOW), 0)
                self.shot(page, name)
                self.row(page, "Hidden").get_by_role("button", name="Play Fixture Hidden").click()
                page.get_by_role("button", name="Hidden part at 0:12").wait_for()
                self.row(page, "Damaged one").get_by_role("button", name="Review").click()
                page.locator("#uhRows tr.uh-detail").get_by_role("button", name="Accept as-is…").wait_for()
                self.assertLessEqual(page.evaluate(OVERFLOW), 0)
                self.shot(page, f"{name}-review")

    def test_a_refresh_while_analysis_runs_keeps_an_open_review(self):
        page = self.open(EVERY_DAY)
        self.wait_rows(page, 8)
        self.assertEqual(self.chip(page, "analyzing"), "1")
        self.row(page, "Damaged one").get_by_role("button", name="Review").click()
        page.locator("#uhRows tr.uh-detail").get_by_role("button", name="Accept as-is…").click()
        page.get_by_label("Reason (optional)").first.fill("half written")
        UploadItem.objects.filter(track=self.tracks["Waiting"]).update(condition="excellent", analysis="complete")
        page.wait_for_function("document.querySelector('[data-chip=\"analyzing\"] b').textContent === '0'", timeout=20000)
        self.assertEqual(page.get_by_label("Reason (optional)").first.input_value(), "half written")
