"""2.1-A: proof that the encoder service (and any legacy writer it ran) has stopped.

The check's authority is systemd: the unit's state, its queued job, its boot
enablement and its cgroup, plus the socket table for the legacy telnet port.
Nothing here touches a real unit or /run/isadoraair: systemctl output is
injected, cgroup trees are synthetic, and the two real-kernel controls only
read this process's own cgroup and open an ephemeral loopback socket.
"""
import socket
import subprocess
import sys
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase

from encoders.services import legacy_writer as lw

STOPPED_PROPS = {"LoadState": "loaded", "ActiveState": "inactive", "SubState": "dead", "MainPID": "0",
                 "ControlPID": "0", "Job": "", "ControlGroup": "", "UnitFileState": "disabled"}


def verdict(props=None, populated=False, listeners=0):
    def show():
        if isinstance(props, Exception):
            raise props
        return dict(STOPPED_PROPS if props is None else props)

    def cgroup(_group):
        if isinstance(populated, Exception):
            raise populated
        return populated

    def tcp(_port):
        if isinstance(listeners, Exception):
            raise listeners
        return listeners

    return lw.encoder_service_stopped(show=show, populated=cgroup, listeners=tcp)


class VerdictTests(SimpleTestCase):
    def test_stopped_only_when_every_check_positively_passes(self):
        self.assertEqual(verdict(), (lw.STOPPED, []))
        self.assertEqual(verdict(dict(STOPPED_PROPS, ActiveState="failed", SubState="failed"))[0], lw.STOPPED)

    def test_any_sign_of_life_is_not_stopped(self):
        cases = {
            "active": dict(STOPPED_PROPS, ActiveState="active", SubState="running", MainPID="4101"),
            "deactivating": dict(STOPPED_PROPS, ActiveState="deactivating", SubState="stop-sigterm"),
            "main pid": dict(STOPPED_PROPS, MainPID="4101"),
            "control pid": dict(STOPPED_PROPS, ControlPID="4102"),
            "queued start": dict(STOPPED_PROPS, Job="812"),
            "boot enabled": dict(STOPPED_PROPS, UnitFileState="enabled"),
            "masked": dict(STOPPED_PROPS, UnitFileState="masked"),
        }
        for name, props in cases.items():
            with self.subTest(name):
                self.assertEqual(verdict(props)[0], lw.NOT_STOPPED)
        self.assertEqual(verdict(populated=True)[0], lw.NOT_STOPPED)
        self.assertEqual(verdict(listeners=1)[0], lw.NOT_STOPPED)

    def test_anything_that_cannot_be_established_is_indeterminate_never_stopped(self):
        """Codex P1-A: an incomplete inspection must not clear the install."""
        cases = {
            "systemctl failed": dict(props=OSError("systemctl show exited 1")),
            "systemctl timed out": dict(props=subprocess.TimeoutExpired("systemctl", 15)),
            "property missing": dict(props={k: v for k, v in STOPPED_PROPS.items() if k != "Job"}),
            "unit not loaded": dict(props=dict(STOPPED_PROPS, LoadState="not-found")),
            "cgroup unreadable": dict(populated=PermissionError("denied")),
            "cgroup malformed": dict(populated=ValueError("no populated line")),
            "socket table unreadable": dict(listeners=PermissionError("denied")),
            "socket table malformed": dict(listeners=ValueError("malformed row")),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                result, reasons = verdict(**kwargs)
                self.assertEqual(result, lw.INDETERMINATE)
                self.assertTrue(reasons)

    def test_positive_activity_wins_over_an_incomplete_check(self):
        result, reasons = verdict(dict(STOPPED_PROPS, MainPID="4101"), listeners=OSError("denied"))
        self.assertEqual(result, lw.NOT_STOPPED)
        self.assertEqual(len(reasons), 2)

    def test_both_the_reported_and_the_conventional_cgroup_are_checked(self):
        seen = []
        lw.encoder_service_stopped(show=lambda: dict(STOPPED_PROPS, ControlGroup="/system.slice/custom.service"),
                                   populated=lambda g: seen.append(g) or False, listeners=lambda _p: 0)
        self.assertEqual(sorted(seen), ["/system.slice/custom.service", lw.DEFAULT_CGROUP])

    def test_systemctl_show_parses_and_fails_closed(self):
        lines = "\n".join(f"{k}={v}" for k, v in STOPPED_PROPS.items()).encode()
        with patch.object(lw.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, lines, b"")) as run:
            self.assertEqual(lw.systemctl_show(), STOPPED_PROPS)
        self.assertEqual(run.call_args.args[0][:3], ["systemctl", "show", lw.ENCODER_UNIT])
        with patch.object(lw.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", b"no bus")):
            with self.assertRaises(OSError):
                lw.systemctl_show()


class CgroupTests(SimpleTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "cgroup.controllers").write_text("cpu memory pids\n")
        self.group = self.root / "system.slice" / "isadoraair-encoders.service"

    def events(self, text):
        self.group.mkdir(parents=True, exist_ok=True)
        (self.group / "cgroup.events").write_text(text)

    def test_populated_values(self):
        self.events("populated 1\nfrozen 0\n")
        self.assertTrue(lw.cgroup_populated(lw.DEFAULT_CGROUP, self.root))
        self.events("populated 0\nfrozen 0\n")
        self.assertFalse(lw.cgroup_populated(lw.DEFAULT_CGROUP, self.root))

    def test_a_removed_cgroup_is_empty(self):
        self.assertFalse(lw.cgroup_populated(lw.DEFAULT_CGROUP, self.root))

    def test_unestablished_answers_raise(self):
        self.events("frozen 0\n")
        with self.assertRaises(ValueError):
            lw.cgroup_populated(lw.DEFAULT_CGROUP, self.root)
        (self.group / "cgroup.events").unlink()
        with self.assertRaises(OSError):  # the cgroup exists but its events file does not
            lw.cgroup_populated(lw.DEFAULT_CGROUP, self.root)
        (self.root / "cgroup.controllers").unlink()
        with self.assertRaises(OSError):  # not a cgroup v2 hierarchy at all
            lw.cgroup_populated(lw.DEFAULT_CGROUP, self.root)
        with self.assertRaises(OSError):
            lw.cgroup_populated(lw.DEFAULT_CGROUP, self.root / "absent")

    def test_real_renamed_inode_held_by_a_live_child_is_not_cleared(self):
        """Codex P1-A counterexample on a real kernel: a child keeps appending
        to a renamed working file.  The verdict no longer looks at file names;
        the child's cgroup is populated, so it is NOT STOPPED."""
        cgroup_root = Path("/sys/fs/cgroup")
        if not (cgroup_root / "cgroup.controllers").is_file():
            self.skipTest("no cgroup v2 hierarchy visible here")
        with tempfile.TemporaryDirectory() as scratch:
            working = Path(scratch, "aircheck-current.audio")
            working.write_bytes(b"original")
            child = subprocess.Popen(
                [sys.executable, "-I", "-c",
                 "import sys; f=open(sys.argv[1],'ab'); print('ready', flush=True); sys.stdin.read(1); "
                 "f.write(b'continued'); f.flush()", str(working)],
                text=True, stdout=subprocess.PIPE, stdin=subprocess.PIPE)
            try:
                child.stdout.readline()
                working.rename(Path(scratch, "rotated.audio"))
                line = Path(f"/proc/{child.pid}/cgroup").read_text().strip().splitlines()[-1]
                group = line.split("::", 1)[1]
                self.assertTrue(lw.cgroup_populated(group, cgroup_root))
                result, _ = lw.encoder_service_stopped(
                    show=lambda: dict(STOPPED_PROPS, ControlGroup=group),
                    populated=lambda g: lw.cgroup_populated(g, cgroup_root), listeners=lambda _p: 0)
                self.assertEqual(result, lw.NOT_STOPPED)
            finally:
                child.communicate("a", timeout=10)
            self.assertEqual(Path(scratch, "rotated.audio").read_bytes(), b"originalcontinued")


class ListenerTests(SimpleTestCase):
    HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"

    def table(self, *rows, name="tcp"):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name, name)
        path.write_text(self.HEADER + "".join(rows))
        return str(path)

    def row(self, port, state):
        return f"   0: 0100007F:{port:04X} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000  1000 0 1 1\n"

    def test_counts_only_listeners_on_the_port(self):
        tcp = self.table(self.row(1234, "0A"), self.row(1234, "01"), self.row(8000, "0A"))
        self.assertEqual(lw.tcp_listeners(1234, (tcp,)), 1)
        self.assertEqual(lw.tcp_listeners(1235, (tcp,)), 0)

    def test_unreadable_or_malformed_tables_raise_and_only_a_missing_ipv6_table_is_tolerated(self):
        tcp = self.table(self.row(1234, "01"))
        self.assertEqual(lw.tcp_listeners(1234, (tcp, "/nonexistent/tcp6")), 0)
        with self.assertRaises(OSError):
            lw.tcp_listeners(1234, ("/nonexistent/tcp", tcp))
        with self.assertRaises(ValueError):
            lw.tcp_listeners(1234, (self.table("garbage\n"),))
        with self.assertRaises(ValueError):
            lw.tcp_listeners(1234, (self.table(self.HEADER + "   0: nonsense\n"),))

    def test_real_kernel_listener_is_seen_and_then_gone(self):
        if not Path("/proc/net/tcp").is_file():
            self.skipTest("no /proc/net/tcp here")
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            self.assertEqual(lw.tcp_listeners(port), 1)
        finally:
            server.close()
        self.assertEqual(lw.tcp_listeners(port), 0)

    def test_truncated_or_invalid_socket_rows_cannot_clear_stop_gate(self):
        rows = ("  0: 0100007F:04D2 00000000:0000 0\n", self.row(1234, "0"),
                self.row(1234, "ZZ"), self.row(1234, "FF"), self.row(1234, "0A").replace("04D2", "4D2"))
        for row in rows:
            with self.subTest(row=row):
                path = self.table(row)
                verdict, _ = lw.encoder_service_stopped(
                    show=lambda: dict(STOPPED_PROPS), populated=lambda _: False,
                    listeners=lambda port: lw.tcp_listeners(port, (path,)))
                self.assertEqual(verdict, lw.INDETERMINATE)


