"""Immutable r0157 release contract for the qualified roadmap 1.27 and 1.29 tree.

R is one metadata commit on the accepted implementation 277b011, whose history
starts at r0156's trusted tip (the r0156 migration-authorization companion).
Historical assertions resolve the unique commit introducing the manifest, so
later releases cannot silently redefine r0157's identity.
"""

import json
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, TestCase

from .phase_b_helpers import RUNTIME_ROOT  # noqa: F401
from isadoraair_updater import release as trusted_release
from isadoraair_updater.process import CommandRunner
from protected_bootstrap.policy import parse_policy_dict

from encoders.services import lkg
from library.services import engine_restart_safety
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT = Path(__file__).resolve().parents[2]
R0156 = "57a21a31f7b377b7d2ed5e260c1c1eea2990d8c0"
R0156_TIP = "b0ad4e30c84c727d93c42c97400c5317d29dc076"
R0155 = "8e2112aa14baa14c93616a0e9d3006b2d4731f64"
CANDIDATE = "277b011516ea5cabc615ea1ad68d03750e6751ca"
CANDIDATE_TREE = "fd7bd5757adbcd1a001937cf854461fd372fd7b7"
CANDIDATE_COMMITS = 12
MANIFEST_PATH = "deploy/releases/r0157.json"
RELEASE_FILES = {MANIFEST_PATH, "docs/releases/r0157.md", "docs/releases/r0157_installation.md",
                 "updatecenter/tests/test_r0157_release.py"}
PROTECTED_PATHS = ("deploy/updater_runtime", "deploy/updater_bootstrap", "deploy/updater_attestations")
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine", "isadoraair-encoders", "isadoraair-rbds")
NOT_RESTARTED = ("isadoraair-monitoring", "isadoraair-spoken-render-worker", "isadoraair-active-message-worker",
                 "isadoraair-manual-aircheck")
RECORDER_UNIT = "isadoraair-manual-aircheck.service"
SIBLING_FIELDS = ("apt_packages_new", "systemd_units_changed", "systemd_units_new_required",
                  "systemd_units_new_optional", "systemd_units_removed_or_renamed")


def git(*args, cwd=ROOT):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def release_commit():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST_PATH).split()
    assert len(commits) == 1, f"{MANIFEST_PATH} introduced {len(commits)} times: {commits!r}"
    return commits[0]


def repository():
    git_dir = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    return trusted_release.TrustedRepository(git_dir, "unused", "main", CommandRunner())


def known_units():
    policy = parse_policy_dict(json.loads(git("show", f"{R0156}:deploy/updater_runtime/protected-policy.json")),
                               label="generation 16")
    return policy, trusted_release.resolve_known_managed_units(active_policy=policy)


