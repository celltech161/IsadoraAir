"""Immutable r0156 release contract for the natively qualified Release D tree.

R is one metadata commit on a documentation-only commit on the accepted candidate.
C is the metadata-only migration-authorization companion, the direct child of R.
Historical assertions resolve the unique commits introducing the manifest and the
companion, so later releases cannot silently redefine r0156's identity.
"""

import dataclasses
import hashlib
import io
import json
import subprocess
import tempfile
from pathlib import Path

from django.core.management import call_command
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TestCase

from .phase_b_helpers import RUNTIME_ROOT  # noqa: F401
from isadoraair_updater import release as trusted_release
from isadoraair_updater.migration_authorization import (
    central_authorization_covers,
    validate_release_companion as runtime_validate_companion,
)
from isadoraair_updater.process import CommandRunner
from protected_bootstrap.policy import parse_policy_dict

from library.services import engine_restart_safety
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, migration_authorization, planner
from updatecenter.management.commands import updatecenter_probe as probe


ROOT = Path(__file__).resolve().parents[2]
R0155 = "8e2112aa14baa14c93616a0e9d3006b2d4731f64"
R0154 = "455178d27586e012d88378e025261db1cec951ab"
CANDIDATE = "e16d74b29eb435fefe819b8356af52b3a7ba785d"
CANDIDATE_TREE = "a98407ce94dd2cac03e5d751945a9d4374c1fd3c"
CANDIDATE_COMMITS = 14
DOCS = "00da231758b9da5964c34e881239a276cabcae90"
DOCS_FILES = {"docs/MANUAL_AIRCHECK.md", "docs/SCHEDULED_RECORDING.md"}
MANIFEST_PATH = "deploy/releases/r0156.json"
COMPANION_PATH = "deploy/migration_authorizations/r0156.json"
RELEASE_FILES = {MANIFEST_PATH, "docs/releases/r0156.md", "docs/releases/r0156_installation.md",
                 "updatecenter/tests/test_r0156_release.py"}
PROTECTED_PATHS = ("deploy/updater_runtime", "deploy/updater_bootstrap", "deploy/updater_attestations")
MIGRATIONS = ("library.0105_logitem_playback_reclaimed_at", "authz.0011_aircheck_stop_any_capability")
MIGRATION_SHA256 = {
    "library.0105_logitem_playback_reclaimed_at": "7a45d7811c247983a7117dd8eb7c1c54a9e06d40295f4edb95bebd2875ed1ab3",
    "authz.0011_aircheck_stop_any_capability": "bd93895dc6351ba086ca7f95c7f23a113f7d16e6bcd60e37e59e71d2c560153b",
}
OPERATIONS = {
    "library.0105_logitem_playback_reclaimed_at": [("AddField", "additive")],
    "authz.0011_aircheck_stop_any_capability": [("RunPython", "manual")],
}
DEPENDENCIES = {
    "library.0105_logitem_playback_reclaimed_at": ["library.0104_program_provenance"],
    "authz.0011_aircheck_stop_any_capability": ["authz.0010_remote_dj_admin_capabilities"],
}
MANUAL = [("authz.0011_aircheck_stop_any_capability", 0, "RunPython")]
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine")
RECORDER_UNIT = "isadoraair-manual-aircheck.service"


def git(*args, cwd=ROOT):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def show(commit, path):
    return subprocess.run(["git", "-C", str(ROOT), "show", f"{commit}:{path}"], check=True,
                          capture_output=True).stdout


def introducing(path):
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", path).split()
    if len(commits) > 1:
        raise AssertionError(f"{path} introduced more than once: {commits!r}")
    return commits[0] if commits else None


def release_commit():
    commit = introducing(MANIFEST_PATH)
    assert commit is not None, "r0156 has not been committed"
    return commit


def changed(base, commit, *options):
    return set(git("diff", "--name-only", "--no-renames", *options, base, commit).split())


def repository():
    git_dir = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    return trusted_release.TrustedRepository(git_dir, "unused", "main", CommandRunner())


