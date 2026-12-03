"""r0153 immutable release contract: Legacy Aircheck retirement (roadmap 2.1-A).

The release-introducing commit R is a single child of the accepted engineering/documentation commit and adds only
the manifest, the release notes and this test. Everything executable is in the accepted ancestry, so every claim
here is provable from the published history alone.

r0153 declares no migration and no protected-runtime change (generation 16, runtime version 13, manifest protocol 5
all stay as installed by r0152; ``protected_runtime`` is null, like every ordinary release). It reconciles the four
inert Legacy Aircheck compatibility units as *changed* units, restarts Gunicorn, Monitoring and the encoders, and
refuses every starting release other than r0152.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from django.test import SimpleTestCase

from .phase_b_helpers import RUNTIME_ROOT  # noqa: F401  (protected runtime on sys.path)
from isadoraair_updater.process import CommandRunner
from isadoraair_updater.release import (
    ReleaseError, TrustedRepository, derive_plan, load_chain, manual_blockers, parse_manifest,
    resolve_known_managed_units,
)
from protected_bootstrap.policy import parse_policy_dict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
R0150 = "3761ec3d2c8cc9a13e24ca52b272863446f28e2e"
R0151 = "44a23fd5d1d78e6b11ed8a9047ee7508885f9833"
R0152 = "2100a461333bfc12b14d983c1aff0ec5df9b813e"
#: The accepted candidate (engineering + README + native-qualification correction) R is the only child of.
CANDIDATE = "13d6a81bf46e7d1fc9111a645ae7a59b6ff309cf"
CANDIDATE_TREE = "02d5bf352432740d117ad92b76b35afd1285ba00"
README_COMMIT = "a050b4b5c3814f2138605ba2fb4864060fe5eb1b"
ACCEPTED_ANCESTRY = (
    "dc7ccaf4679c57448f7e76efd733cb4ab9777065", "89ec605907c1462132735888f7839d9a1e59b2f2",
    "e3b6b2e6a3ed0ed5c5f74eb15da075d62f859f0a", "e149ffdaf8ba322d4db3bc1f54e936c8d737b53d",
    README_COMMIT, CANDIDATE,
)
#: Guest-only fixture commit used by the VM qualification; it must never be in the release ancestry.
VM_FIXTURE = "b2ee6d087e4f50bf66c50c09094fb5c4a7658722"
INERT_UNITS = [
    "isadoraair-aircheck-buffer.timer", "isadoraair-aircheck-buffer.service",
    "isadoraair-aircheck-recovery.timer", "isadoraair-aircheck-recovery.service",
]
RESTARTS = ["isadoraair-gunicorn", "isadoraair-monitoring", "isadoraair-encoders"]
RELEASE_FILES = {
    "deploy/releases/r0153.json",
    "docs/releases/r0153.md",
    "updatecenter/tests/test_r0153_release.py",
}
PROTECTED_PATHS = ("deploy/updater_runtime", "deploy/updater_bootstrap", "deploy/updater_attestations")


def git(*arguments: str, check: bool = True) -> bytes:
    return subprocess.run(["git", "-C", str(PROJECT_ROOT), *arguments], check=check, capture_output=True).stdout


def show(commit: str, path: str) -> bytes:
    return git("show", f"{commit}:{path}")


def introducing_commit() -> str:
    [commit] = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H", "HEAD", "--",
                   "deploy/releases/r0153.json").decode().split()
    return commit


def trusted_repository() -> TrustedRepository:
    return TrustedRepository(Path(git("rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()),
                             "unused", "main", CommandRunner())


class R0153ReleaseContractTests(SimpleTestCase):
    def setUp(self):
        self.release = introducing_commit()
        self.manifest = json.loads(show(self.release, "deploy/releases/r0153.json"))
        self.policy = parse_policy_dict(
            json.loads(show(self.release, "deploy/updater_runtime/protected-policy.json")), label="generation 16")

    def test_release_commit_is_a_single_child_of_the_accepted_candidate(self):
        self.assertEqual(git("rev-parse", f"{self.release}^").decode().strip(), CANDIDATE)
        self.assertEqual(len(git("rev-list", "--parents", "-n", "1", self.release).decode().split()), 2)
        self.assertEqual(set(git("diff", "--name-only", CANDIDATE, self.release).decode().split()), RELEASE_FILES)
        self.assertEqual(git("rev-parse", f"{CANDIDATE}^{{tree}}").decode().strip(), CANDIDATE_TREE)

    def test_accepted_ancestry_is_linear_and_intact_above_r0152(self):
        listed = git("rev-list", "--reverse", f"{R0152}..{CANDIDATE}").decode().split()
        self.assertEqual(tuple(listed), ACCEPTED_ANCESTRY)
        self.assertEqual(git("rev-list", "--merges", f"{R0152}..{self.release}").decode().split(), [])
        subprocess.run(["git", "-C", str(PROJECT_ROOT), "merge-base", "--is-ancestor", R0152, self.release], check=True)

    def test_the_vm_only_fixture_is_not_in_the_release_ancestry(self):
        # The fixture object normally is not even present; if it is, it must not be an ancestor.
        result = subprocess.run(["git", "-C", str(PROJECT_ROOT), "merge-base", "--is-ancestor", VM_FIXTURE,
                                 self.release], capture_output=True)
        self.assertNotEqual(result.returncode, 0)

    def test_manifest_declares_exactly_the_reviewed_plan(self):
        manifest = self.manifest
        self.assertEqual((manifest["release_id"], manifest["previous_release_id"]), ("r0153", "r0152"))
        self.assertEqual(manifest["minimum_updater_protocol_version"], 5)
        self.assertEqual(manifest["minimum_supported_release_id"], "r0152")
        self.assertEqual(manifest["migrations_required"], [])
        self.assertIsNone(manifest["migration_compatibility"])
        self.assertEqual((manifest["systemd_units_changed"], manifest["systemd_units_new_required"],
                          manifest["systemd_units_new_optional"], manifest["systemd_units_removed_or_renamed"]),
                         (INERT_UNITS, [], [], []))
        self.assertEqual(manifest["services_requiring_restart"], RESTARTS)
        self.assertNotIn("isadoraair-manual-aircheck", manifest["services_requiring_restart"])
        for field in ("manual_bootstrap_required", "python_requirements_changed", "collectstatic_required",
                      "nginx_changed", "runtime_components_changed"):
            self.assertIs(manifest[field], False, field)
        self.assertEqual(manifest["apt_packages_new"], [])
        self.assertLessEqual(len(manifest["summary"]), 500)
        parse_manifest(manifest, label="r0153.json")

    def test_protected_runtime_generation_sixteen_is_unchanged(self):
        self.assertIsNone(self.manifest["protected_runtime"])
        for path in PROTECTED_PATHS:
            self.assertEqual(git("diff", "--name-only", R0152, self.release, "--", path).decode().split(), [], path)
        descriptor = json.loads(show(self.release, "deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["runtime_version"]), (16, 13))
        for path in ("isadoraair/runtime_components.json", "deploy/isadoraair.nginx", "requirements.txt"):
            self.assertEqual(show(R0152, path), show(self.release, path), path)

    def test_every_declared_unit_changed_and_is_already_a_known_managed_unit(self):
        mapping = self.policy.as_mapping()
        for unit in INERT_UNITS:
            self.assertIn(unit, mapping, unit)
            self.assertNotEqual(show(R0152, f"deploy/{unit}"), show(self.release, f"deploy/{unit}"), unit)
        self.assertEqual(sorted(mapping), sorted(parse_policy_dict(
            json.loads(show(R0152, "deploy/updater_runtime/protected-policy.json")), label="generation 16 (r0152)"
        ).as_mapping()))

    def test_the_chain_through_r0153_is_valid_and_r0153_is_the_latest(self):
        chain = load_chain(trusted_repository(), self.release)
        self.assertEqual([entry.manifest.release_id for entry in chain[-2:]], ["r0152", "r0153"])
        self.assertEqual(chain[-1].commit, self.release)
        self.assertEqual(chain[-2].commit, R0152)

    def test_exact_r0152_plans_r0153_without_manual_blockers(self):
        known = resolve_known_managed_units(active_policy=self.policy)
        plan = derive_plan(trusted_repository(), self.release, R0152, "r0153", known_units=known)
        self.assertEqual((plan.installed_release_id, plan.target_release_id), ("r0152", "r0153"))
        self.assertEqual(plan.releases_in_plan, ("r0153",))
        self.assertEqual(plan.migrations_required, ())
        self.assertEqual(plan.systemd_units_changed, tuple(INERT_UNITS))
        self.assertEqual((plan.systemd_units_new_required, plan.systemd_units_new_optional,
                          plan.systemd_units_removed_or_renamed), ((), (), ()))
        self.assertEqual(plan.services_requiring_restart, tuple(RESTARTS))
        self.assertIsNone(plan.protected_runtime)
        self.assertEqual(manual_blockers(plan, known_units=known), ())

    def test_every_older_starting_release_is_refused_by_the_trusted_planner(self):
        known = resolve_known_managed_units(active_policy=self.policy)
        repository = trusted_repository()
        for installed in (R0151, R0150):
            with self.subTest(installed=installed[:7]):
                with self.assertRaisesRegex(ReleaseError, "installed release is older than r0153 permits"):
                    derive_plan(repository, self.release, installed, "r0153", known_units=known)

    def test_the_manifest_cannot_declare_a_recorder_restart(self):
        with self.assertRaises(Exception):
            parse_manifest(dict(self.manifest, services_requiring_restart=["isadoraair-manual-aircheck"]),
                           label="r0153-restart.json")