class EncodersStoppedCommandTests(SimpleTestCase):
    """SimpleTestCase: the mode needs no database."""

    def run_command(self, result):
        out = StringIO()
        with patch.object(lw, "encoder_service_stopped", return_value=result):
            try:
                call_command("check_encoder_retirement_readiness", "--encoders-stopped", stdout=out)
                return 0, out.getvalue()
            except CommandError as exc:
                return 1, out.getvalue() + str(exc)

    def test_exit_status_follows_the_verdict(self):
        self.assertEqual(self.run_command((lw.STOPPED, [])), (0, "encoder service: STOPPED\n"))
        status, text = self.run_command((lw.NOT_STOPPED, ["cgroup x still has processes"]))
        self.assertEqual(status, 1)
        self.assertIn("NOT STOPPED", text)
        self.assertIn("do not install", text)
        status, text = self.run_command((lw.INDETERMINATE, ["listening sockets could not be inspected"]))
        self.assertEqual(status, 1)
        self.assertIn("INDETERMINATE", text)

    def test_the_old_file_probe_flags_are_gone(self):
        for flag in ("--writer-state-only", "--require-writer-stopped"):
            with self.subTest(flag), self.assertRaises(CommandError):
                call_command("check_encoder_retirement_readiness", flag, stdout=StringIO())


