"""Console / Remote DJ deck cards: every stored cue marker on the waveform, and the album title on Up Next.

The API and template contracts, then both pages in real Chromium using the isolated Console harness
(test_console_browser_2_23): every /api/ answer is a browser-side fixture and no engine command can be sent.
"""
import json
import re
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlparse

from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import SimpleTestCase, TestCase, override_settings

from library.models import Album, Artist, Track
from library.services import cue_markers
from library.tests import test_console_browser_2_23 as console

TEMPLATES = Path(__file__).resolve().parents[1] / "templates" / "library"
COLORS = {
    "cue_in_seconds": "#3b82f6", "cue_out_seconds": "#f59e0b", "next_start_seconds": "#f97373",
    "intro_until_seconds": "#a855f7", "sweep_start_seconds": "#eab308", "outro_starts_seconds": "#ec4899",
    "hook_in_seconds": "#22d3ee", "hook_out_seconds": "#14b8a6",
}
VALUES = {
    "cue_in_seconds": 4.0, "cue_out_seconds": 234.0, "next_start_seconds": 222.0, "intro_until_seconds": 20.0,
    "sweep_start_seconds": 36.0, "outro_starts_seconds": 200.0, "hook_in_seconds": 90.0, "hook_out_seconds": 120.0,
}
UNSET = dict.fromkeys(COLORS) | {"cue_in_seconds": 0.0}      # what a Track without markers stores


class MarkerListTests(SimpleTestCase):
    def test_the_deck_list_matches_track_detail_and_the_marker_authority(self):
        def listed(name, constant):
            text = (TEMPLATES / name).read_text(encoding="utf-8")
            block = text[text.index(f"const {constant} = ["):]
            return re.findall(r"key: '(\w+)'.*?color: '(#\w+)'", block[:block.index("];")])

        deck = listed("dashboard.html", "DECK_CUE_MARKERS")
        self.assertEqual(deck, listed("track_detail.html", "CUE_FIELDS"))
        self.assertEqual(dict(deck), COLORS)
        self.assertEqual({key for key, _ in deck}, set(cue_markers.MARKERS))


