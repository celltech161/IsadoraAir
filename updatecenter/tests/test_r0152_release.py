"""r0152 immutable release contract: Aircheck activation readiness.

The release-introducing commit R is a single child of the reviewed engineering commit and adds only the manifest,
the generation-16 protected-runtime descriptor, its attestation and the release notes. Everything executable is in
the engineering commit, so every claim here is provable from the published history alone.

r0152 declares no migration. It installs ``isadoraair-manual-aircheck.service`` through the signed generation-16
policy only (INSTALL_ONLY), declares it as a *changed* unit because generation 15 does not recognise its name,
and restarts Gunicorn, Monitoring and the encoders.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from django.test import SimpleTestCase

from .phase_b_helpers import RUNTIME_ROOT  # noqa: F401  (protected runtime on sys.path)
from isadoraair_updater.process import CommandRunner
from isadoraair_updater.release import (
    TrustedRepository, derive_plan, manual_blockers, parse_manifest, resolve_known_managed_units,
)
from protected_bootstrap.policy import parse_policy_dict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
R0150 = "3761ec3d2c8cc9a13e24ca52b272863446f28e2e"
R0151 = "44a23fd5d1d78e6b11ed8a9047ee7508885f9833"
#: The independently reviewed engineering commit R is the only child of.
ENGINEERING = "9009e7132f99acb737bb6b2f1a42f33c0841a492"
UNIT = "isadoraair-manual-aircheck.service"
RELEASE_FILES = {
    "deploy/releases/r0152.json",
    "deploy/updater_runtime/protected-runtime-descriptor.json",
    "deploy/updater_attestations/r0152-primary.json",
    "docs/releases/r0152.md",
    "updatecenter/tests/test_r0152_release.py",
}


def git(*arguments: str) -> bytes:
    return subprocess.run(["git", "-C", str(PROJECT_ROOT), *arguments], check=True, capture_output=True).stdout


def show(commit: str, path: str) -> bytes:
    return git("show", f"{commit}:{path}")


def introducing_commit() -> str:
    [commit] = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H", "HEAD", "--",
                   "deploy/releases/r0152.json").decode().split()
    return commit


class R0152ReleaseContractTests(SimpleTestCase):
    def setUp(self):
        self.release = introducing_commit()
        self.manifest = json.loads(show(self.release, "deploy/releases/r0152.json"))
        self.policy_before = parse_policy_dict(json.loads(show(R0151, "deploy/updater_runtime/protected-policy.json")),
                                               label="generation 15")
        self.policy_after = parse_policy_dict(
            json.loads(show(self.release, "deploy/updater_runtime/protected-policy.json")), label="generation 16")

    def test_release_commit_is_a_single_child_of_the_reviewed_engineering_commit(self):
        self.assertEqual(git("rev-parse", f"{self.release}^").decode().strip(), ENGINEERING)
        self.assertEqual(len(git("rev-list", "--parents", "-n", "1", self.release).decode().split()), 2)
        self.assertEqual(set(git("diff", "--name-only", ENGINEERING, self.release).decode().split()), RELEASE_FILES)
        subprocess.run(["git", "-C", str(PROJECT_ROOT), "merge-base", "--is-ancestor", R0151, self.release], check=True)

    def test_manifest_declares_exactly_the_reviewed_plan(self):
        manifest = self.manifest
        self.assertEqual((manifest["release_id"], manifest["previous_release_id"]), ("r0152", "r0151"))
        self.assertEqual(manifest["migrations_required"], [])
        self.assertEqual((manifest["systemd_units_changed"], manifest["systemd_units_new_required"],
                          manifest["systemd_units_new_optional"], manifest["systemd_units_removed_or_renamed"]),
                         ([UNIT], [], [], []))
        self.assertEqual(manifest["services_requiring_restart"],
                         ["isadoraair-gunicorn", "isadoraair-monitoring", "isadoraair-encoders"])
        for field in ("manual_bootstrap_required", "python_requirements_changed", "collectstatic_required",
                      "nginx_changed", "runtime_components_changed"):
            self.assertIs(manifest[field], False, field)
        self.assertEqual(manifest["apt_packages_new"], [])
        self.assertLessEqual(len(manifest["summary"]), 500)

    def test_generation_sixteen_descriptor_attestation_and_runtime_code(self):
        field = self.manifest["protected_runtime"]
        descriptor_bytes = show(self.release, field["descriptor_path"])
        descriptor = json.loads(descriptor_bytes)
        import hashlib

        self.assertEqual(hashlib.sha256(descriptor_bytes).hexdigest(), field["descriptor_sha256"])
        self.assertEqual((field["generation"], field["runtime_version"], descriptor["generation"],
                          descriptor["runtime_version"]), (16, 13, 16, 13))
        self.assertEqual((field["supported_wire_protocols"], field["manifest_protocol_version"]), ([3, 4], 5))
        self.assertEqual(field["attestations"], ["deploy/updater_attestations/r0152-primary.json"])
        attestation = json.loads(show(self.release, field["attestations"][0]))
        self.assertEqual((set(attestation), attestation["schema_version"], attestation["signer_id"]),
                         ({"schema_version", "signer_id", "signature_base64"}, 1, "primary-release"))
        # Signed-policy-only: no protected-runtime Python differs from the installed generation 15.
        changed = set(git("diff", "--name-only", R0151, self.release, "--", "deploy/updater_runtime").decode().split())
        self.assertEqual(changed, {"deploy/updater_runtime/protected-policy.json",
                                   "deploy/updater_runtime/protected-runtime-descriptor.json"})

    def test_the_signed_policy_adds_exactly_one_install_only_unit(self):
        before, after = self.policy_before.as_mapping(), self.policy_after.as_mapping()
        self.assertNotIn(UNIT, before)
        self.assertEqual(after, {**before, UNIT: "INSTALL_ONLY"})

    def test_the_unit_file_changed_without_changing_its_directives(self):
        directives = lambda data: [line for line in data.decode().splitlines() if line.strip() and not line.startswith("#")]
        before, after = show(R0151, f"deploy/{UNIT}"), show(self.release, f"deploy/{UNIT}")
        self.assertNotEqual(before, after)
        self.assertEqual(directives(before), directives(after))

    def test_the_installed_updater_plans_both_supported_paths_without_manual_blockers(self):
        repository = TrustedRepository(Path(git("rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()),
                                       "unused", "main", CommandRunner())
        known = resolve_known_managed_units(active_policy=self.policy_before)
        for installed, releases, migrations in (
                (R0150, ("r0151", "r0152"), ["aircheck.0003_manual_recording_authority",
                                              "aircheck.0004_manual_aircheck_config"]),
                (R0151, ("r0152",), [])):
            with self.subTest(installed=installed[:7]):
                plan = derive_plan(repository, self.release, installed, "r0152", known_units=known)
                self.assertEqual(plan.releases_in_plan, releases)
                self.assertEqual(list(plan.migrations_required), migrations)
                self.assertEqual(plan.systemd_units_changed, (UNIT,))
                self.assertEqual(plan.systemd_units_new_required, ())
                self.assertEqual(plan.services_requiring_restart,
                                 ("isadoraair-gunicorn", "isadoraair-monitoring", "isadoraair-encoders"))
                self.assertEqual(plan.protected_runtime.generation, 16)
                self.assertEqual(manual_blockers(plan, known_units=known), ())

    def test_the_manifest_cannot_declare_a_recorder_restart(self):
        parse_manifest(self.manifest, label="r0152.json")
        with self.assertRaises(Exception):
            parse_manifest(dict(self.manifest, services_requiring_restart=["isadoraair-manual-aircheck"]),
                           label="r0152-restart.json")