class R0157ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_commit()
        cls.raw = git("show", f"{cls.release}:{MANIFEST_PATH}") + "\n"
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.policy, cls.known_units = known_units()
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def test_release_is_one_metadata_commit_on_the_exact_qualified_tree(self):
        self.assertEqual(git("rev-list", "--parents", "-n", "1", self.release).split(), [self.release, CANDIDATE])
        self.assertEqual(git("rev-parse", f"{CANDIDATE}^{{tree}}"), CANDIDATE_TREE)
        self.assertEqual(git("merge-base", R0156_TIP, CANDIDATE), R0156_TIP)
        self.assertEqual(git("rev-list", "--parents", "-n", "1", R0156_TIP).split(), [R0156_TIP, R0156])
        self.assertEqual(git("rev-list", "--merges", f"{R0156_TIP}..{self.release}"), "")
        self.assertEqual(int(git("rev-list", "--count", f"{R0156_TIP}..{CANDIDATE}")), CANDIDATE_COMMITS)
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", CANDIDATE, self.release).splitlines()),
                         {f"A\t{path}" for path in RELEASE_FILES})

    def test_manifest_is_exact_and_application_only(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST_PATH)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0157", "r0156", 5))
        self.assertEqual(tuple(manifest.migrations_required), ())
        self.assertIsNone(manifest.migration_compatibility)
        self.assertEqual(tuple(manifest.services_requiring_restart), RESTARTS)
        self.assertEqual(RESTARTS, tuple(unit for unit in planner.RESTART_ORDER if unit in RESTARTS))
        self.assertFalse(set(NOT_RESTARTED) & set(manifest.services_requiring_restart))
        self.assertTrue(manifest.collectstatic_required)
        self.assertIsNone(manifest.protected_runtime)
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0156")
        for field in SIBLING_FIELDS:
            self.assertEqual(self.manifest[field], [], field)
        self.assertEqual((self.manifest["manual_bootstrap_required"], self.manifest["python_requirements_changed"],
                          self.manifest["requirements_sha256"], self.manifest["nginx_changed"],
                          self.manifest["runtime_components_changed"]), (False, False, None, False, False))
        self.assertLessEqual(len(self.manifest["summary"]), 500)
        previous = json.loads(git("show", f"{R0156}:deploy/releases/r0156.json"))
        self.assertEqual(list(self.manifest), list(previous))
        self.assertEqual(self.raw, json.dumps(self.manifest, indent=2) + "\n")

    def test_release_discovery_and_installed_identity(self):
        self.assertEqual(len(self.chain), 157)
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0156", R0156), ("r0157", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0157")
        self.assertIsNone(installed_release_id(CANDIDATE))
        self.assertEqual(installed_release_id(R0156), "r0156")

    def test_manifest_matches_predecessor_diff_and_adds_no_migration(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST_PATH)
        app_paths = planner.app_label_paths_for_checkout(ROOT)
        self.assertEqual(list(cross_check.cross_check_release(manifest, self.release, ROOT, app_paths, R0156)), [])
        self.assertEqual(git("diff", "--name-only", "--no-renames", R0156_TIP, self.release, "--", "*/migrations/*"), "")

    def test_protected_runtime_dependencies_units_and_ingress_are_unchanged(self):
        self.assertEqual(git("diff", "--name-only", R0156_TIP, self.release, "--", *PROTECTED_PATHS,
                             "deploy/migration_authorizations", "requirements.txt", "deploy/isadoraair.nginx",
                             "deploy/*.service", "deploy/*.timer", "deploy/*.socket",
                             "deploy/releases/r0156.json"), "")
        descriptor = json.loads(git("show", f"{self.release}:deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual(descriptor["generation"], 16)
        self.assertEqual(self.policy.as_mapping()[RECORDER_UNIT], "INSTALL_ONLY")
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.parse_manifest(dict(self.manifest, services_requiring_restart=[
                *RESTARTS, "isadoraair-manual-aircheck"]), label=MANIFEST_PATH)

    def test_encoder_renderer_format_is_7(self):
        self.assertEqual(lkg.ENCODER_CONFIG_FORMAT_VERSION, 7)
        self.assertIn("ENCODER_CONFIG_FORMAT_VERSION = 7", git("show", f"{self.release}:encoders/services/lkg.py"))
        self.assertIn("ENCODER_CONFIG_FORMAT_VERSION = 6", git("show", f"{R0156}:encoders/services/lkg.py"))

    def test_trusted_installation_plan_from_r0156(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0156, "r0157", known_units=self.known_units)
        self.assertEqual((plan.installed_release_id, plan.target_release_id, plan.target_commit,
                          plan.releases_in_plan), ("r0156", "r0157", self.release, ("r0157",)))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((), None))
        self.assertTrue(plan.collectstatic_required)
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(engine_restart_safety.plan_restarts_engine(plan))
        self.assertIsNone(plan.protected_runtime)
        self.assertIsNone(plan.protected_runtime_transition)
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.known_units), ())
        for field in (*SIBLING_FIELDS, "manual_bootstrap_required", "python_requirements_changed", "nginx_changed",
                      "runtime_components_changed"):
            self.assertFalse(getattr(plan, field), field)
        with self.assertRaisesRegex(trusted_release.ReleaseError, "installed release is older than r0157 permits"):
            trusted_release.derive_plan(self.repo, self.release, R0155, "r0157", known_units=self.known_units)


class R0157ApplicationPlannerTests(TestCase):
    def test_discovery_offers_the_validated_plan_to_an_installed_r0156_checkout(self):
        release = release_commit()
        with tempfile.TemporaryDirectory() as directory:
            origin, station = Path(directory) / "origin.git", Path(directory) / "station"
            git("clone", "--quiet", "--shared", "--bare", str(ROOT), str(origin))
            git("update-ref", "refs/heads/main", release, cwd=origin)
            git("clone", "--quiet", "--shared", "--branch", "main", str(origin), str(station))
            git("reset", "--hard", R0156, cwd=station)
            plan = planner.build_plan(station, "deploy/releases")
        self.assertEqual(plan.safety_status, planner.SafetyStatus.READY_TO_PLAN, plan.safety_detail)
        self.assertEqual((plan.installed_release_id, plan.releases_in_plan, plan.target_commit),
                         ("r0156", ("r0157",), release))
        self.assertIsNone(plan.migrations)                 # no migrations in the plan
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(engine_restart_safety.plan_restarts_engine(plan))
        self.assertTrue(plan.collectstatic_required)
        self.assertEqual(list(plan.cross_check_findings), [])
