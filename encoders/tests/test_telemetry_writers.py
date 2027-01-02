"""r0199: the status heartbeat and the audio diagnostics write beside each other, through REAL Liquidsoap.

Until r0198 both staged their atomic writes under the one name /run/isadoraair/atomic.write. They spoiled each other's file, and
the heartbeat task ended with its first error: both encoder monitors turned "unknown" while the streams went on. These runs use
the script build_liquidsoap_script renders, with a synthetic source and much shorter intervals, in a directory of their own."""
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from unittest import skipIf, skipUnless
from unittest.mock import patch

from django.test import SimpleTestCase

from encoders.services import encoder_manager as em
from encoders.tests.test_encoder_manager import make_encoder
from monitoring.services import probes

LOCAL = dict(host="127.0.0.1", port=1, mount="/1", station_name="t", genre="t", url="http://example.invalid")
SHARED_STAGING = '    file.write(data=state, atomic=true, temp_dir="/run/isadoraair", {})'


class Telemetry(SimpleTestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(os.chmod, self.dir, 0o700)
        self.diag = self.dir / "post_stereotool_audio.json"
        for name, value in (("STATE_DIR", self.dir), ("POST_STEREOTOOL_DIAG_PATH", str(self.diag)),
                            ("NOW_PLAYING_PATH", str(self.dir / "np.json")), ("NOW_PLAYING_V2_PATH", str(self.dir / "np2.json"))):
            self.enterContext(patch.object(em, name, value))
        self.processes = []
        self.addCleanup(self.stop)

    def stop(self):
        for process, log in self.processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            log.close()
        self.processes.clear()

    def script(self, device="airtap", diagnostics=True, beat=0.004, generation="g"):
        """The rendered script, writing as often as it can."""
        with patch.object(em, "STATUS_HEARTBEAT_SECONDS", beat), patch.object(em, "TELEMETRY_POLL_SECONDS", min(beat, 0.25)), \
                patch.object(em, "TELEMETRY_RETRY_SECONDS", 0.05), patch.object(em, "POST_STEREOTOOL_WRITE_SECONDS", 0.004):
            script = em.build_liquidsoap_script(device, [make_encoder(**LOCAL)], shared_capture=diagnostics, generation=generation,
                                                audio_gap_diagnostics_enabled=diagnostics)
        line = f'source = input.alsa(buffer_size=1.0, device="{device}")'
        self.assertEqual(script.count(line), 1)
        script = script.replace(line, "source = sine(440.0)")
        self.assertNotIn("/run/isadoraair", script)
        return script

    def start(self, script, name="run"):
        if shutil.which("liquidsoap") is None:
            self.skipTest("liquidsoap not installed on this box")
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (work / "s.liq").write_text(script, encoding="utf-8")
        log = open(work / f"{name}.log", "w+b")
        process = subprocess.Popen(["nice", "liquidsoap", str(work / "s.liq")], stdout=log, stderr=subprocess.STDOUT)
        self.processes.append((process, log))
        return process, work / f"{name}.log"

    def read(self, path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def wait(self, condition, seconds=15, log=None):
        end = time.time() + seconds
        while time.time() < end:
            try:
                if condition():
                    return
            except (FileNotFoundError, KeyError):
                pass
            time.sleep(0.02)
        self.fail("timed out\n" + (log.read_text(errors="replace")[-3000:] if log else ""))

    def watch(self, seconds, *expected):
        """Read every (path, predicate) all the time. What is read is always one whole document of the right writer."""
        stamps = {path: set() for path, _ in expected}
        end = time.time() + seconds
        while time.time() < end:
            for path, right in expected:
                document = self.read(path)
                self.assertTrue(right(document), document)
                stamps[path].add(document["timestamp"])
            time.sleep(0.001)
        return [len(stamps[path]) for path, _ in expected]


class ConcurrentWriters(Telemetry):
    def test_both_writers_go_on_beside_each_other(self):
        process, log = self.start(self.script())
        status = em._audio_state_path("airtap")
        self.wait(lambda: self.read(status)["status"] == "audio_ok" and self.diag.exists(), log=log)
        counts = self.watch(6, (status, lambda d: d["status"] == "audio_ok" and "probe" not in d),
                            (self.diag, lambda d: d["probe"] == em.POST_STEREOTOOL_PROBE and "status" not in d))
        self.assertGreater(min(counts), 300, counts)
        self.assertIsNone(process.poll())
        self.assertNotIn("telemetry:", log.read_text(errors="replace"))
        self.assertNotIn("Uncaught error", log.read_text(errors="replace"))
        self.assertFalse((self.dir / "atomic.write").exists())

    def test_two_encoder_processes_share_the_directory(self):
        """Two groups, no diagnostics: until r0198 they shared the one temporary file as well."""
        logs = [self.start(self.script(device, diagnostics=False, generation=device), device)[1] for device in ("one", "two")]
        paths = [em._audio_state_path(device) for device in ("one", "two")]
        self.wait(lambda: all(self.read(p)["status"] == "audio_ok" for p in paths), log=logs[0])
        counts = self.watch(4, *((p, lambda d, g=g: d["generation"] == g == d["input_device"]) for p, g in zip(paths, ("one", "two"))))
        self.assertGreater(min(counts), 150, counts)
        for log in logs:
            self.assertNotIn("telemetry:", log.read_text(errors="replace"))

    def test_a_saved_script_of_r0198_is_launched_with_separate_writes(self):
        status = em._audio_state_path("airtap")
        saved = self.script()
        for monitor, path, snapshot in (("status_monitor", status, "status_snapshot()"), ("post_diag_monitor", self.diag, "state")):
            call = f'publish_telemetry({monitor}, "{path}", {snapshot})'
            self.assertEqual(saved.count(call), 1)
            saved = saved.replace(call, f"old_{monitor}({snapshot})")
        old = "".join(f"def old_{m}(state) =\n{SHARED_STAGING.format(em._liq_string(str(p)))}\n    true\nend\n"
                      for m, p in (("status_monitor", status), ("post_diag_monitor", self.diag)))
        saved = saved.replace("status_wanted = ref(false)\n", old + "status_wanted = ref(false)\n", 1)
        launched, changed = em.without_shared_staging(saved)
        self.assertEqual(changed, 2)
        self.assertNotIn("temp_dir", launched)
        self.assertEqual(em.without_shared_staging(launched), (launched, 0))
        self.assertEqual(em.without_shared_staging(self.script())[1], 0)
        _process, log = self.start(launched)
        self.wait(lambda: self.read(status)["status"] == "audio_ok" and self.diag.exists(), log=log)
        self.watch(3, (status, lambda d: "probe" not in d), (self.diag, lambda d: "status" not in d))


#: Rendered by r0198's own code (fec6808a) with diagnostics on, for two made-up encoders: what a station of that release saved.
SAVED_BY_R0198 = Path(__file__).parent / "data" / "r0198_airtap.liq"


@skipIf(os.geteuid() == 0, "root writes to a read-only directory")
class ASavedScriptOfR0198(Telemetry):
    """Its failed writes: each temporary file is removed again, both tasks go on, and so does the audio."""

    def launched(self):
        saved = SAVED_BY_R0198.read_text(encoding="utf-8")
        script, changed = em.without_shared_staging(saved)
        self.assertEqual(changed, 2)
        kept = iter(script.splitlines())
        self.assertTrue(all(line in kept for line in saved.splitlines() if "file.write(" not in line))      # the rest, in its order
        for old, new in (('input.alsa(buffer_size=1.0, device="airtap")', "sine(440.0)"), ("/run/isadoraair", str(self.dir)),
                         ("thread.run(every=60., ", "thread.run(every=0.05, "), ("thread.run(every=0.25, ", "thread.run(every=0.02, ")):
            self.assertIn(old, script)
            script = script.replace(old, new)
        return script

    def leftovers(self):
        return [path for path in self.dir.iterdir() if path.suffix == ".tmp" or path.name == "atomic.write"]

    def test_failed_renames_and_writes_leave_nothing_and_end_nothing(self):
        status = em._audio_state_path("airtap")
        process, log = self.start(self.launched())

        def rename_fails():                 # written completely, and then it cannot take the place of a directory
            for path in (status, self.diag):
                path.unlink()
                path.mkdir()

        def rename_works():
            for path in (status, self.diag):
                path.rmdir()
        for fail, recover in ((rename_fails, rename_works), (lambda: self.dir.chmod(0o500), lambda: self.dir.chmod(0o700))) * 2:
            self.wait(lambda: self.read(status)["status"] == "audio_ok" and self.read(self.diag)["frame_count"], log=log)
            before = self.read(self.diag)
            fail()
            most = 0
            for _ in range(40):
                time.sleep(0.05)
                most = max(most, len(self.leftovers()))
            self.assertLessEqual(most, 4)                       # those being written at the moment
            recover()
            self.wait(lambda: self.read(status)["timestamp"] > before["timestamp"] + 2
                      and self.read(self.diag)["timestamp"] > before["timestamp"] + 2, log=log)
            after = self.read(self.diag)
            played = (after["frame_count"] - before["frame_count"]) * before["expected_frame_ms"] / 1000
            self.assertAlmostEqual(played, after["timestamp"] - before["timestamp"], delta=0.5)
            self.assertIsNone(process.poll())
        self.assertNotIn("Uncaught error", log.read_text(errors="replace"))
        self.stop()
        self.assertLessEqual(len(self.leftovers()), 2)          # of the moment the process ended; the next launch removes them
        em._remove_stale_telemetry(status, self.diag)
        self.assertEqual(self.leftovers(), [])


@skipIf(os.geteuid() == 0, "root writes to a read-only directory")
class FailedWrites(Telemetry):
    def test_the_heartbeat_outlives_failed_writes_and_recovers(self):
        for diagnostics in (True, False):
            with self.subTest(diagnostics=diagnostics):
                status = em._audio_state_path("airtap")
                process, log = self.start(self.script(diagnostics=diagnostics, beat=0.1), f"d{diagnostics}")
                for round_ in (1, 2):
                    self.wait(lambda: self.read(status)["status"] == "audio_ok", log=log)
                    os.chmod(self.dir, 0o500)
                    time.sleep(0.3)
                    before = self.read(status)["timestamp"]
                    time.sleep(1.5)
                    self.assertEqual(self.read(status)["timestamp"], before)           # old and honest about it
                    os.chmod(self.dir, 0o700)
                    self.wait(lambda: self.read(status)["timestamp"] > before + 1.4, log=log)
                    text = log.read_text(errors="replace")
                    self.assertEqual(text.count("the status file could not be written"), round_, text)       # once for many attempts
                    self.wait(lambda: log.read_text(errors="replace").count("the status file is written again after") == round_)
                self.assertEqual("the audio diagnostics could not be written" in text, diagnostics)
                self.assertNotIn(LOCAL["url"], text.split("telemetry:", 1)[1].splitlines()[0])
                self.assertIsNone(process.poll())
                self.stop()
                self.assertFalse((self.dir / "atomic.write").exists())

    def test_monitoring_is_unknown_while_the_file_is_old_and_healthy_again_after(self):
        class Check:
            silence_device_slug = "airtap"
            warn_threshold = critical_threshold = None
        self.enterContext(patch("pathlib.Path", lambda path: Path(str(path).replace("/run/isadoraair", str(self.dir)))))
        status = em._audio_state_path("airtap")
        _process, log = self.start(self.script(beat=0.1))
        self.wait(lambda: self.read(status)["status"] == "audio_ok", log=log)
        os.chmod(self.dir, 0o500)
        time.sleep(0.5)
        with patch.object(probes.time, "time", return_value=time.time() + 181):
            verdict, detail = probes.probe_audio_silence(Check)
        self.assertEqual(verdict, "unknown")
        self.assertIn("heartbeat stopped", detail["reason"])
        os.chmod(self.dir, 0o700)
        before = time.time()
        self.wait(lambda: self.read(status)["timestamp"] > before, log=log)
        self.assertEqual(probes.probe_audio_silence(Check)[0], "ok")


class AfterAKilledProcess(Telemetry):
    def test_its_temporary_files_are_removed_and_no_others(self):
        status = em._audio_state_path("airtap")
        mine = [status.with_name(f"{status.name}.123.tmp"), status.with_name(f"{status.name}.123.456.tmp")]
        others = [em._audio_state_path("airtap2"), status, status.with_suffix(".tmp"), self.diag,
                  em._audio_state_path("airtap2").with_name(em._audio_state_path("airtap2").name + ".9.tmp")]
        for path in mine + others:
            path.write_text("x")
        em._remove_stale_telemetry(status)
        self.assertEqual(set(self.dir.iterdir()), set(others))
        em._remove_stale_telemetry(self.dir / "missing" / "x.json")

    @skipUnless(shutil.which("liquidsoap"), "liquidsoap not installed on this box")
    def test_a_new_process_writes_after_one_was_killed_while_writing(self):
        status = em._audio_state_path("airtap")
        for generation in ("first", "second"):
            process, log = self.start(self.script(generation=generation), generation)
            if generation == "second":
                em._atomic_write_json(status, {"status": "starting", "generation": "second", "timestamp": 0})
            self.wait(lambda: self.read(status)["generation"] == generation and self.read(status)["status"] == "audio_ok", log=log)
            process.kill()
            process.wait()
            self.assertEqual(self.read(status)["generation"], generation)
