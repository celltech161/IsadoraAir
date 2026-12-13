"""Release-only assertions for the opt-in D4-P manual requirements route."""

import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase

from . import test_r0160_release as previous
from isadoraair_updater import release as trusted_release

from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.views import _execution_blockers


ROOT, git, repository = previous.ROOT, previous.git, previous.repository
R0160 = "3a6ecd2e00e1466f443b790f3ae68668af12bacb"
IMPLEMENTATION = "6695756790fe74b02ba261a8565274778e39eb07"
REMEDIATION = "e373832e565a9f950adebd5f725e28fd8de4da03"
REMEDIATION_TREE = "6c6888654535b86e2c994e40893d938a5b9b59fc"
MANIFEST = "deploy/releases/r0161.json"
DEPENDENCY_RECORD = "docs/releases/r0161_dependencies.json"
RELEASE_FILES = {
    MANIFEST, DEPENDENCY_RECORD, "docs/releases/r0161.md",
    "docs/releases/r0161_installation.md", "docs/releases/r0161_enhanced_pilot.md",
    "updatecenter/tests/test_r0161_release.py",
}
REQUIREMENTS_SHA = "2dc93f382ee43520faebd8f6d5a40d035788afc8052d28522fa4595183b6149b"
WHEEL_SHA = "27a8d92cd10f1382a67d7cf4db7ce18341b66438bdd9f691d7b0e48d104c2a9d"


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, commits
    return commits[0]


class R0161ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = json.loads(git("show", f"{cls.release}:{MANIFEST}"))
        cls.repo = repository()
        cls.units = trusted_release.resolve_known_managed_units(active_policy=previous.active_policy())
        cls.trusted = trusted_release.derive_plan(cls.repo, cls.release, R0160, "r0161", known_units=cls.units)

    def test_exact_ancestry_and_release_only_delta(self):
        self.assertEqual(git("rev-list", "--parents", "-n", "3", self.release).splitlines(), [
            f"{self.release} {REMEDIATION}", f"{REMEDIATION} {IMPLEMENTATION}", f"{IMPLEMENTATION} {R0160}",
        ])
        self.assertEqual(git("rev-parse", f"{REMEDIATION}^{{tree}}"), REMEDIATION_TREE)
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", REMEDIATION, self.release).splitlines()),
                         {f"A\t{path}" for path in RELEASE_FILES})
        self.assertEqual(installed_release_id(R0160), "r0160")
        self.assertIsNone(installed_release_id(REMEDIATION))
        self.assertEqual(installed_release_id(self.release), "r0161")

    def test_release_chain_and_preserved_protected_assets(self):
        chain = trusted_release.load_chain(self.repo, self.release)
        self.assertEqual([entry.manifest.release_id for entry in chain],
                         [f"r{number:04d}" for number in range(1, 162)])
        self.assertEqual([entry.commit for entry in chain[-2:]], [R0160, self.release])
        self.assertEqual(git("diff", "--name-only", R0160, self.release, "--",
                             "deploy/updater_runtime", "deploy/updater_bootstrap", "deploy/updater_attestations",
                             "deploy/migration_authorizations", "deploy/*.service", "deploy/*.timer",
                             "deploy/*.socket", "deploy/isadoraair.nginx", "encoders/services/lkg.py",
                             ":(glob)**/static/**", ":(glob)**/migrations/**"), "")
        descriptor = json.loads(git("show", f"{self.release}:deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))

    def test_requirements_manifest_and_operator_wheel_record(self):
        manifest = application_manifest.validate_manifest_dict(self.raw, source_label=MANIFEST)
        self.assertTrue(manifest.python_requirements_changed)
        self.assertEqual(manifest.requirements_sha256, REQUIREMENTS_SHA)
        self.assertEqual(hashlib.sha256((git("show", f"{self.release}:requirements.txt") + "\n").encode()).hexdigest(),
                         REQUIREMENTS_SHA)
        dependency = json.loads(git("show", f"{self.release}:{DEPENDENCY_RECORD}"))
        self.assertEqual(dependency["accepted_remediation_commit"], REMEDIATION)
        self.assertEqual(dependency["accepted_remediation_tree"], REMEDIATION_TREE)
        self.assertEqual(dependency["requirements_sha256"], REQUIREMENTS_SHA)
        self.assertEqual(dependency["distribution"]["sha256"], WHEEL_SHA)
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0160,
        )), [])

    def test_trusted_plan_requires_manual_requirements_handling(self):
        self.assertEqual(self.trusted.releases_in_plan, ("r0161",))
        self.assertEqual(self.trusted.target_commit, self.release)
        self.assertEqual(self.trusted.services_requiring_restart, ("isadoraair-gunicorn",))
        self.assertEqual(self.trusted.migrations_required, ())
        self.assertFalse(self.trusted.collectstatic_required)
        self.assertIsNone(self.trusted.protected_runtime)
        self.assertIsNone(self.trusted.protected_runtime_transition)
        self.assertEqual(trusted_release.manual_blockers(self.trusted, known_units=self.units),
                         ("PYTHON_REQUIREMENTS_MANUAL",))


class R0161ApplicationPlanTests(TestCase):
    def test_real_application_plan_keeps_install_control_blocked(self):
        release = release_identity()
        with TemporaryDirectory() as folder:
            checkout = Path(folder) / "station"
            subprocess.run(["git", "clone", "--shared", "--no-checkout", "--quiet", str(ROOT), str(checkout)],
                           check=True)
            subprocess.run(["git", "-C", str(checkout), "switch", "-C", "main", R0160, "--quiet"], check=True)
            subprocess.run(["git", "-C", str(checkout), "update-ref", "refs/remotes/origin/main", release],
                           check=True)
            plan = planner.build_plan(checkout)
            request = SimpleNamespace(user=SimpleNamespace(is_superuser=True))
            self.assertEqual(plan.safety_status, planner.SafetyStatus.READY_TO_PLAN, plan.safety_detail)
            self.assertEqual((plan.installed_commit, plan.target_commit), (R0160, release))
            self.assertEqual(_execution_blockers(request, plan, {"ready": True}, None),
                             ["Python requirements changes require manual handling."])
            trusted = trusted_release.derive_plan(repository(), release, R0160, "r0161",
                                                  known_units=trusted_release.resolve_known_managed_units(
                                                      active_policy=previous.active_policy()))
            self.assertEqual(plan.fingerprint, trusted.fingerprint)
