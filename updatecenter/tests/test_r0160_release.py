"""Immutable r0160 release contract."""

import json

from django.test import SimpleTestCase

from . import test_r0159_release as previous
from isadoraair_updater import release as trusted_release
from protected_bootstrap.policy import parse_policy_dict

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT, git, repository = previous.ROOT, previous.git, previous.repository
R0159 = "e38445eab716416e1411fc015f86be681104d9ce"
R0159_TREE = "0aa554778a7843525c0231847d25502c68d65d02"
REVIEWED = "7eecd0688d977573b6359bf650068bd687c1c0cf"
REVIEWED_TREE = "1b9778ba57f0fa5a5ecf0729f2e33cff898b9511"
IMPLEMENTATION = "185a9547745f3761feaea741a961a86e21ed868a"
IMPLEMENTATION_TREE = "298354d69a2ea6f03dc3a1d3093d9d5dd910d689"
MANIFEST = "deploy/releases/r0160.json"
RELEASE_FILES = {
    MANIFEST, "docs/releases/r0160.md", "docs/releases/r0160_installation.md",
    "updatecenter/tests/test_r0160_release.py",
}
CORRECTION_FILES = {"rbds/admin.py", "rbds/tests.py"}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine", "isadoraair-rbds")
RECORDER = "isadoraair-manual-aircheck.service"
RUNTIME_POLICY = "deploy/updater_runtime/protected-policy.json"
EMPTY_FIELDS = (
    "apt_packages_new", "systemd_units_changed", "systemd_units_new_required",
    "systemd_units_new_optional", "systemd_units_removed_or_renamed",
)
FALSE_FIELDS = (
    "manual_bootstrap_required", "python_requirements_changed", "collectstatic_required",
    "nginx_changed", "runtime_components_changed",
)


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


def active_policy():
    return parse_policy_dict(json.loads(git("show", f"{R0159}:{RUNTIME_POLICY}")), label="generation 16")


class R0160ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = git("show", f"{cls.release}:{MANIFEST}") + "\n"
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.policy = active_policy()
        cls.units = trusted_release.resolve_known_managed_units(active_policy=cls.policy)
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def test_exact_reviewed_ancestry_one_correction_and_metadata_only_release(self):
        self.assertEqual(git("rev-list", "-1", "--parents", self.release).split(), [self.release, IMPLEMENTATION])
        self.assertEqual(git("rev-list", "-1", "--parents", IMPLEMENTATION).split(), [IMPLEMENTATION, REVIEWED])
        self.assertEqual(git("rev-parse", f"{R0159}^{{tree}}"), R0159_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED}^{{tree}}"), REVIEWED_TREE)
        self.assertEqual(git("rev-parse", f"{IMPLEMENTATION}^{{tree}}"), IMPLEMENTATION_TREE)
        self.assertEqual(git("merge-base", R0159, IMPLEMENTATION), R0159)
        self.assertEqual(git("rev-list", "--count", f"{R0159}..{REVIEWED}"), "3")
        self.assertEqual(git("rev-list", "--count", f"{R0159}..{IMPLEMENTATION}"), "4")
        self.assertEqual(git("rev-list", "--count", f"{R0159}..{self.release}"), "5")
        self.assertEqual(git("rev-list", "--merges", f"{R0159}..{self.release}"), "")
        self.assertEqual(len(git("diff", "--name-only", R0159, REVIEWED).splitlines()), 13)
        self.assertEqual(set(git("diff", "--name-only", REVIEWED, IMPLEMENTATION).splitlines()), CORRECTION_FILES)
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", IMPLEMENTATION,
                                 self.release).splitlines()), {f"A\t{path}" for path in RELEASE_FILES})

    def test_chain_identifies_r0160_only_at_introduction_and_preserves_historical_blobs(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 161)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0159", R0159), ("r0160", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0160")
        self.assertEqual(installed_release_id(R0159), "r0159")
        self.assertIsNone(installed_release_id(IMPLEMENTATION))
        self.assertIsNone(installed_release_id(REVIEWED))
        paths = ("deploy/releases", "deploy/migration_authorizations", "docs/releases")
        before = git("ls-tree", "-r", R0159, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] not in RELEASE_FILES], before)

    def test_manifest_has_no_migrations_and_restarts_gunicorn_engine_then_rbds(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0160", "r0159", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0159")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility), ((), None))
        self.assertEqual(tuple(manifest.services_requiring_restart), RESTARTS)
        for order in (planner.RESTART_ORDER, trusted_release.RESTART_ORDER):
            self.assertEqual(tuple(unit for unit in order if unit in RESTARTS), RESTARTS)
        for field in EMPTY_FIELDS:
            self.assertEqual(self.manifest[field], [], field)
        for field in FALSE_FIELDS:
            self.assertIs(self.manifest[field], False, field)
        self.assertIsNone(manifest.protected_runtime)
        self.assertIsNone(manifest.requirements_sha256)
        self.assertEqual(self.raw, json.dumps(self.manifest, indent=2) + "\n")
        self.assertEqual(git("diff", "--name-only", R0159, self.release, "--", ":(glob)**/migrations/**"), "")
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0159,
        )), [])

    def test_protected_runtime_units_encoder_format_and_static_sources_are_unchanged(self):
        self.assertEqual(git("diff", "--name-only", R0159, self.release, "--", "deploy/updater_runtime",
                             "deploy/updater_bootstrap", "deploy/updater_attestations", "requirements.txt",
                             "deploy/*.service", "deploy/*.timer", "deploy/*.socket", "deploy/isadoraair.nginx",
                             ":(glob)**/static/**", "isadoraair/settings.py", "isadoraair/static_storage.py",
                             "isadoraair/static_generations.py", "isadoraair/wsgi.py",
                             "encoders/services/lkg.py"), "")
        descriptor = json.loads(git("show", f"{self.release}:deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        policy = self.policy.as_mapping()
        self.assertEqual(policy[RECORDER], "INSTALL_ONLY")
        self.assertEqual([policy[f"{unit}.service"] for unit in RESTARTS], ["ENABLE_NOW"] * 3)
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.parse_manifest(dict(self.manifest, services_requiring_restart=[
                *RESTARTS, "isadoraair-manual-aircheck",
            ]), label=MANIFEST)

    def test_trusted_plan_requires_restart_gate_and_exact_supported_predecessor(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0159, "r0160", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_release_id, plan.target_commit,
                          plan.releases_in_plan), ("r0159", R0159, "r0160", self.release, ("r0160",)))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((), None))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*EMPTY_FIELDS, *FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)
        for invalid, message in (
            (previous.R0158, "installed release is older than r0160 permits"),
            (IMPLEMENTATION, "live HEAD must exactly equal one independently resolved release commit"),
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(trusted_release.ReleaseError, message):
                trusted_release.derive_plan(self.repo, self.release, invalid, "r0160", known_units=self.units)
