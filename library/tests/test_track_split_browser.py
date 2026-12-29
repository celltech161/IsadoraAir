"""The Split Track page in Chromium, on generated audio: the three ways in, suggested and hand-set boundaries, audition,
details for both parts, the choice of Track, staging, a refused application and the finished split.

Set MEDIA_REVIEW_SHOTS to print screenshots as base64 (the test sandbox cannot write outside its own directory)."""
import subprocess
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings

from library.models import MediaRemediation, Playlist, PlaylistItem, Track, UploadConfig, UploadItem
from library.services import library_duplicate_resolution as engine_view, media_publication as mp, upload_history
from library.tests.test_media_review_browser import OVERFLOW, ReviewBrowser
from library.tests.test_track_split import HIDDEN, generate, pcm
from library.tests.test_upload_history import RestoresOverContentTypes

SIZES = {"desktop": (1366, 900), "tablet": (820, 1180), "phone": (390, 844)}


class TrackSplitChromiumTests(RestoresOverContentTypes, ReviewBrowser):
    def setUp(self):
        super().setUp()
        lib, src = self.folder / "lib", self.folder / "src"
        (lib / "REVIEW").mkdir(parents=True)
        src.mkdir()
        self.enterContext(override_settings(LIBRARY_ROOT=str(lib)))
        self.engine = {"decks": {"A": None, "B": None}, "queue": [], "log_id": None}
        self.enterContext(patch.object(engine_view, "_engine_state", side_effect=lambda: (self.engine, "")))
        source = generate(src / "combined.flac", HIDDEN)
        subprocess.run(["metaflac", "--set-tag=TITLE=First Song / Hidden Song", "--set-tag=ARTIST=The Band",
                        "--set-tag=ALBUM=Debut", str(source)], check=True)
        mp.publish([(source, lib / "REVIEW" / "combined.flac")])
        self.worker()
        self.track = Track.objects.get()
        Track.objects.filter(pk=self.track.pk).update(ready2air=True)

    def worker(self):
        call_command("analyze_tracks", stdout=StringIO())

    def pictures(self, page, name):
        for size, (width, height) in SIZES.items():
            page.set_viewport_size({"width": width, "height": height})
            page.wait_for_timeout(150)
            self.assertLessEqual(page.evaluate(OVERFLOW), 0, f"{name} {size}")
            self.shot(page, f"{name}-{size}")
        page.set_viewport_size({"width": 1366, "height": 900})

    def notice_links(self, page, *tracks):
        self.assertIn("Split completed.", page.inner_text("#splitNotice"))
        self.assertEqual([link.get_attribute("href") for link in page.locator("#splitNotice li a").all()],
                         [f"/track/{pk}/" for pk in tracks])

    def split_through(self, page, keep="a"):
        """From the editor to the published split; leaves the page to find out for itself."""
        self.editor(page)
        page.fill("#ts-a-title", "First Song")
        page.fill("#ts-b-title", "Hidden Song")
        page.check(f'[name="keep"][value="{keep}"]')
        page.click("#tsStage")
        page.get_by_text("Preparing a candidate").wait_for()
        self.worker()
        page.get_by_text("Check both parts, then apply").wait_for()
        self.assertIn("/split/", page.url)                                          # prepared is not finished
        page.get_by_role("button", name="Apply Split…").click()
        page.get_by_role("button", name="Yes, apply").click()
        page.get_by_text("Waiting to be applied").first.wait_for()
        self.assertIn("/split/", page.url)
        self.worker()
        op = MediaRemediation.objects.first()
        self.assertEqual(op.state, "completed", op.detail)
        return op

    def listed(self):
        session = upload_history.register(self.operator, [("combined.flac", 10)])
        upload_history.imported(session.items.get(), self.track, size=10)
        upload_history.settle(session)
        upload_history.qualify(self.track.pk)

    def editor(self, page):
        try:
            page.wait_for_function("document.getElementById('tsEndA') && document.getElementById('tsEndA').value !== ''")
        except Exception:
            print("EDITOR", page.url, page.inner_text("body")[:900], self.errors)
            raise

    def times(self, page):
        def seconds(text):
            minutes, rest = text.split(":")
            return int(minutes) * 60 + float(rest)
        return seconds(page.input_value("#tsEndA")), seconds(page.input_value("#tsStartB"))

    def playing_at(self, page, low, high):
        page.wait_for_function("([low, high]) => { const a = document.getElementById('tsAudio');"
                               " return !a.paused && a.currentTime >= low && a.currentTime < high; }", arg=[low, high])

    def test_from_track_detail_through_to_the_finished_split(self):
        page = self.open(f"/track/{self.track.pk}/")
        page.get_by_role("button", name="Split Track…").first.click()
        page.wait_for_url("**/split/*")
        self.editor(page)
        end_a, start_b = self.times(page)
        self.assertAlmostEqual(end_a, 70, delta=0.3)
        self.assertAlmostEqual(start_b, 95, delta=0.3)
        self.assertIn("A quiet gap was detected", page.inner_text("#tsSuggestion"))
        self.pictures(page, "1-suggested")

        # By hand: typed, nudged, from the playback position, by dragging the line, and back to the detected gap.
        page.fill("#tsEndA", "1:09.500")
        page.press("#tsEndA", "Enter")
        page.click('[data-nudge="a:0.1"]')
        self.assertAlmostEqual(self.times(page)[0], 69.6, places=3)
        page.click("#tsContiguous")
        self.assertEqual(*self.times(page))
        page.fill("#tsStartB", "9:99")
        page.press("#tsStartB", "Enter")
        self.assertIn("inside the recording", page.inner_text("#tsMessage"))
        box = page.locator("#tsCanvas").bounding_box()
        start = box["x"] + box["width"] * self.times(page)[0] / 115
        page.mouse.move(start, box["y"] + 40)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] * 0.55, box["y"] + 40, steps=5)
        page.mouse.up()
        self.assertGreater(abs(self.times(page)[0] - self.times(page)[1]), 1)
        page.click('[data-zoom="b"]')
        page.click('[data-zoom="fit"]')
        page.get_by_role("button", name="Use gap").first.click()
        end_a, start_b = self.times(page)
        self.pictures(page, "2-manual")

        # One player: the end of the first part, where it stops, then the second part.
        page.click('[data-play="a-end"]')
        self.playing_at(page, end_a - 5.2, end_a)
        page.click('[data-play="b"]')
        self.playing_at(page, start_b - 0.2, start_b + 4)
        page.evaluate("document.getElementById('tsAudio').pause()")
        self.assertEqual(page.locator("audio").count(), 1)

        page.fill("#ts-a-title", "First Song")
        page.fill("#ts-b-title", "Hidden Song")
        page.fill("#ts-b-artist", "Guest")
        page.fill("#ts-b-year", "1999")
        self.assertTrue(page.is_checked('[data-part="a"] [name="ready2air"]'))
        self.assertFalse(page.is_checked('[data-part="b"] [name="ready2air"]'))
        page.check('[name="keep"][value="b"]')
        self.assertIn("Keeps Track", page.inner_text('[data-part="b"] [data-role]'))
        self.assertTrue(page.is_disabled("#ts-b-category"))
        self.assertTrue(page.is_checked('[data-part="b"] [name="ready2air"]'))
        self.assertFalse(page.is_checked('[data-part="a"] [name="ready2air"]'))
        page.check('[name="keep"][value="a"]')
        self.pictures(page, "3-metadata-and-track")

        page.click("#tsStage")
        page.get_by_text("Preparing a candidate").wait_for()
        page.reload()
        page.get_by_text("Preparing a candidate").wait_for()
        original = pcm(self.track.filepath)
        self.worker()
        page.get_by_text("Check both parts, then apply").wait_for()
        self.assertIn("checksum and length agree", page.inner_text("#tsStatus"))
        page.get_by_role("button", name="Listen to this part").nth(1).click()
        page.wait_for_function("(() => { const a = document.getElementById('tsAudio'); return a.src.includes('/b/audio/')"
                               " && !a.paused && a.duration > 19 && a.duration < 21; })()")
        page.evaluate("document.getElementById('tsAudio').pause()")
        self.pictures(page, "4-staged")

        # Refused while the Track is on a deck; nothing changes and the parts stay.
        self.engine["decks"]["A"] = {"track_id": self.track.pk}
        page.get_by_role("button", name="Apply Split…").click()
        page.get_by_role("button", name="Yes, apply").click()
        page.wait_for_function("document.getElementById('tsMessage').innerText.includes('loaded on a playback deck')")
        self.assertEqual(pcm(self.track.filepath), original)
        self.pictures(page, "5-refused")
        self.engine["decks"]["A"] = None

        page.get_by_role("button", name="Apply Split…").click()
        page.get_by_role("button", name="Yes, apply").click()
        page.get_by_text("Waiting to be applied").first.wait_for()
        self.worker()
        page.locator("#splitNotice").wait_for()                                    # back where the split was started
        self.pictures(page, "6-applied")
        op = MediaRemediation.objects.get()
        self.assertEqual(op.result["tracks"]["a"], self.track.pk)
        second = Track.objects.get(pk=op.result["tracks"]["b"])
        self.assertEqual((second.title, second.artist.name, second.year, second.ready2air), ("Hidden Song", "Guest", 1999, False))
        self.assertEqual(page.url, f"{self.live_server_url}/track/{self.track.pk}/?split_done={op.pk}")
        self.notice_links(page, self.track.pk, second.pk)
        page.get_by_text("Split: ").first.wait_for()
        self.assertIn(f"Track {second.pk}", page.inner_text("#reviewDesk") + page.content())
        self.assertEqual(self.errors, [])

    def test_a_use_added_after_the_preparation_is_shown_and_confirmed(self):
        page = self.open(f"/track/{self.track.pk}/split/")
        self.editor(page)
        page.fill("#ts-a-title", "First Song")
        page.fill("#ts-b-title", "Hidden Song")
        page.click("#tsStage")
        page.get_by_text("Preparing a candidate").wait_for()
        self.worker()
        page.get_by_text("Check both parts, then apply").wait_for()
        self.assertEqual(page.locator("#tsConfirmUses").count(), 0)
        playlist = Playlist.objects.create(name="Evening")
        PlaylistItem.objects.create(playlist=playlist, track=self.track, position=0)

        # The page is older than the playlist: it is refused, then shows what is new and asks.
        page.get_by_role("button", name="Apply Split…").click()
        page.get_by_role("button", name="Yes, apply").click()
        page.wait_for_function("document.getElementById('tsMessage').innerText.includes('since the page showed it')")
        page.locator("#tsConfirmUses").wait_for()
        self.assertIn("1 new: playlist entry", page.inner_text("#tsStatus"))
        self.assertIn("playlists Evening", page.inner_text("#tsStatus"))
        page.get_by_role("button", name="Apply Split…").click()
        page.get_by_role("button", name="Yes, apply").click()
        page.wait_for_function("document.getElementById('tsMessage').innerText.includes('Confirm that you have seen it')")
        self.assertEqual(MediaRemediation.objects.get().state, "ready")
        self.pictures(page, "8-uses-changed")

        page.locator("#tsConfirmUses").check()
        page.get_by_role("button", name="Apply Split…").click()
        page.get_by_role("button", name="Yes, apply").click()
        page.get_by_text("Waiting to be applied").first.wait_for()
        self.worker()
        page.locator("#splitNotice").wait_for()                                    # opened by hand: no origin is known
        self.assertIn(f"/track/{self.track.pk}/?split_done=", page.url)
        self.assertEqual(self.errors, [])

    def test_the_other_ways_in_and_a_choice_that_is_blocked(self):
        playlist = Playlist.objects.create(name="Evening")
        PlaylistItem.objects.create(playlist=playlist, track=self.track, position=0)
        session = upload_history.register(self.operator, [("combined.flac", 10)])
        upload_history.imported(session.items.get(), self.track, size=10)
        upload_history.settle(session)
        upload_history.qualify(self.track.pk)
        self.assertEqual(UploadItem.objects.get().hidden_state, "found")

        page = self.open("/reports/uploads/")
        page.locator("#uhRows tr.uh-file").first.wait_for()
        page.get_by_role("button", name="Review", exact=True).click()
        page.get_by_role("link", name="Split Track…").click()
        page.wait_for_url(f"**/track/{self.track.pk}/split/*")
        self.editor(page)
        self.assertIn("playlists Evening", page.inner_text("#tsUses"))
        page.check('[name="keep"][value="new"]')
        self.assertIn("It is in a playlist", page.inner_text("#tsBlocked"))
        self.assertTrue(page.is_disabled("#tsStage"))
        self.pictures(page, "7-blocked")

        page.goto(self.live_server_url + "/reports/")
        page.locator(".rpt-tab", has_text="Hidden").click()
        page.click("#htScanBtn")
        page.locator("#htResultsPanel a", has_text="Split").first.click()
        page.wait_for_url(f"**/track/{self.track.pk}/split/*")
        self.editor(page)
        self.assertEqual(self.errors, [])

    def test_the_headings_are_inside_their_cards(self):
        page = self.open(f"/track/{self.track.pk}/split/")
        self.editor(page)
        for size, (width, height) in SIZES.items():
            page.set_viewport_size({"width": width, "height": height})
            page.wait_for_timeout(100)
            boxes = page.evaluate("""() => [...document.querySelectorAll('#tsForm [data-part]')].map(card => {
              const c = card.getBoundingClientRect(), h = card.querySelector('h2').getBoundingClientRect(),
                    f = card.querySelector('.ts-fields').getBoundingClientRect();
              return {inside: h.top > c.top + 4 && h.left > c.left + 4 && h.right < c.right && h.bottom <= f.top,
                      aligned: Math.abs(h.left - f.left) < 1, left: c.left, top: c.top, bottom: c.bottom}; })""")
            self.assertEqual([(b["inside"], b["aligned"]) for b in boxes], [(True, True)] * 2, size)
            stacked = boxes[1]["top"] >= boxes[0]["bottom"]
            self.assertEqual(stacked, size != "desktop", size)
            self.assertLessEqual(page.evaluate(OVERFLOW), 0, size)
            page.locator(".ts-parts").scroll_into_view_if_needed()
            page.evaluate("window.scrollBy(0, document.querySelector('.ts-parts').getBoundingClientRect().top - 60)")
            self.shot(page, f"cards-{size}")
        for name in ("First part (A)", "Second part (B)"):                          # the grouping a screen reader announces
            group = page.get_by_role("group", name=name)
            self.assertEqual(group.count(), 1)
            self.assertEqual(group.get_by_label("Title").count(), 1)
        self.assertEqual(self.errors, [])

    def test_back_to_the_upload_report_as_it_was(self):
        self.listed()
        page = self.open("/reports/uploads/?date_from=&date_to=")
        page.locator("#uhRows tr.uh-file").first.wait_for()
        page.click("#uhMoreBtn")
        page.select_option("#fHidden", "found")
        page.select_option("#fCategory", index=1)
        category = page.input_value("#fCategory")
        page.click('[data-sort="title"]')
        page.wait_for_function("location.search.includes('sort=title')")
        page.locator("#uhRows tr.uh-file").first.wait_for()
        page.get_by_role("button", name="Review", exact=True).click()
        page.get_by_role("link", name="Split Track…").click()
        page.wait_for_url("**/split/*")
        self.assertIn("Media Upload History", page.inner_text(".ts-row >> nth=0"))
        op = self.split_through(page)
        page.locator("#splitNotice").wait_for()
        self.assertIn("/reports/uploads/?", page.url)
        self.notice_links(page, *(op.result["tracks"][part] for part in "ab"))
        page.wait_for_function("document.querySelectorAll('#fCategory option').length > 1 && !document.querySelector('[data-early]')")
        self.assertEqual((page.input_value("#fHidden"), page.input_value("#fCategory"), page.input_value("#uhSort"),
                          page.input_value("#fFrom")), ("found", category, "title", ""))
        self.assertTrue(page.is_visible("#uhMore"))
        self.pictures(page, "9-back-to-uploads")

        # Again and again: a reload, Back, and the old address of the split. Nothing is split a second time.
        page.reload()
        page.locator("#splitNotice").wait_for()
        page.go_back()
        page.goto(f"{self.live_server_url}/track/{self.track.pk}/split/{op.pk}/done/")
        page.locator("#splitNotice").wait_for()
        page.goto(f"{self.live_server_url}/track/{self.track.pk}/split/")
        page.get_by_text("Split completed").wait_for()
        self.assertFalse(page.is_visible("#tsForm"))
        self.worker()
        self.assertEqual((MediaRemediation.objects.count(), Track.objects.count()), (1, 2))
        page.get_by_role("button", name=f"Split Track {self.track.pk} again…").click()
        self.editor(page)
        self.assertTrue(page.is_visible("#tsForm"))
        self.assertEqual(self.errors, [])

    def test_back_to_the_hidden_track_results_without_another_scan(self):
        page = self.open("/reports/")
        scans = []
        page.on("request", lambda request: scans.append(request.url) if "hidden" in request.url and request.method == "POST" else None)
        page.locator(".rpt-tab", has_text="Hidden").click()
        page.fill("#ht_min_silence_seconds", "7")
        page.click("#htScanBtn")
        page.locator("#htResultsPanel a", has_text="Split").first.click()
        page.wait_for_url("**/split/*")
        before = len(scans)
        self.assertGreater(before, 0)
        op = self.split_through(page, keep="b")
        page.locator("#splitNotice").wait_for()
        self.assertIn("/reports/?scan=kept", page.url)
        self.notice_links(page, *(op.result["tracks"][part] for part in "ab"))
        self.assertTrue(page.is_visible("#htResultsPanel"))
        self.assertIn("Not scanned again since", page.inner_text("#htStatus"))
        self.assertIn("split since this scan", page.inner_text("#htResultsPanel"))
        self.assertEqual(page.input_value("#ht_min_silence_seconds"), "7")
        self.assertEqual(len(scans), before)
        self.pictures(page, "10-back-to-hidden")
        self.assertEqual(self.errors, [])

    def test_two_new_tracks_lead_to_the_first_of_them(self):
        page = self.open(f"/track/{self.track.pk}/")
        page.get_by_role("button", name="Split Track…").first.click()
        page.wait_for_url("**/split/*")
        op = self.split_through(page, keep="new")
        page.locator("#splitNotice").wait_for()
        made = [op.result["tracks"][part] for part in "ab"]
        self.assertNotIn(self.track.pk, made)
        self.assertIn(f"/track/{made[0]}/?split_done=", page.url)
        self.notice_links(page, *made)
        self.assertIn("keeps the whole recording", page.inner_text("#splitNotice"))
        self.assertEqual(self.errors, [])

    def test_a_failed_split_stays_on_its_page_and_says_why(self):
        page = self.open(f"/track/{self.track.pk}/split/?return=/reports/uploads/")
        self.editor(page)
        page.fill("#ts-a-title", "First Song")
        page.fill("#ts-b-title", "Hidden Song")
        with patch("library.services.track_split.prepare", side_effect=RuntimeError("made to fail")):
            page.click("#tsStage")
            page.get_by_text("Preparing a candidate").wait_for()
            self.worker()
            self.worker()
        page.get_by_text("The split was not made").wait_for()
        self.assertIn("/split/", page.url)
        self.assertEqual(Track.objects.count(), 1)

    def test_a_reader_gets_no_way_in(self):
        from django.contrib.auth.models import User
        reader = User.objects.create_user("reader", password="pw", is_staff=False)
        context = self.context_for(reader)
        page = context.new_page()
        page.goto(f"{self.live_server_url}/track/{self.track.pk}/split/")
        self.assertTrue(page.url.endswith("/welcome/"), page.url)                   # no privileges: not even a page
        answer = context.request.get(f"{self.live_server_url}/api/tracks/{self.track.pk}/split/", max_redirects=0)
        self.assertIn(answer.status, (302, 403))