@override_settings(SECURE_SSL_REDIRECT=False)
class WaveformResponseTests(TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.waves = Path(directory.name)
        settings = override_settings(WAVEFORMS_DIR=str(self.waves))
        settings.enable()
        self.addCleanup(settings.disable)
        self.client.force_login(get_user_model().objects.create_superuser("deck-ui", "d@example.invalid", "x"))
        artist = Artist.objects.create(name="Deck UI Artist")
        self.album = Album.objects.create(title="Library Album", album_artist=artist)
        self.track = Track.objects.create(
            title="Song", artist=artist, album=self.album, filename="song.flac",
            filepath=str(self.waves / "song.flac"), duration_seconds=240, **VALUES)
        self.cache = self.waves / f"{self.track.pk}.json"

    def get(self):
        response = self.client.get(f"/api/waveform/{self.track.pk}/")
        return response.status_code, response.json()

    def test_markers_come_from_the_track_whether_or_not_cue_out_is_operational(self):
        self.cache.write_text(json.dumps({"samples_left": [1], "samples_right": [1], "album": "Not the library's"}))
        for enabled in (False, True):
            with self.subTest(enabled=enabled), override_settings(PLAYOUT_CUE_OUT_ENABLED=enabled):
                status, body = self.get()
                self.assertEqual((status, body["markers"], body["album"]), (200, VALUES, "Library Album"))

    def test_the_album_does_not_need_a_readable_waveform(self):
        self.assertEqual(self.get(), (404, {"error": "Waveform not found", "album": "Library Album"}))
        for content in ("{", "[]"):
            with self.subTest(content=content):
                self.cache.write_text(content)
                self.assertEqual(self.get(), (500, {"error": "Failed to read waveform", "album": "Library Album"}))

    def test_a_track_without_an_album_reports_an_empty_title(self):
        Track.objects.filter(pk=self.track.pk).update(album=None)
        self.assertEqual(self.get()[1]["album"], "")
        self.cache.write_text("{}")
        self.assertEqual(self.get()[1]["album"], "")


# Exact marker-colored pixels in the few columns around a time on the waveform, plus the painted rows.
MARKER_PROBE = """
([slot, seconds, duration, color]) => {
  const c = document.getElementById('npWaveform-' + slot), dpr = window.devicePixelRatio || 1;
  const rgb = [1, 3, 5].map(i => parseInt(color.slice(i, i + 2), 16));
  const x = Math.round(seconds / duration * c.width), left = Math.max(0, x - 2 * dpr);
  const width = Math.min(c.width - left, 4 * dpr);
  const d = c.getContext('2d').getImageData(left, 0, width, c.height).data;
  const rows = new Set();
  for (let i = 0; i < d.length; i += 4)
    if (rgb.every((v, k) => Math.abs(d[i + k] - v) <= 1) && d[i + 3] === 255) rows.add(Math.floor(i / 4 / width));
  return {rows: rows.size, height: c.height};
}
"""
ANYWHERE_PROBE = """
([slot, color]) => {
  const c = document.getElementById('npWaveform-' + slot);
  const rgb = [1, 3, 5].map(i => parseInt(color.slice(i, i + 2), 16));
  const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
  let n = 0;
  for (let i = 0; i < d.length; i += 4)
    if (rgb.every((v, k) => Math.abs(d[i + k] - v) <= 1) && d[i + 3] === 255) n++;
  return n;
}
"""


class _Harness(console._ConsoleBrowserBase):
    """The Console harness without its own tests, which already run in their own module."""


for _name in dir(console._ConsoleBrowserBase):
    if _name.startswith("test_"):
        setattr(_Harness, _name, None)


@unittest.skipIf(console.sync_playwright is None, "Playwright not available")
@override_settings(SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False)
class DeckCardBrowserTests(_Harness, StaticLiveServerTestCase):
    BROWSER = "chromium"

    def setUp(self):
        super().setUp()
        self.markers = {101: dict(VALUES), 202: dict(VALUES)}
        self.albums = {101: "Library Album A", 202: "Library Album B"}
        self.no_waveform, self.held, self.hold = set(), {}, set()
        self.art, self.requests = console.ART, []

    def reply(self, route, track):
        body = {"album": self.albums.get(track, "")}
        if track in self.no_waveform:
            return route.fulfill(status=404, content_type="application/json",
                                 body=json.dumps(body | {"error": "Waveform not found"}))
        markers = self.markers.get(track, UNSET)
        body |= console.waveform(analysis_duration=self.analysis_duration) | {
            "markers": markers, "cue_in_seconds": markers["cue_in_seconds"], "next_start": markers["next_start_seconds"]}
        return route.fulfill(content_type="application/json", body=json.dumps(body))

    def _route(self, route, request):
        path = urlparse(request.url).path
        self.requests.append(path)
        if path.startswith("/api/waveform/"):
            track = int(path.split("/")[3])
            if track in self.hold:
                self.held[track] = route
                return None
            return self.reply(route, track)
        if path.startswith("/api/albumart/"):
            return route.fulfill(content_type="application/json", body=json.dumps({"art": self.art}))
        return super()._route(route, request)

    def assert_markers(self, page, slot, expected):
        for name, color in COLORS.items():
            with self.subTest(slot=slot, marker=name):
                if expected.get(name) is None:
                    self.assertEqual(page.evaluate(ANYWHERE_PROBE, [slot, color]), 0)
                    continue
                probe = page.evaluate(MARKER_PROBE, [slot, expected[name], self.time_scale(), color])
                # Track Detail's [4, 3] dash: about 4/7 of the height, neither solid nor missing.
                self.assertGreater(probe["rows"], probe["height"] * 0.45)
                self.assertLess(probe["rows"], probe["height"] * 0.7)

    def ready(self, page, slot, track):
        """The slot shows ``track`` with its waveform response applied."""
        page.wait_for_function(
            "([s, t]) => deckState[s].lastTrackId === t && waveformState[s].samplesLeft !== null", arg=[slot, track])

    def album(self, page, slot):
        return page.evaluate(
            "s => { const e = document.getElementById('npAlbum-' + s);"
            " return [e.textContent, e.offsetParent !== null]; }", slot)

    def wait_album(self, page, slot, text):
        page.wait_for_function("([s, t]) => document.getElementById('npAlbum-' + s).textContent === t", arg=[slot, text])

    def show(self, page, **preview):
        """Poll once with the Up Next item changed."""
        self.state["queue"][0].update(preview)
        page.evaluate("() => poll()")

    def test_all_markers_on_both_decks_in_both_roles_and_pages(self):
        for user, path, mode in ((self.superuser, "/", "console"), (self.host, "/remote-dj/", "remote-dj")):
            for live, preview in (("A", "B"), ("B", "A")):
                with self.subTest(mode=mode, live=live):
                    self.state = console.engine_state(live=live)     # its deck has no cue_out: Cue Out not operational
                    tracks = {"A": 101, "B": 202}
                    page = self.open_console(user, path=path)
                    self.ready(page, preview, tracks[preview])
                    self.assert_markers(page, live, VALUES)
                    self.assert_markers(page, preview, VALUES)
                    self.assert_playhead(page, live, console.POSITION)
                    self.assertEqual(self.album(page, live), ["Fixture Album", True])      # the engine's, as before
                    self.assertEqual(self.album(page, preview), [self.albums[tracks[preview]], True])
                    styles = page.evaluate(
                        "() => SLOTS.map(s => { const e = document.getElementById('npAlbum-' + s), c = getComputedStyle(e);"
                        " return [e.previousElementSibling.className, c.fontSize, c.color, c.opacity, c.marginTop]; })")
                    self.assertEqual(styles[0], styles[1])
                    self.no_horizontal_overflow(page)
                    self.shot(page, f"{mode}-desktop-deck{live}-live")

    def test_partial_unset_and_edge_markers(self):
        partial = UNSET | {"cue_out_seconds": 234.0, "hook_in_seconds": 90.0}
        self.markers = {101: partial, 202: dict(UNSET)}
        page = self.open_console(self.superuser)
        self.ready(page, "B", 202)
        self.assert_markers(page, "A", partial | {"cue_in_seconds": None})      # an unset Cue In is stored as 0
        self.assert_markers(page, "B", {})
        self.markers[303] = UNSET | {"intro_until_seconds": 0.0}                # a marker set to 0 is a set marker
        self.show(page, track_id=303)
        self.ready(page, "B", 303)
        self.assertGreater(page.evaluate(ANYWHERE_PROBE, ["B", COLORS["intro_until_seconds"]]), 0)

    def test_the_playhead_covers_a_marker_at_the_same_time_and_the_analysis_scale_is_shared(self):
        self.analysis_duration = 238.0
        self.markers[101]["hook_in_seconds"] = console.POSITION
        page = self.open_console(self.superuser, dpr=2)
        self.assert_playhead(page, "A", console.POSITION)
        self.assertEqual(page.evaluate(ANYWHERE_PROBE, ["A", COLORS["hook_in_seconds"]]), 0)
        self.assert_markers(page, "A", {k: v for k, v in VALUES.items()} | {"hook_in_seconds": None})

    def test_the_up_next_track_goes_live_and_the_other_deck_shows_the_new_one(self):
        self.markers[202] = UNSET | {"cue_out_seconds": 210.0}
        page = self.open_console(self.superuser)
        self.ready(page, "B", 202)
        self.state = console.engine_state(live="B")
        self.state["queue"][0]["track_id"] = 404
        self.markers[404], self.albums[404] = UNSET | {"sweep_start_seconds": 50.0}, "Third Album"
        page.evaluate("() => poll()")
        self.ready(page, "A", 404)
        self.ready(page, "B", 202)
        self.assert_markers(page, "B", self.markers[202] | {"cue_in_seconds": None})
        self.assert_markers(page, "A", self.markers[404] | {"cue_in_seconds": None})
        self.assertEqual([self.album(page, s) for s in "AB"], [["Third Album", True], ["Fixture Album", True]])

    def test_rapid_changes_never_show_a_previous_tracks_album_or_markers(self):
        page = self.open_console(self.superuser)
        self.wait_album(page, "B", "Library Album B")
        self.hold = {303, 404}
        self.albums |= {303: "Superseded Album", 404: "Current Album"}
        self.markers |= {303: UNSET | {"cue_out_seconds": 100.0}, 404: UNSET | {"hook_out_seconds": 70.0}}
        for track in (303, 404):
            self.show(page, track_id=track)
            page.wait_for_function("t => deckState.B.lastTrackId === t", arg=track)
            self.assertEqual(self.album(page, "B"), ["", False])                 # cleared at once
            self.assert_markers(page, "B", {})
            page.wait_for_timeout(100)
        self.reply(self.held[404], 404)
        self.wait_album(page, "B", "Current Album")
        self.reply(self.held[303], 303)                                          # the older response arrives last
        page.wait_for_timeout(300)
        self.assertEqual(self.album(page, "B"), ["Current Album", True])
        self.assert_markers(page, "B", self.markers[404] | {"cue_in_seconds": None})

    def test_a_late_up_next_response_cannot_change_a_deck_that_went_live(self):
        self.hold = {202}
        page = self.open_console(self.superuser)
        self.assertEqual(self.album(page, "B"), ["", False])
        late = self.held[202]
        self.hold = set()
        self.state = console.engine_state(live="B")
        page.evaluate("() => poll()")
        self.ready(page, "B", 202)
        self.reply(late, 202)
        page.wait_for_timeout(300)
        self.assertEqual(self.album(page, "B"), ["Fixture Album", True])

    def test_album_absent_present_and_independent_of_artwork_and_waveform(self):
        self.art, self.albums[202] = None, ""
        page = self.open_console(self.superuser)
        self.ready(page, "B", 202)
        self.assertEqual(self.album(page, "B"), ["", False])
        self.albums[303], self.no_waveform = "No Art <b>No Waveform</b>", {303}
        self.show(page, track_id=303)
        self.wait_album(page, "B", "No Art <b>No Waveform</b>")                 # shown as text, never as markup
        self.assertTrue(self.album(page, "B")[1])
        self.assertFalse(page.is_visible("#deckArtThumb-B"))
        self.assertTrue(page.evaluate("() => waveformState.B.samplesLeft === null"))

    def test_one_waveform_request_per_track_however_often_the_console_polls(self):
        page = self.open_console(self.superuser)
        self.ready(page, "B", 202)
        for _ in range(4):
            page.evaluate("() => poll()")
        page.wait_for_timeout(200)
        waves = [p for p in self.requests if p.startswith("/api/waveform/")]
        self.assertEqual(sorted(waves), ["/api/waveform/101/", "/api/waveform/202/"])

    def test_remote_dj_mobile_portrait_keeps_the_compact_up_next_card(self):
        for live, preview in (("A", "B"), ("B", "A")):
            with self.subTest(live=live):
                self.state = console.engine_state(live=live)
                page = self.open_console(self.host, path="/remote-dj/", viewport=console.MOBILE_PORTRAIT, dpr=2)
                self.ready(page, preview, {"A": 101, "B": 202}[preview])
                self.assertTrue(self.album(page, preview)[1])
                self.assertFalse(page.is_visible(f"#npWaveform-{preview}"))
                self.assertFalse(page.is_visible(f"#deck-{preview} .np-timing"))
                self.assert_markers(page, live, VALUES)
                self.assert_playhead(page, live, console.POSITION)
                live_box, preview_box = self.box(page, f"#deck-{live}"), self.box(page, f"#deck-{preview}")
                self.assertLess(live_box["top"], preview_box["top"])
                self.assertLess(preview_box["height"], live_box["height"] * 0.6)
                self.shot(page, f"remote-dj-mobile-deck{live}-live")
                heights = []
                for track, album in ((501, "Library Album"), (502, "A very long album title " * 8), (503, "")):
                    self.albums[track] = album
                    self.show(page, track_id=track)
                    self.ready(page, preview, track)
                    heights.append(self.box(page, f"#deck-{preview}")["height"])
                self.assertEqual(heights[0], heights[1])                         # one line, however long
                self.assertLessEqual(heights[2], heights[0])
                self.no_horizontal_overflow(page)

    def test_click_to_seek_is_unchanged_over_a_marker(self):
        page = self.open_console(self.superuser)
        canvas = self.box(page, "#npWaveform-A")
        with page.expect_request("**/api/engine/seek/"):
            page.mouse.click(canvas["left"] + canvas["width"] * VALUES["hook_out_seconds"] / console.DURATION,
                             canvas["top"] + 20)
        page.wait_for_timeout(100)
        sent = json.loads(self.posts[0][1])
        self.assertAlmostEqual(sent["position"], VALUES["hook_out_seconds"], delta=console.DURATION / canvas["width"] + .01)
        preview = self.box(page, "#npWaveform-B")
        page.mouse.click(preview["left"] + 30, preview["top"] + 20)
        page.wait_for_timeout(100)
        self.assertEqual(len(self.posts), 1)