def known_units():
    policy = parse_policy_dict(json.loads(show(R0155, "deploy/updater_runtime/protected-policy.json")),
                               label="generation 16")
    return policy, trusted_release.resolve_known_managed_units(active_policy=policy)


def exact_plan():
    return probe._serialize_exact_plan(MigrationLoader(None, ignore_no_migrations=True), list(MIGRATIONS))


def identities():
    return frozenset((ref, MIGRATION_SHA256[ref], index, operation, "manual") for ref, index, operation in MANUAL)


def trusted_tip():
    return introducing(COMPANION_PATH) or release_commit()


class R0156ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_commit()
        cls.raw = show(cls.release, MANIFEST_PATH)
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.policy, cls.known_units = known_units()
        cls.chain = trusted_release.load_chain(cls.repo, trusted_tip())

    def test_release_is_one_metadata_commit_on_a_docs_commit_on_the_exact_qualified_tree(self):
        self.assertEqual(git("rev-list", "--parents", "-n", "1", self.release).split(), [self.release, DOCS])
        self.assertEqual(git("rev-list", "--parents", "-n", "1", DOCS).split(), [DOCS, CANDIDATE])
        self.assertEqual(git("rev-parse", f"{CANDIDATE}^{{tree}}"), CANDIDATE_TREE)
        self.assertEqual(git("merge-base", R0155, CANDIDATE), R0155)
        self.assertEqual(git("rev-list", "--merges", f"{R0155}..{self.release}"), "")
        self.assertEqual(int(git("rev-list", "--count", f"{R0155}..{CANDIDATE}")), CANDIDATE_COMMITS)
        self.assertEqual(git("diff", "--name-status", "--no-renames", CANDIDATE, DOCS).splitlines(),
                         sorted(f"M\t{path}" for path in DOCS_FILES))
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", DOCS, self.release).splitlines()),
                         {f"A\t{path}" for path in RELEASE_FILES})

    def test_manifest_is_exact_and_application_only(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST_PATH)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0156", "r0155", 5))
        self.assertEqual(tuple(manifest.migrations_required), MIGRATIONS)
        self.assertEqual(manifest.migration_compatibility, "additive")
        self.assertEqual(tuple(manifest.services_requiring_restart), RESTARTS)
        self.assertEqual(RESTARTS, tuple(unit for unit in planner.RESTART_ORDER if unit in RESTARTS))
        self.assertTrue(manifest.collectstatic_required)
        self.assertIsNone(manifest.protected_runtime)
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0155")
        for field in ("apt_packages_new", "systemd_units_changed", "systemd_units_new_required",
                      "systemd_units_new_optional", "systemd_units_removed_or_renamed"):
            self.assertEqual(self.manifest[field], [], field)
        self.assertEqual((self.manifest["manual_bootstrap_required"], self.manifest["python_requirements_changed"],
                          self.manifest["requirements_sha256"], self.manifest["nginx_changed"],
                          self.manifest["runtime_components_changed"]), (False, False, None, False, False))
        self.assertLessEqual(len(self.manifest["summary"]), 500)
        self.assertEqual(self.raw, (json.dumps(self.manifest, indent=2) + "\n").encode())

    def test_release_discovery_and_installed_identity(self):
        self.assertEqual(len(self.chain), 156)
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0155", R0155), ("r0156", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0156")
        self.assertIsNone(installed_release_id(DOCS))
        self.assertIsNone(installed_release_id(CANDIDATE))

    def test_manifest_matches_predecessor_diff_and_declares_every_new_migration(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST_PATH)
        app_paths = planner.app_label_paths_for_checkout(ROOT)
        self.assertEqual(list(cross_check.cross_check_release(manifest, self.release, ROOT, app_paths, R0155)), [])
        migration_files = {path for path in changed(R0155, self.release, "--diff-filter=A") if "/migrations/" in path}
        self.assertEqual(migration_files, {ref.replace(".", "/migrations/", 1) + ".py" for ref in MIGRATIONS})
        self.assertEqual(changed(R0155, self.release, "--diff-filter=DR", "--", "*/migrations/*"), set())
        entry = self.chain[-1]
        for kept in (MIGRATIONS[:1], MIGRATIONS[1:]):
            undeclared = dataclasses.replace(entry, manifest=dataclasses.replace(
                entry.manifest, migrations_required=kept))
            with self.assertRaisesRegex(trusted_release.ReleaseError, "newly introduced migration file"):
                trusted_release._cross_check(self.repo, R0155, undeclared, chain=self.chain,
                                             known_units=self.known_units)

    def test_protected_runtime_dependencies_units_and_ingress_are_unchanged(self):
        self.assertEqual(git("diff", "--name-only", R0155, self.release, "--", *PROTECTED_PATHS,
                             "deploy/migration_authorizations", "requirements.txt", "deploy/isadoraair.nginx",
                             "deploy/*.service", "deploy/*.timer", "deploy/*.socket", "deploy/releases/r0155.json"),
                         "")
        descriptor = json.loads(show(self.release, "deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual(descriptor["generation"], 16)
        self.assertEqual(self.policy.as_mapping()[RECORDER_UNIT], "INSTALL_ONLY")
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.parse_manifest(dict(self.manifest, services_requiring_restart=[
                *RESTARTS, "isadoraair-manual-aircheck"]), label=MANIFEST_PATH)


class R0156MigrationTests(SimpleTestCase):
    def test_exact_hashes_operations_dependencies_and_one_manual_identity(self):
        plan = exact_plan()
        self.assertEqual([item["ref"] for item in plan], list(MIGRATIONS))
        for item in plan:
            ref = item["ref"]
            self.assertEqual(item["migration_file_sha256"], MIGRATION_SHA256[ref], ref)
            self.assertEqual([(op["operation"], op["classification"]) for op in item["operations"]], OPERATIONS[ref])
            self.assertEqual(item["dependencies"], DEPENDENCIES[ref], ref)
            path = ROOT / (ref.replace(".", "/migrations/", 1) + ".py")
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), MIGRATION_SHA256[ref], ref)
        self.assertEqual([(item["ref"], item["operation_index"], item["operation"])
                          for item in probe.extract_manual_operations(plan)], MANUAL)

    def test_migration_shapes(self):
        additive = (ROOT / "library/migrations/0105_logitem_playback_reclaimed_at.py").read_text()
        self.assertNotIn("RunPython", additive)
        self.assertNotIn("RunSQL", additive)
        self.assertIn("null=True", additive)
        data = (ROOT / "authz/migrations/0011_aircheck_stop_any_capability.py").read_text()
        self.assertIn("migrations.RunPython(forwards, backwards)", data)
        self.assertNotIn("RunSQL", data)
        self.assertIn('"aircheck.stop_any"', data)
        self.assertIn('"Station Administrator"', data)


