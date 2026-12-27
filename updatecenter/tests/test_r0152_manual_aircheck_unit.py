"""r0152: protected-runtime generation 16 authorizes installing the Manual
Aircheck recorder unit, INSTALL_ONLY, through the signed policy alone (no
protected-runtime Python change).

r0151 shipped the same unit file as report-only optional. Generation 15 does
not know its name, so it may not be "promoted"; r0152 therefore changes the
file and declares it as changed, the path the updater already uses to make an
existing template authoritative through a new signed policy.

Release-state facts (manifest, descriptor, signature and derived plans) belong
to the release-introducing commit, which needs the offline signature.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from .phase_b_helpers import config_dict
from isadoraair_updater.config import validate_config_dict
from isadoraair_updater.release import (
    CORE_SERVICES, MANAGED_UNIT_POLICIES, RESTART_ORDER, UnitActivationPolicy,
    resolve_known_managed_units, resolve_unit_policy,
)
from isadoraair_updater.systemd import SystemdError, SystemdManager
from protected_bootstrap.policy import parse_policy_dict

from .test_phase_b_systemd_daemon import FakeSystemRunner, plan

PROJECT_ROOT = Path(__file__).resolve().parents[2]
R0151 = "44a23fd5d1d78e6b11ed8a9047ee7508885f9833"
R0190 = "2044851560c2162b1b04db18affba3e5bf5fe58b"
UNIT = "isadoraair-manual-aircheck.service"
SERVICE = UNIT.removesuffix(".service")
POLICY = "deploy/updater_runtime/protected-policy.json"


def git(*arguments) -> bytes:
    return subprocess.run(["git", "-C", str(PROJECT_ROOT), *arguments], check=True, capture_output=True).stdout


def policy(raw: bytes, label: str):
    return parse_policy_dict(json.loads(raw), label=label)


class GenerationSixteenPolicyTests(SimpleTestCase):
    def setUp(self):
        self.raw = (PROJECT_ROOT / POLICY).read_bytes()
        self.current = policy(self.raw, "candidate policy")
        self.previous = policy(git("show", f"{R0151}:{POLICY}"), "generation 15 policy")

    def test_the_policy_is_canonical(self):
        value = json.loads(self.raw)
        self.assertEqual(self.raw, (json.dumps(value, indent=2, sort_keys=True) + "\n").encode())
        units = [entry["unit"] for entry in value["managed_units"]]
        self.assertEqual(units, sorted(units))

    def test_exactly_one_install_only_unit_is_added(self):
        previous, current = self.previous.as_mapping(), self.current.as_mapping()
        self.assertNotIn(UNIT, previous)
        self.assertEqual(current, {**previous, UNIT: "INSTALL_ONLY"})
        self.assertIs(resolve_unit_policy(UNIT, signed_policy=self.current), UnitActivationPolicy.INSTALL_ONLY)
        self.assertIn(UNIT, resolve_known_managed_units(active_policy=self.current))
        self.assertNotIn(UNIT, resolve_known_managed_units(active_policy=self.previous))

    def test_the_recorder_gains_no_restart_or_compiled_authority(self):
        self.assertNotIn(UNIT, MANAGED_UNIT_POLICIES)
        self.assertNotIn(SERVICE, CORE_SERVICES)
        self.assertNotIn(SERVICE, RESTART_ORDER)

    def test_generation_16_changed_no_protected_runtime_python(self):
        # Generation 16 is what r0152 published and every release up to r0190 kept.
        changed = git("diff", "--name-only", R0151, R0190, "--", "deploy/updater_runtime").decode().split()
        self.assertLessEqual(set(changed), {POLICY, "deploy/updater_runtime/protected-runtime-descriptor.json"})
        self.assertIn(POLICY, changed)

    def test_the_unit_file_changed_since_r0151_without_changing_its_directives(self):
        directives = lambda text: [line for line in text.splitlines() if line.strip() and not line.startswith("#")]
        before = git("show", f"{R0151}:deploy/{UNIT}").decode()
        after = (PROJECT_ROOT / "deploy" / UNIT).read_text()
        self.assertNotEqual(before, after)
        self.assertEqual(directives(before), directives(after))
        self.assertIn("PrivateIPC=no", directives(after))


class RecorderUnitReconciliationTests(SimpleTestCase):
    """The real protected SystemdManager under the candidate signed policy."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = validate_config_dict(config_dict(self.root, str(self.root / "upstream.git")),
                                           allow_local_repository=True)
        self.runner = FakeSystemRunner()
        self.signed = policy((PROJECT_ROOT / POLICY).read_bytes(), "candidate policy")
        self.manager = SystemdManager(self.config, self.runner, enforce_root_ownership=False,
                                      signed_policy=self.signed)
        self.installed = self.config.systemd_unit_root / UNIT
        # The two shapes of the aggregated plan: from r0150 it also carries r0151's optional report.
        self.plans = {
            "from r0151": plan(systemd_units_changed=(UNIT,)),
            "from r0150": plan(systemd_units_changed=(UNIT,), systemd_units_new_optional=(UNIT,)),
        }

    def reconcile(self, selected):
        self.runner.calls.clear()
        return self.manager.reconcile(PROJECT_ROOT, selected)

    def verbs(self):
        return [call[1] for call in self.runner.calls]

    def rendered(self, template: str) -> str:
        return (template.replace("@@ISA_USER@@", self.config.render_values["isa_user"])
                .replace("@@ISA_ROOT@@", self.config.render_values["isa_root"]))

    def test_absent_unit_is_rendered_installed_reloaded_and_left_inactive_and_disabled(self):
        for name, selected in self.plans.items():
            with self.subTest(name):
                if self.installed.exists():
                    self.installed.unlink()
                result = self.reconcile(selected)
                text = self.installed.read_text()
                self.assertEqual(text, self.rendered((PROJECT_ROOT / "deploy" / UNIT).read_text()))
                self.assertNotIn("@@", text)
                self.assertIn(f"User={self.config.render_values['isa_user']}\n", text)
                self.assertEqual(self.installed.stat().st_mode & 0o777, 0o644)
                self.assertEqual((result["changed"], result["installed_only"], result["enabled"]),
                                 ([UNIT], [UNIT], []))
                self.assertEqual(self.verbs(), ["daemon-reload", "show"])
                self.assertIn("--property=LoadState", self.runner.calls[-1])

    def test_manually_installed_r0151_unit_is_updated_without_touching_its_state(self):
        self.config.systemd_unit_root.mkdir(parents=True, exist_ok=True)
        self.installed.write_text(self.rendered(git("show", f"{R0151}:deploy/{UNIT}").decode()))
        self.installed.chmod(0o644)
        result = self.reconcile(self.plans["from r0151"])
        self.assertEqual(result["changed"], [UNIT])
        self.assertEqual(self.verbs(), ["daemon-reload", "show"])
        self.assertTrue(self.installed.read_text().startswith("# Installed by the Update Center"))

    def test_identical_existing_unit_is_not_rewritten_or_reloaded(self):
        self.reconcile(self.plans["from r0151"])
        before = self.installed.stat()
        result = self.reconcile(self.plans["from r0150"])
        self.assertEqual((result["changed"], result["daemon_reload"]), ([], False))
        self.assertEqual(self.verbs(), ["show"])
        self.assertEqual(self.installed.stat().st_ino, before.st_ino)

    def test_a_symlink_at_the_destination_is_refused(self):
        self.config.systemd_unit_root.mkdir(parents=True, exist_ok=True)
        self.installed.symlink_to(self.root / "elsewhere")
        with self.assertRaises(SystemdError):
            self.reconcile(self.plans["from r0151"])

    def test_generation_fifteen_cannot_install_it(self):
        manager = SystemdManager(self.config, self.runner, enforce_root_ownership=False,
                                 signed_policy=policy(git("show", f"{R0151}:{POLICY}"), "generation 15"))
        with self.assertRaises(SystemdError):
            manager.reconcile(PROJECT_ROOT, self.plans["from r0151"])
        self.assertFalse(self.installed.exists())
        self.assertEqual(self.runner.calls, [])
