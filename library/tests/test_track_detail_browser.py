"""Track Detail's single player, Integrity status, cards and save buttons in a real browser, on generated audio."""
import threading
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.db import connection
from django.utils import timezone

from library.models import (AnalysisConfig, MediaReview, Track, TrackAnalysisJob, TrackIntegrityCheck, TrackPlaybackCheck)
from library.services import audio_identity, media_health, media_integrity, media_review, waveform_cache
from library.tests.test_media_review_browser import OVERFLOW, ReviewBrowser
from library.tests.test_waveform_integrity_package_b import _audio

SIZES = {"desktop": (1280, 900), "tablet": (820, 1180), "mobile": (390, 844)}
ACCEPT, HOLD, RELEASE = "Accept as-is…", "Hold: needs repair or replacement…", "Release hold…"


class TrackDetailBrowserTests(ReviewBrowser):
    def worker(self):
        def body():
            try:
                with patch.object(media_health, "_gstreamer_decode", return_value={"status": "ok", "probe": {"status": "eos"}}):
                    call_command("analyze_tracks", stdout=StringIO())
            finally:
                connection.close()
        thread = threading.Thread(target=body)
        thread.start()
        thread.join(40)
        self.assertFalse(thread.is_alive())

    def healthy(self, name="Healthy song", analyzed=True, seconds=25, **fields):
        path = _audio(self.folder / f"{name.replace(' ', '_')}.flac", seconds=seconds)
        track = Track.objects.create(**{"filepath": str(path), "filename": path.name, "title": name, "artist": self.artist,
                                        "category": self.category, "duration_seconds": seconds, "format": "flac", "channels": 2,
                                        "sample_rate": 44100, "bit_depth": 16, "ready2air": True, **fields})
        if analyzed:
            self.worker()
            track.refresh_from_db()
        return track

    def detail(self, track, context=None):
        return self.open(f"/track/{track.pk}/", context)

    def pill(self, page, text):
        page.wait_for_function("t => document.getElementById('integrityText').textContent === t", arg=text)

    def saved(self, page, text="Saved"):
        page.wait_for_function("t => [...document.querySelectorAll('.js-save-msg')].every(m => m.textContent.startsWith(t))", arg=text)

    def test_the_cards(self):
        track = self.healthy()
        page = self.detail(track)
        self.pill(page, "Excellent")
        self.assertEqual(page.locator("audio:not([data-vt-preview])").count(), 1)
        self.assertEqual(page.locator("#fileInfoSection audio").count(), 0)
        self.assertEqual([t.strip() for t in page.locator("#fileInfoSection .field-row > label").all_text_contents() if t.strip()], [
            "Duration", "Format", "Bitrate", "Sample Rate", "Channels", "Bit Depth", "Filename", "File Path", "Integrity", "Date Added",
            "Play Count", "Last Played"])
        self.assertEqual((page.inner_text("#fileFolder"), page.inner_text("#fileName")),
                         (str(self.folder), Path(track.filepath).name))
        cards = {card.locator("h2").first.text_content().split("\n")[0].strip():
                 [b.strip() for b in card.locator(".card-actions button").all_text_contents()]
                 for card in page.locator(".detail-section").all() if card.locator(".card-actions").count()}
        self.assertEqual(cards, {"Metadata": ["Read Track Metadata", "Save Changes"], "Scheduling": ["Save Changes"],
                                 "Cue Points": ["Reanalyze Track", "Refresh Waveform", "Reset Cue Points", "Save Changes"], "File Info": ["Delete Track"]})
        self.assertNotIn("Ready to Air", page.text_content("#fileInfoSection"))
        self.assertFalse(page.evaluate("document.getElementById('integrityDetails').open"))
        self.assertEqual(page.inner_text("#integritySummary"), "")
        page.click("#integrityDetails summary")
        details = page.inner_text("#integrityDetails")
        for text in ("Checksum: Verified", "On-air decoder", "Not checked"):
            self.assertIn(text, details)
        self.assertEqual(self.errors, [])

    def test_every_save_button_saves_the_page_once(self):
        track = self.healthy(analyzed=False)
        page = self.detail(track)
        sent = []
        page.on("dialog", lambda d: d.accept())                              # replacing the Hook In saved, so locked, before
        page.on("request", lambda r: r.method == "PATCH" and sent.append(r.url))
        for n, card in enumerate(("Metadata", "Scheduling", "Cue Points")):
            page.fill("#f_composer", f"Composer {n}")
            page.fill("#f_alt_send_text", f"Text {n}")
            page.fill("#f_hook_in_seconds", f"{n + 1}")
            button = page.locator(".detail-section", has=page.locator("h2", has_text=card)).locator(".js-save")
            busy = button.evaluate("b => { b.click(); const all = [...document.querySelectorAll('.js-save')]; "
                                   "all.forEach(o => o.click()); saveTrack(); return all.map(o => o.disabled); }")
            self.assertEqual(busy, [True] * 3)
            page.wait_for_function("[...document.querySelectorAll('.js-save')].every(b => !b.disabled)")
            self.saved(page)
            track.refresh_from_db()
            self.assertEqual((track.composer, track.alt_send_text, track.hook_in_seconds, len(sent)),
                             (f"Composer {n}", f"Text {n}", n + 1, n + 1))
        page.route("**/api/tracks/*/", lambda route: route.abort() if route.request.method == "PATCH" else route.continue_())
        page.locator(".js-save").first.click()
        self.saved(page, "Save failed")
        self.assertEqual(page.locator(".js-save:disabled").count(), 0)
        self.assertEqual(self.errors, [])

    def test_a_tag_edit_keeps_the_waveform_verified_and_the_player_goes_on(self):
        track = self.healthy()
        page = self.detail(track)
        self.pill(page, "Excellent")
        page.wait_for_function("document.getElementById('waveTrust').dataset.status")
        trusted = page.get_attribute("#waveTrust", "data-status")
        page.evaluate("audioEl.currentTime = 7")
        old = page.get_attribute("#trackPlayer", "src")
        page.fill("#f_title", "Renamed")
        page.locator(".js-save").first.click()
        self.saved(page)
        page.wait_for_function("old => audioEl.getAttribute('src') !== old && Math.abs(audioEl.currentTime - 7) < 0.5", arg=old)
        self.assertTrue(waveform_cache.validate(Track.objects.get(pk=track.pk)).trusted)
        page.wait_for_function("t => document.getElementById('waveTrust').dataset.status === t", arg=trusted)
        self.pill(page, "Excellent")
        page.click("#wavePlayBtn")
        page.wait_for_function("audioEl.currentTime > 7.2")
        # What cannot be compared at once is analyzed in the background, and the page follows it.
        with patch.object(audio_identity, "compute_fd", side_effect=audio_identity.IdentityUnavailable("slow", "time_limit")):
            page.fill("#f_title", "Renamed again")
            page.locator(".js-save").first.click()
            self.saved(page, "Saved. The waveform is being verified again")
        self.pill(page, "Analyzing")
        self.worker()
        self.pill(page, "Excellent")
        self.assertEqual(self.errors, [])

    def test_listening_and_deciding_with_the_one_player(self):
        track = self.suspect("decide")
        page = self.detail(track)
        row = page.locator(".wave-transport")
        row.get_by_role("button", name=ACCEPT).wait_for()
        self.assertEqual(row.get_by_role("button", name=RELEASE).count(), 0)
        boxes = [page.locator(s).bounding_box()["x"] for s in ("#wavePlayBtn", ".wave-time", "#lastSecondsBtn", "#reviewActions")]
        self.assertEqual(boxes, sorted(boxes))
        self.assertTrue(page.is_hidden("#waveformView"))                     # no waveform, and still a player
        row.get_by_role("button", name="Last 20 seconds").click()
        page.wait_for_function("audioEl.currentTime > 5.1 && !audioEl.paused")
        row.get_by_role("button", name=ACCEPT).click()
        desk = page.locator("#reviewDesk")
        desk.get_by_label("Reason (optional)").fill("Fine")
        desk.get_by_role("button", name="Accept as-is", exact=True).click()
        self.pill(page, "Damaged · Accepted as-is")
        self.assertEqual(page.get_attribute("#integrityPill", "data-status"), "damaged")          # never green
        row.get_by_role("button", name=HOLD).click()
        desk.get_by_role("button", name="Hold", exact=True).click()
        self.pill(page, "Damaged · Held")
        self.assertFalse(page.is_checked("#f_ready2air"))
        row.get_by_role("button", name=RELEASE).click()
        desk.get_by_role("button", name="Release", exact=True).click()
        self.pill(page, "Damaged")
        self.assertEqual(list(MediaReview.objects.order_by("pk").values_list("decision", flat=True)), ["accepted", "held", "resolved"])
        self.assertIn("Fine", page.text_content("#integrityDetails"))
        self.assertEqual(self.errors, [])

    def test_a_decision_about_another_file_is_refused_and_an_old_one_named(self):
        track = self.suspect("changing")
        page = self.detail(track)
        page.get_by_role("button", name=ACCEPT).first.click()
        old = page.get_attribute("#trackPlayer", "src")
        _audio(Path(track.filepath), seconds=24)
        self.assertEqual(page.evaluate("u => fetch(u).then(r => r.status)", old), 409)
        page.locator("#reviewDesk").get_by_role("button", name="Accept as-is", exact=True).click()
        page.locator("#reviewDesk").get_by_text("Nothing was recorded").wait_for()
        self.assertFalse(MediaReview.objects.exists())
        self.assertNotEqual(page.get_attribute("#trackPlayer", "src"), old)
        # Checked again, accepted, and then changed.
        TrackIntegrityCheck.objects.update(source=audio_identity.stat_source(track.filepath))
        page.reload()
        page.get_by_role("button", name=ACCEPT).first.click()
        page.locator("#reviewDesk").get_by_role("button", name="Accept as-is", exact=True).click()
        self.pill(page, "Damaged · Accepted as-is")
        _audio(Path(track.filepath), seconds=23)
        page.reload()
        self.pill(page, "Needs Review · Earlier acceptance outdated")
        self.assertEqual(self.errors, [])

    def test_one_click_verifies_both_and_survives_a_refresh(self):
        track = self.healthy()
        before = Track.objects.filter(pk=track.pk).values().get()
        page = self.detail(track)
        self.pill(page, "Excellent")
        page.click("#integrityPill")
        self.pill(page, "Analyzing")
        page.click("#integrityPill")
        page.reload()
        self.pill(page, "Analyzing")
        self.assertIn("Waiting", page.inner_text("#integritySummary"))
        self.assertEqual((TrackIntegrityCheck.objects.get().state, TrackPlaybackCheck.objects.get().state), ("pending", "pending"))
        TrackIntegrityCheck.objects.update(state="running")
        page.get_by_text("Checking the file…").first.wait_for()
        TrackIntegrityCheck.objects.update(state="pending")
        self.worker()
        self.pill(page, "Excellent")
        page.wait_for_function("document.getElementById('integrityDetails').textContent.includes('played the file to its end')")
        self.assertIn("Audio completeness: Complete", page.text_content("#integrityStatus"))
        self.assertEqual(Track.objects.filter(pk=track.pk).values().get(), before)
        TrackPlaybackCheck.objects.update(outcome="inconclusive", detail="time limit")
        page.reload()
        self.pill(page, "Excellent")                                             # strict decoding is a separate answer
        page.wait_for_function("document.getElementById('integrityDetails').textContent.includes("
                               "'Playback was not verified: the check gave no answer about this file (time limit).')")
        Path(track.filepath).unlink()
        page.click("#integrityPill")
        page.get_by_text("nothing to verify").wait_for()
        self.assertEqual(self.errors, [])

    def test_the_cue_points_card(self):
        track = self.healthy()
        page = self.detail(track)
        page.get_by_text("Analyzed ").wait_for()
        page.fill("#f_next_start_seconds", "3.5")
        page.locator("#cuePointsSection .js-save").click()
        self.saved(page)
        page.wait_for_function("!document.getElementById('repickCueBtn').disabled")
        page.click("#cueLock_next_start_seconds")
        page.wait_for_function("document.getElementById('cueLock_next_start_seconds').getAttribute('aria-pressed') === 'false'")
        page.click("#repickCueBtn")
        page.wait_for_function("document.getElementById('reanalyzeMsg').textContent.startsWith('Cue points updated')")
        self.assertAlmostEqual(float(page.input_value("#f_next_start_seconds")), 2.5, delta=0.1)
        page.click("#reanalyzeBtn")
        page.locator("#cuePointsSection").get_by_text("Analysis pending").wait_for()
        self.pill(page, "Analyzing")
        self.worker()
        page.locator("#cuePointsSection").get_by_text("Waveform verified for the current audio.").wait_for()
        self.pill(page, "Excellent")
        self.assertEqual(self.errors, [])

    def test_a_contributor_sees_the_status_and_no_control(self):
        user = User.objects.create_user("contributor", password="pw")
        user.groups.add(Group.objects.get(name="Contributor"))
        track = self.suspect("own", uploaded_by=user)
        page = self.detail(track, self.context_for(user))
        self.pill(page, "Damaged")
        self.assertNotIn(str(self.folder), page.content())                   # nothing about the server's folders
        self.assertEqual(page.evaluate("document.getElementById('integrityPill').tagName"), "SPAN")
        self.assertEqual(page.locator(".js-save, #reanalyzeBtn, #deleteTrackBtn, #reviewActions button, #mediaReview").count(), 0)
        page.click("#lastSecondsBtn")
        page.wait_for_function("audioEl.currentTime > 5.1")
        self.assertEqual(page.evaluate("""() => fetch(`/api/tracks/${TRACK_ID}/verify/`, {method: 'POST',
            headers: {'X-CSRFToken': getCookie('csrftoken') || ''}}).then(r => r.status)"""), 403)
        self.assertEqual(self.errors, [])

    def test_every_status_at_every_size(self):
        AnalysisConfig.load()
        excellent = self.healthy()
        unknown = self.healthy("Not analyzed by anyone yet", analyzed=False, next_start_seconds=20.0)
        pending = self.healthy("Waiting song", analyzed=False)
        tracks = {name: self.suspect(name.replace("-", " ").capitalize()) for name in ("needs-review", "damaged", "accepted", "held")}
        check = TrackIntegrityCheck.objects.get(track=tracks["needs-review"])
        check.report["only_last_frame"] = True
        check.save()
        long = self.folder / ("a-folder-without-any-space-" + "x" * 90)
        long.mkdir()
        moved = long / ("a-file-name-without-any-space-" + "y" * 90 + ".wav")
        Path(tracks["damaged"].filepath).rename(moved)
        source = audio_identity.stat_source(moved)
        Track.objects.filter(pk=tracks["damaged"].pk).update(filepath=str(moved), filename=moved.name)
        TrackIntegrityCheck.objects.filter(track=tracks["damaged"]).update(source=source)
        TrackAnalysisJob.objects.filter(track=tracks["damaged"]).update(source=source)
        for name, action in (("accepted", "accept"), ("held", "hold")):
            data = media_review.describe(tracks[name].pk)
            media_review.decide(tracks[name].pk, action, user=self.operator, token=data["token"], need="replace" if action == "hold" else "")
        expected = {"excellent": (excellent, "Excellent"), "unknown": (unknown, "Unknown"), "analyzing": (pending, "Analyzing"),
                    "needs-review": (tracks["needs-review"], "Needs Review"), "damaged": (tracks["damaged"], "Damaged"),
                    "accepted": (tracks["accepted"], "Damaged · Accepted as-is"), "held": (tracks["held"], "Damaged · Held")}
        for size, (width, height) in SIZES.items():
            context = self.context_for(self.operator, width=width, height=height)
            for name, (track, text) in expected.items():
                with self.subTest(size=size, status=name):
                    page = self.detail(track, context)
                    self.pill(page, text)
                    decide = name in ("needs-review", "damaged")
                    if decide:
                        page.wait_for_function("document.querySelector('#reviewActions button')")
                        full = page.locator("#reviewActions > button", has_text="Accept as-is")
                        menu = page.locator("#reviewActions summary")
                        self.assertEqual((full.is_visible(), menu.is_visible()), (size != "mobile", size == "mobile"))
                    self.assertLessEqual(page.evaluate(OVERFLOW), 0)
                    self.assertLessEqual(page.evaluate("""Math.max(...[...document.querySelectorAll('.detail-section')].map(
                        e => e.getBoundingClientRect().right)) - document.getElementById('waveformWrap').getBoundingClientRect().right"""), 1)
                    self.assertTrue(page.is_visible("#wavePlayBtn") and page.is_visible("#lastSecondsBtn"))
                    page.wait_for_timeout(150)
                    self.shot(page, f"{size}-{name}")
                    if decide and size == "mobile":
                        menu.click()
                        self.assertLessEqual(page.evaluate(OVERFLOW), 0)
                        for item in page.locator(".menu-items button").all():
                            box = item.bounding_box()
                            self.assertTrue(box["x"] >= 0 and box["x"] + box["width"] <= width, box)
                        self.shot(page, f"{size}-{name}-menu")
                        page.locator(".menu-items").get_by_role("button", name=HOLD).click()
                        page.locator("#reviewDesk form").wait_for()
                        self.assertFalse(page.evaluate("document.querySelector('.review-menu').open"))
                        self.assertLessEqual(page.evaluate(OVERFLOW), 0)
                        # beside the player: only the controls wrap, and only once
                        self.assertLess(page.locator(".wave-transport").bounding_box()["height"], 110)
                    page.close()
            context.close()
        self.assertEqual(self.errors, [])
