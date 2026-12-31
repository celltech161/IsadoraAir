"""What a running scan says about itself, and what the page makes of an answer it cannot use."""
import json
import re
import subprocess
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import TestCase

from library.services import library_reconciliation as reconciliation
from library.tests import test_library_reconciliation_launch as launch
from library.tests.test_library_reconciliation_b import _Recon

TEMPLATE = Path(settings.BASE_DIR) / "library/templates/library/reconciliation.html"


class ProgressTests(_Recon):
    def notes(self, **kwargs):
        notes = []
        reconciliation.Scanner(progress=lambda phase, done, **details: notes.append((phase, done, details)), **kwargs).run()
        return notes

    def test_hashing_reports_files_bytes_and_allowance(self):
        for name in "abc":
            self.track(f"ROCK/{name}.flac", data=name.encode() * 3000)
        self.file("ROCK/other.flac", b"x" * 7)
        with mock.patch.object(reconciliation, "HASH_CHUNK", 1000):
            hashing = [(done, d) for phase, done, d in self.notes(max_hash_bytes=7000) if phase == "duplicates"]
        self.assertEqual({(d["total"], d["total_bytes"], d["allowance_bytes"]) for _done, d in hashing}, {(3, 9000, 7000)})
        self.assertEqual([d["bytes"] for _done, d in hashing], [0, 0, 1000, 2000, 3000, 3000, 4000, 5000, 6000, 6000])
        self.assertEqual([done for done, _d in hashing], [0, 0, 0, 0, 0, 1, 1, 1, 1, 2])

    def test_every_phase_in_order_and_the_waveforms_left(self):
        for name in "ab":
            self.track(f"ROCK/{name}.flac", title="Same")
        notes = self.notes(max_evidence_seconds=0)
        self.assertEqual(list(dict.fromkeys(phase for phase, *_ in notes)), ["walk", "tracks", "duplicates", "compare", "waveforms", "report"])
        self.assertEqual([(done, d) for phase, done, d in notes if phase == "waveforms" and d],
                         [(0, {"total": 2, "left": 0}), (1, {"total": 2, "left": 1})])

    def test_the_progress_file_is_written_every_two_seconds_at_most(self):
        for number in range(40):
            self.track(f"ROCK/{number}.flac", data=b"%03d" % number * 500)
        written, real, clock = [], reconciliation._write_json_atomic, [100.0]

        def tick():
            clock[0] += 0.1
            return clock[0]

        def write(path, data):
            if path.name == "running.json":
                written.append(data)
                status = reconciliation.scan_status()["running"]
                self.assertTrue(status is None or status["alive"])
            real(path, data)
        with mock.patch.object(reconciliation, "_write_json_atomic", side_effect=write), \
                mock.patch.object(reconciliation.time, "monotonic", side_effect=tick):
            reconciliation.run_scan()
        phases = [w["phase"] for w in written]
        self.assertEqual(list(dict.fromkeys(phases)), ["walk", "tracks", "duplicates", "waveforms", "report"])
        self.assertTrue(2 <= phases.count("duplicates") <= 6, phases)
        self.assertEqual(reconciliation.scan_status()["running"], None)

    def test_the_status_counts_by_this_hosts_clock(self):
        seen = []

        def look(scanner):
            with mock.patch.object(reconciliation.time, "time", return_value=self.now + 100):
                seen.append(reconciliation.scan_status()["running"])
        import time
        self.now = time.time()
        with mock.patch.object(reconciliation.Scanner, "walk", autospec=True, side_effect=look):
            reconciliation.run_scan()
        self.assertTrue(98 <= seen[0]["elapsed_seconds"] <= 101 and 98 <= seen[0]["quiet_seconds"] <= 101, seen)

    def test_a_scan_that_fails_leaves_a_failed_attempt_and_no_progress(self):
        for error, raised in ((reconciliation.ScanError("simulated"), False), (RuntimeError("simulated"), True)):
            with self.subTest(error), mock.patch.object(reconciliation.Scanner, "tracks", side_effect=error):
                if raised:
                    self.assertRaises(RuntimeError, reconciliation.run_scan)
                else:
                    self.assertEqual(reconciliation.run_scan()["status"], "failed")
                status = reconciliation.scan_status()
                self.assertEqual((status["last_attempt"]["status"], status["running"], status["latest"]), ("failed", None, None))


class PageTextTests(TestCase):
    def script(self, block, expression):
        source = TEMPLATE.read_text()
        code = source[source.index(f"// {block}:begin"):source.index(f"// {block}:end")]
        done = subprocess.run([launch.PageTests.node(self), "-e", f"{code}\nprocess.stdout.write(JSON.stringify({expression}))"], capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_progress_in_words(self):
        gib = 1 << 30
        for running, words in (
                ({"phase": "walk", "done": 12000}, "listing the files of the Library, 12,000 files found."),
                ({"phase": "duplicates", "done": 120, "total": 3400, "bytes": 4.25 * gib, "total_bytes": 31 * gib, "allowance_bytes": 20 * gib,
                  "elapsed_seconds": 760, "quiet_seconds": 3},
                 "reading files of equal size to find identical ones, 120 of 3,400 files, 4.3 of 31.0 GiB (allowance 20.0 GiB). Running for 12 min."),
                ({"phase": "waveforms", "done": 40000, "total": 49856, "left": 9000, "elapsed_seconds": 7500, "quiet_seconds": 200},
                 "reading waveform evidence, 40,000 of 49,856 Tracks, 9,000 left for the next scan. Running for 2 h 5 min. "
                 "No news for 3 min: a large file or a busy disk can take this long."),
                ({"phase": "verify", "done": 3, "total": 50}, "decoding likely duplicates, 3 of at most 50 decodes."),
                ({"phase": "report", "done": 0}, "writing the report."),
                ({"phase": "something", "done": 5}, "something, 5 done.")):
            self.assertEqual(self.script("runView", f"scanProgress({json.dumps(running)})"), words)

    def test_answers_that_say_nothing_about_the_scan(self):
        def problem(resp, data):
            return self.script("problem", f"answerProblem({json.dumps(resp)}, {json.dumps(data)})")
        self.assertIsNone(problem({"ok": True, "status": 200, "type": "basic"}, {"status": {}}))
        for resp in ({"ok": False, "status": 0, "type": "opaqueredirect"}, {"ok": False, "status": 401}, {"ok": True, "status": 200},
                     {"ok": False, "status": 403}):                                          # the last two with a page instead of data
            self.assertTrue(problem(resp, None)["signIn"], resp)
        for resp, data in ((None, None), ({"ok": False, "status": 502}, None), ({"ok": False, "status": 403}, {"error": "Not allowed."})):
            found = problem(resp, data)
            self.assertNotIn("signIn", found)
        self.assertEqual(found["text"], "Not allowed.")

    def test_phases_have_words(self):
        source = (Path(settings.BASE_DIR) / "library/services/library_reconciliation.py").read_text()
        used = set(re.findall(r'self\.progress\("(\w+)"', source))
        self.assertEqual(used, set(self.script("runView", "Object.keys(SCAN_PHASES)")))
