"""2.1-A: the four legacy Aircheck maintenance units become inert compatibility
units under the EXISTING signed protected policy (generation 16).

No protected-runtime generation change, no policy change and no manual Git
advance is needed: the updater already installs a changed template for a name
its signed policy lists (INSTALL_ONLY services, ENABLE_NOW timers). These tests
run the real protected ``SystemdManager`` under the checked-in signed policy.
Permanent unit removal, and a general signed retirement capability, are the
deployment/updater project's.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from .phase_b_helpers import config_dict
from .test_phase_b_systemd_daemon import FakeSystemRunner, plan
from isadoraair_updater.config import validate_config_dict
from isadoraair_updater.release import UnitActivationPolicy, resolve_unit_policy
from isadoraair_updater.systemd import SystemdManager
from protected_bootstrap.policy import parse_policy_dict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
R0152 = "2100a461333bfc12b14d983c1aff0ec5df9b813e"
R0190 = "2044851560c2162b1b04db18affba3e5bf5fe58b"
POLICY = "deploy/updater_runtime/protected-policy.json"
SERVICES = ("isadoraair-aircheck-buffer.service", "isadoraair-aircheck-recovery.service")
TIMERS = ("isadoraair-aircheck-buffer.timer", "isadoraair-aircheck-recovery.timer")
UNITS = SERVICES + TIMERS


def git(*arguments) -> bytes:
    return subprocess.run(["git", "-C", str(PROJECT_ROOT), *arguments], check=True, capture_output=True).stdout


def read(unit: str) -> str:
    return (PROJECT_ROOT / "deploy" / unit).read_text()


def directives(text: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    section = ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            section = line
            continue
        key, _, value = line.partition("=")
        result.setdefault(f"{section}{key}", []).append(value)
    return result


class InertUnitContentTests(SimpleTestCase):
    def test_timers_have_no_future_scheduled_execution_and_are_not_persistent(self):
        for unit in TIMERS:
            with self.subTest(unit=unit):
                found = directives(read(unit))
                self.assertEqual(found["[Timer]OnCalendar"], ["2000-01-01 00:00:00 UTC"])
                self.assertEqual(found["[Timer]Persistent"], ["false"])
                self.assertEqual(found["[Timer]RemainAfterElapse"], ["yes"])
                for monotonic in ("OnBootSec", "OnStartupSec", "OnUnitActiveSec", "OnUnitInactiveSec", "OnActiveSec"):
                    self.assertNotIn(f"[Timer]{monotonic}", found)
                self.assertEqual(found["[Timer]Unit"], [unit.replace(".timer", ".service")])
                self.assertIn("Deprecated", found["[Unit]Description"][0])

    def test_services_are_harmless_deprecated_no_ops(self):
        for unit in SERVICES:
            with self.subTest(unit=unit):
                found = directives(read(unit))
                self.assertEqual(found["[Service]ExecStart"], ["/bin/true"])
                self.assertEqual(found["[Service]Type"], ["oneshot"])
                self.assertIn("Deprecated", found["[Unit]Description"][0])
                for forbidden in ("User", "Group", "WorkingDirectory", "EnvironmentFile", "ExecStartPre",
                                  "ExecStartPost", "ExecStop"):
                    self.assertNotIn(f"[Service]{forbidden}", found)

    def test_no_unit_references_a_deleted_management_command(self):
        commands = {p.stem for p in PROJECT_ROOT.glob("*/management/commands/*.py")}
        for unit in UNITS:
            text = read(unit)
            self.assertNotIn("maintain_aircheck", text)
            self.assertNotIn("manage.py", text)
        for path in sorted((PROJECT_ROOT / "deploy").glob("*.service")):
            for command in re.findall(r"manage\.py\s+([A-Za-z0-9_]+)", path.read_text()):
                with self.subTest(unit=path.name, command=command):
                    self.assertIn(command, commands)

    def test_only_the_documented_render_tokens_remain(self):
        for unit in UNITS:
            self.assertLessEqual(set(re.findall(r"@@[A-Z_]+@@", read(unit))), {"@@ISA_ROOT@@"})

    def test_units_pass_systemd_analyze_verify(self):
        if shutil.which("systemd-analyze") is None:
            self.skipTest("systemd-analyze is not installed")
        if os.environ.get("ISADORAAIR_TEST_SANDBOX"):
            # systemd-analyze creates /run/systemd inside the kernel sandbox, which the sandbox
            # containment check (correctly) treats as a visible host path for every later test.
            # The verification is run outside the runner and recorded as evidence instead.
            self.skipTest("systemd-analyze verify is run outside the kernel sandbox (see the runbook evidence)")
        with tempfile.TemporaryDirectory() as tmp:
            for unit in UNITS:
                (Path(tmp) / unit).write_text(read(unit).replace("@@ISA_ROOT@@", "/opt/isadoraair"))
            result = subprocess.run(["systemd-analyze", "verify", *[str(Path(tmp) / u) for u in UNITS]],
                                    capture_output=True, text=True)
        relevant = [line for line in (result.stdout + result.stderr).splitlines() if "isadoraair-aircheck" in line]
        self.assertEqual(relevant, [])

    def test_timer_calendar_never_elapses_again(self):
        if shutil.which("systemd-analyze") is None:
            self.skipTest("systemd-analyze is not installed")
        out = subprocess.run(["systemd-analyze", "calendar", "2000-01-01 00:00:00 UTC"], capture_output=True, text=True)
        self.assertIn("never", out.stdout.lower())

    def test_the_legacy_command_and_unit_names_are_unchanged(self):
        self.assertEqual(sorted(p.name for p in (PROJECT_ROOT / "deploy").glob("isadoraair-aircheck-*")), sorted(UNITS))


class SignedPolicyStillAuthorizesThemTests(SimpleTestCase):
    def test_policy_is_unchanged_since_r0152_and_the_protected_runtime_was_until_r0190(self):
        # Generation 17 changes the runtime's code, not its policy, which is what authorizes these units.
        self.assertEqual(git("diff", "--name-only", R0152, R0190, "--", "deploy/updater_runtime").decode().split(), [])
        self.assertEqual(git("diff", "--name-only", R0152, "--", POLICY).decode().split(), [])
        policy = parse_policy_dict(json.loads((PROJECT_ROOT / POLICY).read_bytes()), label="candidate")
        for unit in SERVICES:
            self.assertIs(resolve_unit_policy(unit, signed_policy=policy), UnitActivationPolicy.INSTALL_ONLY)
        for unit in TIMERS:
            self.assertIs(resolve_unit_policy(unit, signed_policy=policy), UnitActivationPolicy.ENABLE_NOW)

    def test_the_four_templates_were_the_only_deploy_unit_changes(self):
        changed = git("diff", "--name-only", R0152, "--", "deploy").decode().split()
        units = sorted(p for p in changed if re.fullmatch(r"deploy/[^/]+\.(service|timer|path)", p))
        # r0172 adds the analyzer's watcher, which an operator installs by hand; the updater does not manage .path units.
        self.assertEqual(units, sorted([f"deploy/{u}" for u in UNITS] + ["deploy/isadoraair-analyze.path"]))


class ReconcileUnderGenerationSixteenTests(SimpleTestCase):
    """Upgrade, catch-up, fresh installation and restore, through the real
    protected SystemdManager and the checked-in signed policy."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = validate_config_dict(config_dict(self.root, str(self.root / "upstream.git")),
                                           allow_local_repository=True)
        self.runner = FakeSystemRunner()
        self.signed = parse_policy_dict(json.loads((PROJECT_ROOT / POLICY).read_bytes()), label="candidate")
        self.manager = SystemdManager(self.config, self.runner, enforce_root_ownership=False, signed_policy=self.signed)
        self.unit_root = self.config.systemd_unit_root
        self.unit_root.mkdir(parents=True, exist_ok=True)

    def rendered(self, text: str) -> str:
        return (text.replace("@@ISA_USER@@", self.config.render_values["isa_user"])
                .replace("@@ISA_ROOT@@", self.config.render_values["isa_root"]))

    def verbs(self):
        return [call[1] for call in self.runner.calls]

    def install_old(self):
        for unit in UNITS:
            (self.unit_root / unit).write_text(self.rendered(git("show", f"{R0152}:deploy/{unit}").decode()))

    def test_upgrade_from_r0152_replaces_the_four_installed_templates_and_activates_nothing(self):
        self.install_old()
        result = self.manager.reconcile(PROJECT_ROOT, plan(systemd_units_changed=UNITS))
        self.assertEqual(sorted(result["changed"]), sorted(UNITS))
        self.assertEqual(result["enabled"], [])
        self.assertEqual(sorted(result["installed_only"]), sorted(SERVICES))
        self.assertEqual(self.verbs().count("daemon-reload"), 1)
        for forbidden in ("enable", "start", "restart", "disable", "stop", "mask"):
            self.assertNotIn(forbidden, self.verbs())
        for unit in UNITS:
            text = (self.unit_root / unit).read_text()
            self.assertEqual(text, self.rendered(read(unit)))
            self.assertNotIn("@@", text)
            self.assertNotIn("manage.py", text)
            self.assertEqual((self.unit_root / unit).stat().st_mode & 0o777, 0o644)

    def test_catch_up_plan_that_enables_the_timers_enables_only_inert_timers(self):
        # An older station's cumulative plan can list a timer as newly required (ENABLE_NOW).
        result = self.manager.reconcile(PROJECT_ROOT, plan(
            systemd_units_changed=UNITS, systemd_units_new_required=TIMERS + SERVICES))
        self.assertEqual(sorted(result["enabled"]), sorted(TIMERS))
        for call in self.runner.calls:
            if "enable" in call:
                self.assertIn(call[-1], TIMERS)
        for unit in TIMERS:
            body = (self.unit_root / unit).read_text()
            self.assertIn("OnCalendar=2000-01-01", body)
            self.assertNotIn("OnUnitActiveSec", body)

    def test_fresh_installation_and_restore_render_only_inert_units(self):
        # Fresh installs and DR stage 90 install every deploy/*.service|timer|path verbatim (with the same
        # render tokens) and never enable anything, so the only legacy-named content they can ever install
        # is this inert content.
        stage = (PROJECT_ROOT / "deploy/restore/90-system-config.sh").read_text()
        self.assertIn("deploy/", stage)
        self.assertNotIn("aircheck-buffer", stage)
        self.assertNotIn("aircheck-recovery", stage)
        self.assertNotRegex(stage, r"(?m)^\s*(?:sudo\s+)?systemctl\s+(?:enable|start)\b")
        readme = (PROJECT_ROOT / "deploy/README.md").read_text()
        self.assertNotRegex(readme, r"enable --now[^\n]*aircheck-(?:buffer|recovery)")
        for line in readme.splitlines():
            if line.lstrip().startswith(("sudo systemctl enable", "isadoraair-", "# sudo systemctl enable")):
                self.assertNotIn("aircheck-buffer", line)
                self.assertNotIn("aircheck-recovery", line)
        for unit in UNITS:
            text = read(unit)
            self.assertTrue("ExecStart=/bin/true" in text or "OnCalendar=2000-01-01" in text)

    def test_a_second_reconcile_is_idempotent(self):
        self.manager.reconcile(PROJECT_ROOT, plan(systemd_units_changed=UNITS))
        self.runner.calls.clear()
        again = self.manager.reconcile(PROJECT_ROOT, plan(systemd_units_changed=UNITS))
        self.assertEqual((again["changed"], again["daemon_reload"]), ([], False))