class RunbookConsistencyTests(SimpleTestCase):
    """The runbook is the operator's control for the writer/maintenance transition."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        root = Path(__file__).resolve().parents[2]
        cls.text = (root / "docs" / "LEGACY_AIRCHECK_RETIREMENT.md").read_text()
        cls.procedure = cls.text.split("## 6. Station transition")[1].split("## 7.")[0]

    def test_gates_are_in_order(self):
        order = ["**Ready to stop**", "sudo systemctl disable isadoraair-encoders",
                 "sudo systemctl stop isadoraair-encoders", "gate --encoders-stopped",
                 "**Install** through the Update Center", "gate --converged", "sudo systemctl enable isadoraair-encoders"]
        positions = [self.procedure.index(marker) for marker in order]
        self.assertEqual(positions, sorted(positions))

    def test_no_state_restarts_encoders_without_first_establishing_updater_and_checkout_state(self):
        table = self.procedure.split("### 6.1")[1]
        for state in ("**A.", "**B.", "**C.", "**D.", "**E.", "**F.", "**G."):
            self.assertIn(state, table)
        self.assertIn("no legacy fallback", self.text.lower())
        self.assertNotIn("restart isadoraair-encoders` (the new code starts", table)

    def test_release_and_preservation_requirements_are_stated(self):
        self.assertIn("`services_requiring_restart`", self.text)
        self.assertIn("independent of the station", self.text)
        self.assertIn("sha256sum --check --strict SHA256SUMS", self.text)
        self.assertNotIn("preserve_legacy_aircheck_evidence.sh", self.text)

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
