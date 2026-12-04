"""r0154 immutable release contract: Aircheck recorder foundation and maximum duration (roadmap 2.1-B, Release A).

The release-introducing commit R is a single child of the accepted engineering tip and adds only the manifest, the
release notes and this test. Everything executable is in the accepted ancestry above r0153, so every claim here is
provable from the published history alone.

r0154 declares one additive migration, collects static files and restarts Gunicorn only. The recorder unit stays
install-only (an OS operator stops it before the update and starts it afterwards), protected runtime generation 16 is
unchanged, and every starting release other than r0153 is refused.
"""
from __future__ import annotations

import dataclasses
import json
import subprocess
import tempfile
from pathlib import Path

from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TestCase, TransactionTestCase

from .phase_b_helpers import RUNTIME_ROOT  # noqa: F401  (protected runtime on sys.path)
from isadoraair_updater import release as trusted_release
from isadoraair_updater.process import CommandRunner
from isadoraair_updater.release import (
    ReleaseError, TrustedRepository, derive_plan, load_chain, manual_blockers, parse_manifest,
    resolve_known_managed_units,
)
from protected_bootstrap.policy import parse_policy_dict

from updatecenter import cross_check, manifest as manifest_mod, planner
from updatecenter.management.commands import updatecenter_probe

PROJECT_ROOT = Path(__file__).resolve().parents[2]
R0151 = "44a23fd5d1d78e6b11ed8a9047ee7508885f9833"
R0152 = "2100a461333bfc12b14d983c1aff0ec5df9b813e"
R0153 = "5cd740a783c74ff726b1c691cb8b534fc88cd2c6"
#: (commit, tree) in first-parent order on r0153: the published README correction, then the accepted commits.
ACCEPTED_CHAIN = (
    ("6f3e4d5fadb7905dacb958d83cd40fe3e95ff0df", "86a531307a0795a94b57858708e1f7d57e25e056"),
    ("c98220317d058ec6abe5932fd6b05edad11295c0", "2940fb94c8cbf990c4db764305f1ed09e91ce19c"),
    ("36e085e715585431f0caee08cec7d106b665ef07", "8de577c942e9bfdebb33973eac4fcc90e9d18c82"),
    ("0d0dc5376729d678216e89fb7cf7e6663a27a961", "56121b4e71080bb1bf31dffd7a1a6184192a6e89"),
    ("9a65142f9948b5102c3caac3958a6acf20440608", "e5e82fd1e1cdafc9d0030764e872ae1f9e8cd2e4"),
    ("ac6c1e1eb891905c0160f66fcf7dd68b2630ef2a", "443a4be61a959707e922f34c898c8d377b92702d"),
)
CANONICAL_BASE = ACCEPTED_CHAIN[0][0]
FOUNDATION = ACCEPTED_CHAIN[1][0]
CANDIDATE, CANDIDATE_TREE = ACCEPTED_CHAIN[-1]
MIGRATION = "aircheck.0005_manualaircheckconfig_max_duration_minutes"
MIGRATION_PATH = "aircheck/migrations/0005_manualaircheckconfig_max_duration_minutes.py"
MANIFEST_PATH = "deploy/releases/r0154.json"
RELEASE_FILES = {MANIFEST_PATH, "docs/releases/r0154.md", "updatecenter/tests/test_r0154_release.py"}
RECORDER_UNIT = "isadoraair-manual-aircheck.service"
RESTARTS = ("isadoraair-gunicorn",)
PROTECTED_PATHS = ("deploy/updater_runtime", "deploy/updater_bootstrap", "deploy/updater_attestations")
#: Every non-test Python or static file changed since r0153.
ISOLATION_FILES = {"isadoraair/test_isolation.py", "production/management/commands/test_isolation_preflight.py"}


def git(*arguments: str, cwd: Path = PROJECT_ROOT) -> bytes:
    return subprocess.run(["git", "-C", str(cwd), *arguments], check=True, capture_output=True).stdout


def lines(*arguments: str) -> list[str]:
    return git(*arguments).decode().split()


def show(commit: str, path: str) -> bytes:
    return git("show", f"{commit}:{path}")


def release_commit() -> str:
    """The one commit that added the manifest. Fails closed: an uncommitted manifest is not a release."""
    commits = lines("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H", "HEAD", "--",
                    MANIFEST_PATH)
    if len(commits) != 1:
        raise AssertionError(f"r0154 manifest must be introduced exactly once, found {commits!r}")
    return commits[0]


