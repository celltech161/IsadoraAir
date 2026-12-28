"""What generation 17 may change and what it may not."""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from unittest import mock

from django.test import SimpleTestCase

import updatecenter.tests.phase_b_helpers  # noqa: F401 -- makes the runtime importable
from isadoraair_updater.chain import SinglePassRepository
from isadoraair_updater.process import CommandRunner
from isadoraair_updater import MANIFEST_PROTOCOL_VERSION, PROTOCOL_VERSION, SUPPORTED_WIRE_PROTOCOLS, analyzer, release
from protected_bootstrap.policy import PolicyError, parse_policy_dict

ROOT = Path(__file__).resolve().parents[2]
R0190 = "2044851560c2162b1b04db18affba3e5bf5fe58b"
POLICY = "deploy/updater_runtime/protected-policy.json"


def at_r0190(path):
    return subprocess.run(["git", "-C", str(ROOT), "show", f"{R0190}:{path}"], check=True, capture_output=True).stdout


class CompatibilityTests(SimpleTestCase):
    def test_protocols_stay(self):
        self.assertEqual((MANIFEST_PROTOCOL_VERSION, PROTOCOL_VERSION, SUPPORTED_WIRE_PROTOCOLS), (5, 4, (3, 4)))

    def test_the_signed_policy_is_unchanged_and_names_no_path_unit(self):
        raw = (ROOT / POLICY).read_bytes()
        self.assertEqual(raw, at_r0190(POLICY))
        self.assertNotIn(b".path", raw)

    def test_restart_order_and_unit_policies_are_unchanged(self):
        old = {}
        source = at_r0190("deploy/updater_runtime/isadoraair_updater/release.py").decode()
        exec(compile(re.search(r"^RESTART_ORDER = \(.*?^\)$", source, re.M | re.S)[0], "r0190", "exec"), old)
        self.assertEqual(old["RESTART_ORDER"], release.RESTART_ORDER)

    def test_the_policy_parser_reads_path_units_and_only_whole_names(self):
        policy = json.loads((ROOT / POLICY).read_text())
        for name, good in (("a.service", True), ("a.timer", True), ("a.path", True), ("a.socket", False), ("a.path.d", False), ("../a.path", False),
                           ("a.path\n", False), ("a.service\n", False), (".path", False), ("*.path", False), ("a b.path", False)):
            with self.subTest(name):
                entry = {**policy["managed_units"][0], "unit": name}
                try:
                    parse_policy_dict({**policy, "managed_units": [entry]}, label="x")
                    accepted = True
                except PolicyError:
                    accepted = False
                self.assertIs(accepted, good)

    def test_the_verification_rules_are_those_of_r0190(self):
        """Manifests cannot name a path unit yet. r0172 added one without declaring it, which is right for the runtimes
        that install it: a wider pattern here would refuse r0172, and with it every update that crosses it."""
        for path in ("deploy/updater_runtime/isadoraair_updater/release.py", "updatecenter/manifest.py"):
            self.assertEqual((ROOT / path).read_bytes(), at_r0190(path), path)

    def test_an_update_across_the_release_that_added_the_path_unit(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(["git", "clone", "-q", "--bare", "--shared", str(ROOT), f"{folder}/t.git"], check=True, capture_output=True)
            repository = SinglePassRepository(Path(folder) / "t.git", "unused", "main", CommandRunner())
            chain = release.load_chain(repository, R0190)
            at = {entry.manifest.release_id: entry.commit for entry in chain}
            units = release.resolve_known_managed_units(active_policy=parse_policy_dict(json.loads((ROOT / POLICY).read_text()), label="x"))
            plan = release.derive_plan(repository, at["r0172"], at["r0171"], "r0172", known_units=units)
        self.assertEqual((plan.installed_release_id, plan.target_release_id), ("r0171", "r0172"))

    def test_what_root_may_touch_is_compiled(self):
        self.assertEqual({unit for work in analyzer.HELD_WORK for unit in work.units}, {
            "isadoraair-analyze.service", "isadoraair-analyze.path", "isadoraair-analyze.timer",
            "isadoraair-backup.service", "isadoraair-backup.timer"})
        for work in analyzer.HELD_WORK:
            for unit in work.units:
                self.assertTrue((ROOT / "deploy" / unit).is_file(), unit)


class SlotOnDiskTests(SimpleTestCase):
    """Found by the rehearsal: a power cut soon after the handoff left the active slot full of empty files, because the
    runtime that stages a slot does not sync it, while the record that makes it the active one is durable at once."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("updaterd_of_generation17", ROOT / "deploy/updater_runtime/updaterd.py")
        self.updaterd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.updaterd)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.slots = Path(folder.name) / "slots"
        self.slot = self.slots / "B"
        for name in ("updaterd.py", "protected-policy.json", "isadoraair_updater/analyzer.py", "isadoraair_updater/daemon.py", "protected_bootstrap/trust.py"):
            (self.slot / name).parent.mkdir(parents=True, exist_ok=True)
            (self.slot / name).write_text("x")
        (self.slots / ".staging/attestations-B").mkdir(parents=True)
        (self.slots / ".staging/attestations-B/00-primary.json").write_text("{}")
        (self.slots / ".staging/descriptor-B.json").write_text("{}")
        self.synced = []
        for patch in (mock.patch.object(self.updaterd, "_ENTRY_ROOT", self.slot),
                      mock.patch.object(self.updaterd.os, "fsync", lambda fd: self.synced.append(Path(os.readlink(f"/proc/self/fd/{fd}"))))):
            patch.start()
            self.addCleanup(patch.stop)

    def test_every_file_and_folder_and_files_first(self):
        self.updaterd._settle_on_disk(expected_slot="B")
        every = {self.slot, *self.slot.rglob("*")}
        staging = self.slots / ".staging"
        self.assertLessEqual(every | {self.slots, staging, *staging.rglob("*")}, set(self.synced))
        for path in every - {self.slot}:
            self.assertLess(self.synced.index(path), self.synced.index(path.parent), path)

    def test_a_slot_that_cannot_be_synced_or_holds_a_link_ends_the_process(self):
        with mock.patch.object(self.updaterd.os, "fsync", side_effect=OSError("no")), self.assertRaises(OSError):
            self.updaterd._settle_on_disk(expected_slot="B")
        (self.slot / "link.py").symlink_to("/etc/hostname")
        with self.assertRaises(OSError):
            self.updaterd._settle_on_disk(expected_slot="B")

    def test_it_comes_before_anything_that_could_accept(self):
        """main() syncs before it even imports the package that talks to the supervisor."""
        class Reached(Exception):
            pass
        arguments = ["--expected-slot", "B", "--expected-generation", "17", "--expected-descriptor-sha256", "0" * 64]
        with mock.patch.object(self.updaterd.sys, "argv", ["updaterd.py", *arguments]), mock.patch.object(self.updaterd.os, "geteuid", return_value=0), \
                mock.patch.object(self.updaterd, "_assert_protected_install"), mock.patch.object(self.updaterd, "_assert_descriptor_identity"), \
                mock.patch.object(self.updaterd, "_settle_on_disk", side_effect=Reached), \
                mock.patch.object(self.updaterd, "Path", side_effect=AssertionError("went on")), self.assertRaises(Reached):
            self.updaterd.main()