class R0156CompanionTests(SimpleTestCase):
    def companion(self):
        tip = introducing(COMPANION_PATH)
        if tip is None:
            self.skipTest("C is created only after R is immutable")
        return tip

    def test_companion_is_direct_child_metadata_only_and_exact(self):
        tip, release = self.companion(), release_commit()
        self.assertEqual(git("rev-list", "--parents", "-n", "1", tip).split()[1:], [release])
        self.assertEqual(changed(release, tip), {COMPANION_PATH})
        raw = show(tip, COMPANION_PATH)
        record = migration_authorization.parse_companion(raw)
        self.assertEqual(raw, (json.dumps(record, indent=2) + "\n").encode())
        self.assertEqual((record["release_id"], record["target_commit"]), ("r0156", release))
        self.assertEqual(record["manifest_sha256"], hashlib.sha256(show(release, MANIFEST_PATH)).hexdigest())
        self.assertEqual([(item["ref"], item["operation_index"], item["operation"])
                          for item in record["authorized_manual_operations"]], MANUAL)

    def test_both_trusted_validators_accept_exactly_the_one_operation(self):
        tip, release = self.companion(), release_commit()
        expected = identities()
        django = migration_authorization.validate_release_companion(
            ROOT, tip, release_id="r0156", release_commit=release, migrations_required=list(MIGRATIONS))
        repo = repository()
        entry = {item.manifest.release_id: item for item in trusted_release.load_chain(repo, tip)}["r0156"]
        runtime = runtime_validate_companion(repo, tip, entry)
        self.assertEqual((django, runtime), (expected, expected))
        plan = exact_plan()
        station = {"plan_items": [{"ref": item["ref"], "migration_file_sha256": item["migration_file_sha256"]}
                                  for item in plan],
                   "manual_operations": probe.extract_manual_operations(plan)}
        self.assertTrue(central_authorization_covers({"r0156": expected}, **station))
        self.assertFalse(central_authorization_covers({"r0156": frozenset()}, **station))
        self.assertFalse(central_authorization_covers({}, **station))


