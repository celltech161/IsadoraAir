"""Immutable r0155 release contract for the natively qualified Release B tree."""

import dataclasses
import json
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, TestCase

from .phase_b_helpers import RUNTIME_ROOT  # noqa: F401
from isadoraair_updater import release as trusted_release
from isadoraair_updater.process import CommandRunner
from protected_bootstrap.policy import parse_policy_dict

from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT = Path(__file__).resolve().parents[2]
R0154 = "455178d27586e012d88378e025261db1cec951ab"
CANDIDATE = "c15dc9a4ef5f99ce9fde9b7587deb58fff45704d"
CANDIDATE_TREE = "8821a77b595b36257e709595e1b706e386751e78"
MANIFEST_PATH = "deploy/releases/r0155.json"
RELEASE_FILES = {MANIFEST_PATH, "docs/releases/r0155.md", "updatecenter/tests/test_r0155_release.py"}
PROTECTED_PATHS = ("deploy/updater_runtime", "deploy/updater_bootstrap", "deploy/updater_attestations")
MIGRATIONS = ("hardware.0013_audiopipeline_supported_sample_rates", "library.0104_program_provenance",
              "aircheck.0006_scheduled_recording")
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine")
RECORDER_UNIT = "isadoraair-manual-aircheck.service"


def git(*args, cwd=ROOT):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def release_commit():
    [commit] = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                   "HEAD", "--", MANIFEST_PATH).splitlines()
    return commit


class R0155ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_commit()
        cls.manifest = json.loads(git("show", f"{cls.release}:{MANIFEST_PATH}"))
        git_dir = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        cls.repo = trusted_release.TrustedRepository(git_dir, "unused", "main", CommandRunner())
        cls.policy = parse_policy_dict(json.loads(git("show", f"{R0154}:deploy/updater_runtime/protected-policy.json")),
                                       label="generation 16")
        cls.known_units = trusted_release.resolve_known_managed_units(active_policy=cls.policy)
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def test_release_is_one_metadata_commit_after_the_exact_qualified_tree(self):
        self.assertEqual(git("rev-list", "--parents", "-n", "1", self.release).split(), [self.release, CANDIDATE])
        self.assertEqual(git("rev-parse", f"{CANDIDATE}^{{tree}}"), CANDIDATE_TREE)
        self.assertEqual(git("merge-base", R0154, CANDIDATE), R0154)
        self.assertEqual(git("rev-list", "--merges", f"{R0154}..{self.release}"), "")
        self.assertEqual(int(git("rev-list", "--count", f"{R0154}..{CANDIDATE}")), 25)
        modified = git("diff", "--name-status", "--no-renames", CANDIDATE, self.release).splitlines()
        self.assertEqual(set(modified), {f"A\t{path}" for path in RELEASE_FILES})

    def test_release_discovery_and_installed_identity(self):
        final = self.chain[-2:]
        self.assertEqual(len(self.chain), 155)
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in final],
                         [("r0154", R0154), ("r0155", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0155")
        self.assertIsNone(installed_release_id(CANDIDATE))

    def test_manifest_matches_predecessor_diff_and_declares_every_new_migration(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST_PATH)
        app_paths = planner.app_label_paths_for_checkout(ROOT)
        self.assertEqual(list(cross_check.cross_check_release(manifest, self.release, ROOT, app_paths, R0154)), [])
        migration_files = {path for path in git("diff", "--name-only", "--diff-filter=A", R0154, self.release).splitlines()
                           if "/migrations/" in path}
        self.assertEqual(migration_files, {ref.replace(".", "/migrations/", 1) + ".py" for ref in MIGRATIONS})
        entry = self.chain[-1]
        undeclared = dataclasses.replace(entry, manifest=dataclasses.replace(
            entry.manifest, migrations_required=entry.manifest.migrations_required[:-1]))
        with self.assertRaisesRegex(trusted_release.ReleaseError, "newly introduced migration file"):
            trusted_release._cross_check(self.repo, R0154, undeclared, chain=self.chain, known_units=self.known_units)

    def test_protected_runtime_stays_on_generation_16_and_recorder_is_install_only(self):
        self.assertEqual(git("diff", "--name-only", R0154, self.release, "--",
                             *PROTECTED_PATHS, f"deploy/{RECORDER_UNIT}"), "")
        descriptor = json.loads(git("show", f"{self.release}:deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual(descriptor["generation"], 16)
        self.assertEqual(self.policy.as_mapping()[RECORDER_UNIT], "INSTALL_ONLY")
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.parse_manifest(dict(self.manifest, services_requiring_restart=["isadoraair-manual-aircheck"]),
                                           label=MANIFEST_PATH)

    def test_trusted_installation_plan_from_r0154(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0154, "r0155", known_units=self.known_units)
        self.assertEqual((plan.installed_release_id, plan.target_release_id, plan.releases_in_plan),
                         ("r0154", "r0155", ("r0155",)))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), (MIGRATIONS, "additive"))
        self.assertTrue(plan.collectstatic_required)
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertIsNone(plan.protected_runtime)
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.known_units), ())
        for field in ("apt_packages_new", "systemd_units_changed", "systemd_units_new_required",
                      "systemd_units_new_optional", "systemd_units_removed_or_renamed",
                      "manual_bootstrap_required", "python_requirements_changed", "nginx_changed",
                      "runtime_components_changed"):
            self.assertFalse(getattr(plan, field), field)
        with self.assertRaisesRegex(trusted_release.ReleaseError, "installed release is older than r0155 permits"):
            trusted_release.derive_plan(self.repo, self.release, self.chain[-3].commit, "r0155",
                                        known_units=self.known_units)


class R0155ApplicationPlannerTests(TestCase):
    def test_discovery_offers_the_validated_plan_to_an_installed_r0154_checkout(self):
        release = release_commit()
        with tempfile.TemporaryDirectory() as directory:
            origin, station = Path(directory) / "origin.git", Path(directory) / "station"
            git("clone", "--quiet", "--shared", "--bare", str(ROOT), str(origin))
            git("update-ref", "refs/heads/main", release, cwd=origin)
            git("clone", "--quiet", "--shared", "--branch", "main", str(origin), str(station))
            git("reset", "--hard", R0154, cwd=station)
            plan = planner.build_plan(station, "deploy/releases")
        self.assertEqual(plan.safety_status, planner.SafetyStatus.READY_TO_PLAN, plan.safety_detail)
        self.assertEqual((plan.installed_release_id, plan.releases_in_plan, plan.target_commit),
                         ("r0154", ("r0155",), release))
        self.assertEqual((plan.migrations.explicitly_required, plan.migrations.compatibility), (MIGRATIONS, "additive"))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan.collectstatic_required)
        self.assertEqual(list(plan.cross_check_findings), [])