def trusted_repository(git_dir: Path | None = None) -> TrustedRepository:
    git_dir = git_dir or Path(git("rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip())
    return TrustedRepository(git_dir, "unused", "main", CommandRunner())


def policy():
    return parse_policy_dict(json.loads(show(R0153, "deploy/updater_runtime/protected-policy.json")),
                             label="generation 16")


def known_units():
    return resolve_known_managed_units(active_policy=policy())


class R0154ReleaseContractTests(SimpleTestCase):
    def setUp(self):
        self.release = release_commit()
        self.manifest = json.loads(show(self.release, MANIFEST_PATH))

    def test_release_commit_is_a_single_child_of_the_accepted_candidate(self):
        self.assertEqual(lines("rev-list", "--parents", "-n", "1", self.release), [self.release, CANDIDATE])
        self.assertEqual(set(lines("diff", "--name-only", "--no-renames", CANDIDATE, self.release)), RELEASE_FILES)
        self.assertEqual(lines("rev-parse", f"{CANDIDATE}^{{tree}}"), [CANDIDATE_TREE])
        self.assertEqual(lines("log", "--format=%H", f"{self.release}", "-1", "--", MANIFEST_PATH), [self.release])

    def test_accepted_ancestry_is_exact_linear_and_unrewritten_above_r0153(self):
        self.assertEqual(lines("rev-list", "--reverse", f"{R0153}..{CANDIDATE}"), [c for c, _ in ACCEPTED_CHAIN])
        self.assertEqual(lines("rev-list", "--merges", f"{R0153}..{self.release}"), [])
        parent = R0153
        for commit, tree in ACCEPTED_CHAIN:
            self.assertEqual(lines("rev-parse", f"{commit}^"), [parent], commit)
            self.assertEqual(lines("rev-parse", f"{commit}^{{tree}}"), [tree], commit)
            parent = commit
        self.assertEqual(lines("diff", "--name-only", R0153, CANONICAL_BASE), ["README.md"])

    def test_product_changes_are_confined_to_aircheck_and_test_isolation(self):
        changed = lines("diff", "--name-only", "--no-renames", R0153, self.release)
        product = {path for path in changed
                   if not path.startswith(("docs/", "deploy/releases/")) and "/tests/" not in path
                   and path != "README.md"}
        self.assertEqual({path for path in product if not path.startswith("aircheck/")}, ISOLATION_FILES)
        # The source-admission modules the encoder manager executes are byte-identical.
        for path in ("aircheck/manual/alsa.py", "aircheck/manual/source.py", "encoders/services/source_admission.py"):
            self.assertEqual(show(R0153, path), show(self.release, path), path)

    def test_manifest_declares_exactly_the_reviewed_plan(self):
        manifest = self.manifest
        self.assertEqual((manifest["release_id"], manifest["previous_release_id"]), ("r0154", "r0153"))
        self.assertEqual(manifest["minimum_updater_protocol_version"], 5)
        self.assertEqual(manifest["minimum_supported_release_id"], "r0153")
        self.assertEqual(manifest["migrations_required"], [MIGRATION])
        self.assertEqual(manifest["migration_compatibility"], "additive")
        self.assertEqual((manifest["systemd_units_changed"], manifest["systemd_units_new_required"],
                          manifest["systemd_units_new_optional"], manifest["systemd_units_removed_or_renamed"]),
                         ([], [], [], []))
        self.assertEqual(manifest["services_requiring_restart"], list(RESTARTS))
        self.assertIs(manifest["collectstatic_required"], True)
        for field in ("manual_bootstrap_required", "python_requirements_changed", "nginx_changed",
                      "runtime_components_changed"):
            self.assertIs(manifest[field], False, field)
        self.assertEqual(manifest["apt_packages_new"], [])
        self.assertIsNone(manifest["protected_runtime"])
        self.assertLessEqual(len(manifest["summary"]), 500)
        for phrase in ("does not restart the recorder", "stop isadoraair-manual-aircheck", "start it afterwards",
                       "No automated program recording", "r0153 only"):
            self.assertIn(phrase, manifest["summary"])
        parse_manifest(manifest, label="r0154.json")

    def test_release_notes_keep_the_operator_facing_statements(self):
        notes = " ".join(show(self.release, "docs/releases/r0154.md").decode().split())
        for phrase in (
            "The update does not restart the recorder.", "240 minutes", "120 seconds",
            "There is **no automated program recording**", "Capturing the whole intended program comes before",
            "Severely slow staging storage loses audio", "not reproduced on r0153 itself",
            "Startup before clock synchronization", "Admin-disable evidence race", "Manual Start on slow staging",
            "Station placement is not calibrated", "did not repeat every fault scenario", "r0153 only", R0153,
            "sudo systemctl stop isadoraair-manual-aircheck.service",
            "sudo systemctl start isadoraair-manual-aircheck.service",
        ):
            self.assertIn(phrase, notes)

    def test_migration_is_the_unchanged_accepted_one_and_the_only_new_migration(self):
        added = [path for path in lines("diff", "--name-only", "--no-renames", "--diff-filter=AMD", R0153,
                                        self.release) if "/migrations/" in path]
        self.assertEqual(added, [MIGRATION_PATH])
        for commit in (CANDIDATE, self.release):
            self.assertEqual(show(FOUNDATION, MIGRATION_PATH), show(commit, MIGRATION_PATH))
        self.assertEqual((PROJECT_ROOT / MIGRATION_PATH).read_bytes(), show(FOUNDATION, MIGRATION_PATH))

    def test_updater_classifier_proves_the_migration_additive(self):
        loader = MigrationLoader(None)
        app, name = MIGRATION.split(".")
        # The release's leaf must stay on the app's single linear chain; later releases extend it.
        (leaf,) = loader.graph.leaf_nodes(app)
        self.assertIn((app, name), loader.graph.forwards_plan(leaf))
        migration = loader.get_migration(app, name)
        [operation] = migration.operations
        classified = updatecenter_probe._classify_migration_operation(migration, operation)
        self.assertEqual((classified["operation"], classified["classification"], classified["detail"]),
                         ("AddField", "additive", "non-null field with explicit simple literal default"))

    def test_protected_runtime_units_and_environment_are_unchanged(self):
        for path in PROTECTED_PATHS:
            self.assertEqual(lines("diff", "--name-only", R0153, self.release, "--", path), [], path)
        descriptor = json.loads(show(self.release, "deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["runtime_version"]), (16, 13))
        for path in ("isadoraair/runtime_components.json", "deploy/isadoraair.nginx", "requirements.txt",
                     f"deploy/{RECORDER_UNIT}"):
            self.assertEqual(show(R0153, path), show(self.release, path), path)
        self.assertEqual([path for path in lines("diff", "--name-only", R0153, self.release, "--", "deploy")],
                         [MANIFEST_PATH])
        self.assertEqual(policy().as_mapping()[RECORDER_UNIT], "INSTALL_ONLY")

    def test_manifest_claims_match_the_release_diff(self):
        manifest = manifest_mod.validate_manifest_dict(self.manifest, source_label="r0154.json")
        app_paths = planner.app_label_paths_for_checkout(PROJECT_ROOT)
        self.assertEqual(list(cross_check.cross_check_release(manifest, self.release, PROJECT_ROOT, app_paths, R0153)),
                         [])
        absent = manifest_mod.validate_manifest_dict(
            {**self.manifest, "migrations_required": [MIGRATION, "aircheck.0006_does_not_exist"]},
            source_label="r0154.json")
        self.assertTrue(list(cross_check.cross_check_release(absent, self.release, PROJECT_ROOT, app_paths, R0153)))

    def test_the_trusted_executor_rejects_an_undeclared_migration(self):
        repository = trusted_repository()
        chain = load_chain(repository, self.release)
        entry = chain[-1]
        undeclared = dataclasses.replace(
            entry, manifest=dataclasses.replace(entry.manifest, migrations_required=(), migration_compatibility=None))
        with self.assertRaisesRegex(ReleaseError, "newly introduced migration file"):
            trusted_release._cross_check(repository, R0153, undeclared, chain=chain, known_units=known_units())
        trusted_release._cross_check(repository, R0153, entry, chain=chain, known_units=known_units())

    def test_the_chain_through_r0154_is_valid_and_r0154_is_unique(self):
        chain = load_chain(trusted_repository(), self.release)
        self.assertEqual([entry.manifest.release_id for entry in chain[-2:]], ["r0153", "r0154"])
        self.assertEqual((chain[-2].commit, chain[-1].commit), (R0153, self.release))
        self.assertEqual(
            [path for path in lines("diff", "--name-only", "--no-renames", R0153, self.release, "--",
                                    "deploy/releases")], [MANIFEST_PATH])

    def test_exact_r0153_plans_r0154_without_manual_blockers(self):
        known = known_units()
        plan = derive_plan(trusted_repository(), self.release, R0153, "r0154", known_units=known)
        self.assertEqual((plan.installed_release_id, plan.target_release_id, plan.releases_in_plan),
                         ("r0153", "r0154", ("r0154",)))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertEqual((plan.systemd_units_changed, plan.systemd_units_new_required,
                          plan.systemd_units_new_optional, plan.systemd_units_removed_or_renamed), ((), (), (), ()))
        self.assertIs(plan.collectstatic_required, True)
        for field in ("python_requirements_changed", "nginx_changed", "runtime_components_changed",
                      "manual_bootstrap_required"):
            self.assertIs(getattr(plan, field), False, field)
        self.assertIsNone(plan.protected_runtime)
        self.assertEqual(manual_blockers(plan, known_units=known), ())

    def test_every_older_starting_release_is_refused_by_the_trusted_planner(self):
        repository, known = trusted_repository(), known_units()
        # The planner reports the first release in the aggregate whose floor the installed release is below.
        for installed, refusing in ((R0152, "r0154"), (R0151, "r0153")):
            with self.subTest(installed=installed[:7]):
                with self.assertRaisesRegex(ReleaseError, f"installed release is older than {refusing} permits"):
                    derive_plan(repository, self.release, installed, "r0154", known_units=known)

    def test_the_manifest_cannot_declare_a_recorder_restart(self):
        with self.assertRaises(Exception):
            parse_manifest(dict(self.manifest, services_requiring_restart=["isadoraair-manual-aircheck"]),
                           label="r0154-restart.json")


class R0154ApplicationPlannerTests(TestCase):
    def test_a_clean_r0153_station_is_offered_exactly_this_plan(self):
        release = release_commit()
        with tempfile.TemporaryDirectory() as directory:
            origin, station = Path(directory) / "origin.git", Path(directory) / "station"
            subprocess.run(["git", "clone", "--quiet", "--shared", "--bare", str(PROJECT_ROOT), str(origin)],
                           check=True, capture_output=True)
            git("update-ref", "refs/heads/main", release, cwd=origin)
            subprocess.run(["git", "clone", "--quiet", "--shared", "--no-checkout", str(origin), str(station)],
                           check=True, capture_output=True)
            git("checkout", "-q", "-f", "-B", "main", R0153, cwd=station)
            git("branch", "-q", "--set-upstream-to=origin/main", "main", cwd=station)
            git("clean", "-q", "-fdx", cwd=station)
            application = planner.build_plan(station, "deploy/releases")
        self.assertEqual(application.safety_status, planner.SafetyStatus.READY_TO_PLAN, application.safety_detail)
        self.assertEqual((application.installed_release_id, application.releases_in_plan, application.target_commit),
                         ("r0153", ("r0154",), release))
        self.assertEqual((application.migrations.explicitly_required, application.migrations.compatibility),
                         ((MIGRATION,), "additive"))
        self.assertEqual(application.services_requiring_restart, RESTARTS)
        self.assertIs(application.collectstatic_required, True)
        self.assertEqual(list(application.cross_check_findings), [])


class R0154MigrationRehearsalTests(TransactionTestCase):
    """The r0153 configuration row through the real migration, in the disposable test database."""

    BEFORE = [("aircheck", "0004_manual_aircheck_config")]
    AFTER = [("aircheck", "0005_manualaircheckconfig_max_duration_minutes")]

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate(target)
        return MigrationExecutor(connection).loader.project_state(target).apps.get_model("aircheck",
                                                                                         "ManualAircheckConfig")

    def tearDown(self):
        self.migrate(self.AFTER)

    def test_existing_configuration_is_preserved_and_gets_the_default_limit(self):
        Old = self.migrate(self.BEFORE)
        Old.objects.all().delete()
        row = Old.objects.create(enabled=True, preset="mp3-320", pre_roll=7, post_roll=9,
                                 staging_directory="/synthetic/staging", destination="/synthetic/destination",
                                 register_library=True)
        kept = ("enabled", "preset", "pre_roll", "post_roll", "staging_directory", "destination", "register_library")
        before = Old.objects.values(*kept).get(pk=row.pk)
        New = self.migrate(self.AFTER)
        self.assertEqual(New.objects.values(*kept).get(pk=row.pk), before)
        self.assertEqual(New.objects.get(pk=row.pk).max_duration_minutes, 240)
        # Old application code against the new schema: reads and updates, but cannot create a row.
        self.assertEqual(Old.objects.filter(pk=row.pk).update(pre_roll=3), 1)
        self.assertEqual(New.objects.get(pk=row.pk).max_duration_minutes, 240)
        Old.objects.all().delete()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Old.objects.create(enabled=False)
