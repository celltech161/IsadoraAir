"""2.1-A: detection of a still-running retired Legacy Aircheck writer.

Nothing here touches the real /run/isadoraair, signals a real service or opens an
audio device: fake /proc trees live in per-test temporary directories, and the
one real-process negative control holds a temporary file open from a child that
is terminated at the end of the test.
"""
import os
import subprocess
import sys
import tempfile
import time
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase

from encoders.services import legacy_writer

WORKING = "/run/isadoraair/aircheck-current.audio"


def fake_proc(root: Path, pid: int, *targets):
    fd_dir = root / str(pid) / "fd"
    fd_dir.mkdir(parents=True)
    for index, target in enumerate(targets):
        (fd_dir / str(index)).symlink_to(target)


class OpenHandleTests(SimpleTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.proc = Path(temp.name)

    def test_a_process_holding_the_working_file_is_found(self):
        fake_proc(self.proc, 4101, "/dev/null", WORKING)
        fake_proc(self.proc, 4102, "/dev/null")
        self.assertEqual(legacy_writer.find_open_handles(WORKING, str(self.proc)), [4101])

    def test_a_deleted_but_still_open_inode_counts(self):
        fake_proc(self.proc, 4103, f"{WORKING} (deleted)")
        self.assertEqual(legacy_writer.find_open_handles(WORKING, str(self.proc)), [4103])

    def test_other_files_non_pids_and_other_users_are_ignored(self):
        fake_proc(self.proc, 4104, WORKING + ".lock", "/run/isadoraair/aircheck-current.audio.old")
        (self.proc / "self").mkdir()
        fake_proc(self.proc, 4105, WORKING)
        self.assertEqual(legacy_writer.find_open_handles(WORKING, str(self.proc)), [4105])
        self.assertEqual(legacy_writer.find_open_handles(WORKING, str(self.proc), uid=os.getuid() + 1), [])

    def test_a_missing_proc_root_reports_no_holder(self):
        self.assertEqual(legacy_writer.find_open_handles(WORKING, str(self.proc / "absent")), [])

    def test_real_process_negative_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "aircheck-current.audio")
            Path(target).write_bytes(b"x")
            child = subprocess.Popen(
                [sys.executable, "-I", "-c",
                 "import sys,time\nf=open(sys.argv[1],'ab')\nprint('open',flush=True)\ntime.sleep(60)", target],
                stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(child.stdout.readline().strip(), "open")
                self.assertEqual(legacy_writer.find_open_handles(target), [child.pid])
            finally:
                child.kill()
                child.wait()
            self.assertEqual(legacy_writer.find_open_handles(target), [])


class BufferGrowthTests(SimpleTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = os.path.join(temp.name, "aircheck-current.audio")

    def test_a_missing_file_is_not_a_problem(self):
        self.assertEqual(legacy_writer.buffer_growth(self.path, 0), (None, None))
        self.assertEqual(legacy_writer.writer_problems(self.path, "/nonexistent-proc", settle_seconds=0), [])

    def test_a_growing_file_is_reported_and_a_static_one_is_not(self):
        Path(self.path).write_bytes(b"a" * 10)

        def append(_seconds):
            with open(self.path, "ab") as handle:
                handle.write(b"b" * 5)
        problems = legacy_writer.writer_problems(self.path, "/nonexistent-proc", settle_seconds=0, sleep=append)
        self.assertEqual(len(problems), 1)
        self.assertIn("10 -> 15 bytes", problems[0])
        self.assertEqual(legacy_writer.writer_problems(self.path, "/nonexistent-proc", settle_seconds=0,
                                                       sleep=lambda _s: None), [])

    def test_the_probe_never_modifies_the_file(self):
        Path(self.path).write_bytes(b"keep")
        before = os.stat(self.path)
        legacy_writer.writer_problems(self.path, "/nonexistent-proc", settle_seconds=0, sleep=lambda _s: None)
        after = os.stat(self.path)
        self.assertEqual((before.st_size, before.st_mtime_ns, before.st_ino), (after.st_size, after.st_mtime_ns, after.st_ino))
        self.assertEqual(Path(self.path).read_bytes(), b"keep")


class WriterStateOnlyCommandTests(SimpleTestCase):
    def run_command(self, problems):
        out = StringIO()
        with patch.object(legacy_writer, "writer_problems", return_value=problems):
            try:
                call_command("check_encoder_retirement_readiness", "--writer-state-only", stdout=out)
                return 0, out.getvalue()
            except CommandError as exc:
                return 1, out.getvalue() + str(exc)

    def test_no_writer_exits_zero_without_database_access(self):
        status, text = self.run_command([])
        self.assertEqual(status, 0)
        self.assertIn("legacy writer: none", text)

    def test_a_running_writer_exits_non_zero_and_names_the_remedy(self):
        status, text = self.run_command(["1 process(es) hold the legacy working file open (pids [4101])"])
        self.assertEqual(status, 1)
        self.assertIn("RUNNING", text)
        self.assertIn("stop isadoraair-encoders", text)
        self.assertNotIn(".liq", text)


class RunbookConsistencyTests(SimpleTestCase):
    """The runbook is the operator's only control for the writer/maintenance transition."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        root = Path(__file__).resolve().parents[2]
        cls.text = (root / "docs" / "LEGACY_AIRCHECK_RETIREMENT.md").read_text()

    def test_it_requires_the_writer_to_be_stopped_before_the_install_and_names_the_proof(self):
        stop = self.text.index("sudo systemctl stop isadoraair-encoders")
        proof = self.text.index("--writer-state-only", stop)
        install = self.text.index("**Install** through the Update Center")
        self.assertLess(stop, proof)
        self.assertLess(proof, install)

    def test_the_retracted_claims_are_not_in_the_procedure(self):
        procedure = self.text.split("## 6. Station convergence runbook")[1].split("## 7.")[0]
        for retracted in ("bounded by the writer", "nothing to undo", "still writes the legacy buffer"):
            self.assertNotIn(retracted, procedure)

    def test_every_documented_state_has_an_action(self):
        for state in ("**A.", "**B.", "**C.", "**D.", "**E.", "**F."):
            self.assertIn(state, self.text)
        self.assertIn("no legacy fallback", self.text.lower())

    def test_the_encoder_restart_manifest_requirement_and_independent_copy_are_stated(self):
        self.assertIn("`services_requiring_restart`", self.text)
        self.assertIn("independently of the station", self.text)
        self.assertIn("sha256sum --check --strict SHA256SUMS", self.text)

    def test_markdown_tables_are_well_formed(self):
        def cells(line):
            return len(line.replace("\\|", "").strip().strip("|").split("|"))
        block = []
        for line in self.text.splitlines() + [""]:
            if line.startswith("|"):
                block.append(line)
                continue
            if block:
                widths = {cells(row) for row in block}
                self.assertEqual(len(widths), 1, f"table starting {block[0][:40]!r} has uneven rows {sorted(widths)}")
                block = []

    def test_no_credential_or_script_line_is_embedded(self):
        for forbidden in ("password=", "passwd=", "output.shoutcast(", "output.icecast(", "mount=", "source = input.alsa"):
            self.assertNotIn(forbidden, self.text.lower())