class R0156TrustedPlanTests(SimpleTestCase):
    def test_trusted_installation_plan_from_r0155(self):
        tip, release = trusted_tip(), release_commit()
        _, units = known_units()
        repo = repository()
        plan = trusted_release.derive_plan(repo, tip, R0155, "r0156", known_units=units)
        self.assertEqual((plan.installed_release_id, plan.target_release_id, plan.target_commit,
                          plan.releases_in_plan), ("r0155", "r0156", release, ("r0156",)))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), (MIGRATIONS, "additive"))
        self.assertTrue(plan.collectstatic_required)
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(engine_restart_safety.plan_restarts_engine(plan))
        self.assertNotIn("isadoraair-manual-aircheck", plan.services_requiring_restart)
        self.assertIsNone(plan.protected_runtime)
        self.assertIsNone(plan.protected_runtime_transition)
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=units), ())
        for field in ("apt_packages_new", "systemd_units_changed", "systemd_units_new_required",
                      "systemd_units_new_optional", "systemd_units_removed_or_renamed",
                      "manual_bootstrap_required", "python_requirements_changed", "nginx_changed",
                      "runtime_components_changed"):
            self.assertFalse(getattr(plan, field), field)
        with self.assertRaisesRegex(trusted_release.ReleaseError, "installed release is older than r0156 permits"):
            trusted_release.derive_plan(repo, tip, R0154, "r0156", known_units=units)


class R0156ApplicationPlannerTests(TestCase):
    def test_discovery_offers_the_validated_plan_to_an_installed_r0155_checkout(self):
        tip, release = trusted_tip(), release_commit()
        with tempfile.TemporaryDirectory() as directory:
            origin, station = Path(directory) / "origin.git", Path(directory) / "station"
            git("clone", "--quiet", "--shared", "--bare", str(ROOT), str(origin))
            git("update-ref", "refs/heads/main", tip, cwd=origin)
            git("clone", "--quiet", "--shared", "--branch", "main", str(origin), str(station))
            git("reset", "--hard", R0155, cwd=station)
            plan = planner.build_plan(station, "deploy/releases")
        self.assertEqual(plan.safety_status, planner.SafetyStatus.READY_TO_PLAN, plan.safety_detail)
        self.assertEqual((plan.installed_release_id, plan.releases_in_plan, plan.target_commit),
                         ("r0155", ("r0156",), release))
        self.assertEqual((plan.migrations.explicitly_required, plan.migrations.compatibility), (MIGRATIONS, "additive"))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(engine_restart_safety.plan_restarts_engine(plan))
        self.assertTrue(plan.collectstatic_required)
        self.assertEqual(list(plan.cross_check_findings), [])


class R0156ManifestValidatorTests(SimpleTestCase):
    def test_validate_release_manifests_passes(self):
        out, err = io.StringIO(), io.StringIO()
        call_command("validate_release_manifests", stdout=out, stderr=err)
        self.assertNotIn("FAIL", out.getvalue() + err.getvalue())
        self.assertIn("r0155 -> r0156", out.getvalue())
