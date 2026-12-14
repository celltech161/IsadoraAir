"""Release-only assertions for the manual, destructive r0162 transition."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase

from . import test_r0160_release as previous
from .test_r0161_release import release_identity as previous_release_identity
from isadoraair_updater import release as trusted_release

from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.views import _execution_blockers


ROOT, git, repository = previous.ROOT, previous.git, previous.repository
R0161 = "e8c08ea810718ebb6d054546e8d078b244713855"
R0160 = "3a6ecd2e00e1466f443b790f3ae68668af12bacb"
IMPLEMENTATION = "f538adfddda4645b0fe68f7a2b299cabd961f0d5"
IMPLEMENTATION_TREE = "e236e1135d79f7913a3447fd850245da1419632d"
MANIFEST = "deploy/releases/r0162.json"
MIGRATION = "library.0107_remove_track_file_hash"
RELEASE_FILES = {
    MANIFEST, "docs/releases/r0162.md", "docs/releases/r0162_installation.md",
    "docs/releases/r0162_preflight.sql", "updatecenter/tests/test_r0162_release.py",
}


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, commits
    return commits[0]


def known_units():
    return trusted_release.resolve_known_managed_units(active_policy=previous.active_policy())


class R0162ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = json.loads(git("show", f"{cls.release}:{MANIFEST}"))
        cls.repo = repository()
        cls.units = known_units()
        cls.trusted = trusted_release.derive_plan(cls.repo, cls.release, R0161, "r0162", known_units=cls.units)

    def test_accepted_implementation_is_preserved_and_the_release_commit_is_release_only(self):
        self.assertEqual(git("rev-list", "--parents", "-n", "2", self.release).splitlines(),
                         [f"{self.release} {IMPLEMENTATION}", f"{IMPLEMENTATION} {R0161}"])
        self.assertEqual(git("rev-parse", f"{IMPLEMENTATION}^{{tree}}"), IMPLEMENTATION_TREE)
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", IMPLEMENTATION, self.release).splitlines()),
                         {f"A\t{path}" for path in RELEASE_FILES})
        self.assertEqual(previous_release_identity(), R0161)
        self.assertEqual(installed_release_id(R0161), "r0161")
        self.assertIsNone(installed_release_id(IMPLEMENTATION))
        self.assertEqual(installed_release_id(self.release), "r0162")

    def test_release_chain_and_protected_assets_are_unchanged(self):
        chain = trusted_release.load_chain(self.repo, self.release)
        self.assertEqual([entry.manifest.release_id for entry in chain],
                         [f"r{number:04d}" for number in range(1, 163)])
        self.assertEqual([entry.commit for entry in chain[-2:]], [R0161, self.release])
        self.assertEqual(git("diff", "--name-only", R0161, self.release, "--",
                             "deploy/updater_runtime", "deploy/updater_bootstrap", "deploy/updater_attestations",
                             "deploy/migration_authorizations", "deploy/*.service", "deploy/*.timer",
                             "deploy/*.socket", "deploy/isadoraair.nginx", "requirements.txt",
                             ":(glob)**/static/**"), "")
        self.assertEqual(git("diff", "--name-status", R0161, self.release, "--", ":(glob)**/migrations/**"),
                         "A\tlibrary/migrations/0107_remove_track_file_hash.py")

    def test_manifest_declares_the_destructive_migration_and_matches_the_source(self):
        manifest = application_manifest.validate_manifest_dict(self.raw, source_label=MANIFEST)
        self.assertEqual(manifest.migrations_required, (MIGRATION,))
        self.assertEqual(manifest.migration_compatibility, "destructive")
        self.assertEqual((manifest.previous_release_id, manifest.minimum_supported_release_id), ("r0161", "r0161"))
        self.assertIsNone(manifest.protected_runtime)
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0161,
        )), [])

    def test_protected_updater_refuses_it(self):
        self.assertEqual(self.trusted.releases_in_plan, ("r0162",))
        self.assertEqual(self.trusted.target_commit, self.release)
        self.assertEqual(self.trusted.migrations_required, (MIGRATION,))
        self.assertEqual(self.trusted.migration_compatibility, "destructive")
        self.assertFalse(self.trusted.collectstatic_required)
        self.assertIsNone(self.trusted.protected_runtime_transition)
        self.assertEqual(trusted_release.manual_blockers(self.trusted, known_units=self.units),
                         ("DESTRUCTIVE_MIGRATION_MANUAL",))


class R0162ApplicationPlanTests(TestCase):
    def plan_from(self, installed, target, folder):
        checkout = Path(folder) / "station"
        subprocess.run(["git", "clone", "--shared", "--no-checkout", "--quiet", str(ROOT), str(checkout)], check=True)
        subprocess.run(["git", "-C", str(checkout), "switch", "-C", "main", installed, "--quiet"], check=True)
        subprocess.run(["git", "-C", str(checkout), "update-ref", "refs/remotes/origin/main", target], check=True)
        return planner.build_plan(checkout)

    def test_application_plan_from_r0161_keeps_install_blocked(self):
        release = release_identity()
        with TemporaryDirectory() as folder:
            plan = self.plan_from(R0161, release, folder)
            self.assertEqual(plan.safety_status, planner.SafetyStatus.MIGRATION_MANUAL_GATE_REQUIRED,
                             plan.safety_detail)
            self.assertEqual((plan.installed_commit, plan.target_commit), (R0161, release))
            request = SimpleNamespace(user=SimpleNamespace(is_superuser=True))
            self.assertTrue(_execution_blockers(request, plan, {"ready": True}, None))

    def test_a_station_older_than_r0161_is_told_its_baseline_is_too_old(self):
        with TemporaryDirectory() as folder:
            plan = self.plan_from(R0160, release_identity(), folder)
            self.assertEqual(plan.safety_status, planner.SafetyStatus.INSTALLED_RELEASE_TOO_OLD, plan.safety_detail)
