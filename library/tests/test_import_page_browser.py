"""The import page in a real browser: a selection larger than one request may be, and what becomes of every file if a request fails."""
import tempfile
from pathlib import Path

from django.conf import settings
from django.test import override_settings

from library.models import Track, UploadConfig
from library.tests.test_media_review_browser import ReviewBrowser
from library.tests.test_waveform_integrity_package_b import _audio

UPLOAD = "**/api/library/upload/"


class ImportPageBrowserTests(ReviewBrowser):
    def setUp(self):
        super().setUp()
        library = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(LIBRARY_ROOT=str(library)))
        self.sound = _audio(self.folder / "sound.wav", seconds=1).read_bytes()
        self.page = self.open("/library/import/")
        self.page.select_option("#impCategory", str(self.category.pk))
        self.requests = []
        self.page.on("request", lambda r: self.requests.append(r) if r.method == "POST" and r.url.endswith("/api/library/upload/") else None)

    def files(self, count, start=0):
        return [{"name": f"song {n:03}.wav", "mimeType": "audio/wav", "buffer": self.sound} for n in range(start, start + count)]

    def upload(self, files):
        self.page.set_input_files("#impFileInput", files)

    def finished(self, text):
        self.page.wait_for_function("t => document.querySelector('.imp-summary')?.textContent.startsWith(t)", arg=text, timeout=60000)
        self.assertTrue(self.page.is_hidden("#impUploading"))
        self.assertEqual(self.errors, [])

    def test_more_files_than_one_request_may_have(self):
        count = settings.DATA_UPLOAD_MAX_NUMBER_FILES + 5
        self.assertLess(self.page.evaluate("GROUP_FILES"), settings.DATA_UPLOAD_MAX_NUMBER_FILES)
        self.upload(self.files(count))
        self.finished(f"{count} of {count} files imported.")
        self.assertEqual(len(self.requests), 5)
        self.assertEqual(self.page.locator(".imp-result-row.ok").count(), count)
        self.assertEqual(sorted(Track.objects.values_list("title", flat=True)), [f"song {n:03}" for n in range(count)])
        self.assertEqual(set(Track.objects.values_list("category", "ready2air")), {(self.category.pk, False)})

    def exactly(self, count, requests):
        self.upload(self.files(count))
        self.finished(f"{count} of {count} files imported.")
        self.assertEqual((len(self.requests), Track.objects.filter(category=self.category).count()), (requests, count))
        self.assertEqual(sorted(Track.objects.values_list("title", flat=True)), [f"song {n:03}" for n in range(count)])

    def test_99_files(self):
        self.exactly(99, 4)

    def test_100_files(self):
        self.exactly(100, 4)

    def test_101_files(self):
        self.exactly(101, 5)

    def test_one_and_several_complete_groups(self):
        self.exactly(25, 1)
        Track.objects.all().delete()
        self.requests.clear()
        self.exactly(75, 3)

    def test_requests_follow_one_another(self):
        self.page.evaluate("""() => { window.running = 0; window.most = 0; const send = XMLHttpRequest.prototype.send;
            XMLHttpRequest.prototype.send = function (body) {
                window.most = Math.max(window.most, ++window.running);
                this.addEventListener('readystatechange', () => { if (this.readyState === 4) window.running--; });
                return send.call(this, body); }; }""")
        self.exactly(60, 3)
        self.assertEqual(self.page.evaluate("window.most"), 1)

    def test_groups_by_size(self):
        sizes = self.page.evaluate("""() => { const f = mb => ({size: mb * 1048576});
            return [uploadGroups([f(150), f(60), f(500), f(1), f(199), f(1)]), uploadGroups([]), uploadGroups(Array(51).fill(f(1)))]
                .map(groups => groups.map(g => g.length)); }""")
        self.assertEqual(sizes, [[1, 1, 1, 2, 1], [], [25, 25, 1]])

    def test_a_refused_request_leaves_no_file_unexplained_and_can_be_repeated(self):
        """The bare page that Django sends in place of our answer."""
        refuse = lambda route: route.fulfill(status=400, content_type="text/html", body="<h1>Bad Request</h1>") \
            if len(self.requests) == 2 else route.continue_()
        self.page.route(UPLOAD, refuse)
        self.upload(self.files(60))
        self.finished("25 of 60 files imported.")
        self.assertEqual((len(self.requests), Track.objects.count()), (2, 25))
        self.assertEqual(self.page.get_by_text("The server refused the upload (HTTP 400). Not imported.").count(), 25)
        self.shot(self.page, "import-refused")
        self.assertEqual(self.page.get_by_text("Not uploaded, because the upload stopped before this file.").count(), 10)
        self.page.get_by_role("button", name="Upload the 35 files that were not imported").click()
        self.finished("35 of 35 files imported.")
        self.assertEqual(sorted(Track.objects.values_list("title", flat=True)), [f"song {n:03}" for n in range(60)])

    def test_an_unknown_outcome_is_not_offered_again(self):
        """A lost connection or a failed server may have imported some of the files."""
        for answer in (lambda route: route.abort(), lambda route: route.fulfill(status=502, body="<h1>Bad Gateway</h1>")):
            with self.subTest():
                self.page.unroute(UPLOAD)
                self.page.route(UPLOAD, answer)
                self.upload(self.files(30))
                self.finished("0 of 30 files imported. 25 need attention, see below.")
                self.assertEqual(self.page.get_by_text("may or may not have been imported").count(), 25)
                self.assertTrue(self.page.get_by_role("button", name="Upload the 5 files that were not imported").is_visible())

    def test_the_limit_of_the_whole_batch_and_our_own_errors(self):
        UploadConfig.objects.update_or_create(pk=1, defaults={"max_batch_size_mb": 0})
        page = self.page = self.open("/library/import/")
        self.upload(self.files(1))
        page.get_by_text("Nothing was uploaded.").wait_for()
        self.assertEqual(Track.objects.count(), 0)
        page.evaluate("document.getElementById('impCategory').replaceChildren(new Option('none', ''))")
        UploadConfig.objects.update(max_batch_size_mb=100)
        page.reload()
        page.evaluate("document.getElementById('impCategory').replaceChildren(new Option('none', ''))")
        self.upload(self.files(1))
        self.finished("0 of 1 file imported.")
        self.assertTrue(page.get_by_text("category_id required. Not imported.").is_visible())

    def test_names_are_text_and_a_bad_file_does_not_stop_the_others(self):
        self.upload([{"name": "<img src=x onerror=boom()> - tune.wav", "mimeType": "audio/wav", "buffer": self.sound},
                     {"name": "<b>notes</b>.txt", "mimeType": "text/plain", "buffer": b"x"}, *self.files(1)])
        self.finished("2 of 3 files imported. 1 needs attention, see below.")
        self.assertEqual(self.page.locator("#impResults img, #impResults b").count(), 0)
        self.assertTrue(self.page.get_by_text("Unsupported file type: .txt").is_visible())

    def test_a_second_drop_waits_and_leaving_asks(self):
        held = []
        self.page.route(UPLOAD, lambda route: held.append(route))
        self.upload(self.files(1))
        self.page.wait_for_function("uploadRunning")
        self.upload(self.files(1, start=5))
        self.page.get_by_text("An upload is still running.").wait_for()
        self.page.wait_for_timeout(200)
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(self.page.evaluate("!window.dispatchEvent(new Event('beforeunload', {cancelable: true}))"))
        held[0].continue_()
        self.finished("1 of 1 file imported.")
        self.assertFalse(self.page.evaluate("!window.dispatchEvent(new Event('beforeunload', {cancelable: true}))"))
