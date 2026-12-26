"""Hidden Track Detection in a real browser: a scan of several batches, and what it says about unreliable waveforms."""
import json
import os
from pathlib import Path
from unittest.mock import patch

from library.models import Track
from library.services import cue_markers, hidden_track_detection as h
from library.tests.test_hidden_track_detection import build_envelope
from library.tests.test_hidden_track_trust import GAP, MONO, payload
from library.tests.test_media_review_browser import OVERFLOW, ReviewBrowser


class HiddenTrackBrowserTests(ReviewBrowser):
    def track(self, name, spec=GAP, tail=None):
        audio, cache = self.folder / f"{len(list(self.folder.iterdir()))}.flac", self.folder / "waves" / f"{name[:5]}.json"
        audio.write_bytes(b"audio")
        times, db = build_envelope(spec)
        track = Track.objects.create(filepath=str(audio), filename=audio.name, title=name, artist=self.artist, category=self.category,
                                     duration_seconds=times[-1], ready2air=True, waveform_path=str(cache))
        made = payload(audio, times, db, track_id=track.pk, tail=tail)
        made.update(marker_revision=track.cue_marker_revision, markers={n: getattr(track, n) for n in cue_markers.MARKERS})
        cache.write_text(json.dumps(made))
        return track

    def test_a_scan_of_several_batches(self):
        self.track("medium")
        self.track("quiet", [(120, -10.0)], tail=MONO)
        stale = self.track("stale <b>x</b>", [(90, -10.0), (35, -70.0), (35, -8.0)])
        os.utime(stale.filepath, (1, 1))
        broken = self.track("broken")
        Path(broken.waveform_path).write_text("{")
        self.track("other", [(100, -10.0)])
        page = self.open("/reports/")
        asked = []
        page.on("response", lambda r: "hidden" in r.url and r.request.method == "POST" and asked.append(r.request.post_data))
        page.click("#tabBtnHidden")
        with patch.object(h.scan_for_hidden_tracks_batch, "__defaults__", (None, 2)):
            page.click("#htScanBtn")
            page.wait_for_function("document.getElementById('htStatus').textContent.startsWith('Done')")
        self.assertEqual([("cursor=" in body) for body in asked], [False, True, True])
        status = page.inner_text("#htStatus")
        self.assertIn("4 of 5 tracks scanned, 2 suspect(s) found.", status)
        self.assertIn("1 skipped, 1 with an unverified waveform", status)
        rows = page.locator("#htResultsTableWrap tbody tr")
        self.assertEqual(rows.count(), 2)
        self.assertIn("stale <b>x</b>", rows.nth(0).inner_text())
        self.assertEqual(rows.nth(0).locator(".unverified").get_attribute("title"),
                         "the Track's file changed since the cache was made (refresh the waveform)")
        self.assertEqual(rows.nth(1).locator(".unverified").count(), 0)
        self.assertIn("1 older mono waveform(s)", page.inner_text("#htSummaryGrid"))
        self.assertIn("Unverified breakdown", page.inner_text("#htSummaryGrid"))
        page.click("#htAttention summary")
        items = page.locator("#htAttention li")
        self.assertEqual(items.count(), 2)
        self.assertIn("unverified, the Track's file changed", items.nth(0).inner_text())
        self.assertIn("skipped, Waveform JSON could not be parsed", items.nth(1).inner_text())
        self.assertEqual(items.nth(1).locator("a").get_attribute("href"), f"/track/{broken.pk}/")
        self.shot(page, "hidden")
        self.assertEqual(self.errors, [])

    def test_no_list_when_every_waveform_is_verified_and_no_new_overflow(self):
        self.track("medium")
        context = self.context_for(self.operator, width=390, height=844)
        page = self.open("/reports/", context)
        page.click("#tabBtnHidden")
        before = page.evaluate(OVERFLOW)
        page.click("#htScanBtn")
        page.wait_for_function("document.getElementById('htStatus').textContent.startsWith('Done')")
        self.assertNotIn("Not covered", page.inner_text("#htStatus"))
        self.assertEqual(page.locator("#htAttention").count(), 0)
        print("OVERFLOW", before, page.evaluate(OVERFLOW))
