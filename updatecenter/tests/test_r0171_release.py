"""Immutable r0171 release contract: media integrity service and operator commands (new files only), from r0170."""

import json

from django.test import SimpleTestCase

from . import test_r0170_release as previous
from isadoraair_updater import release as trusted_release
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0170 release commit (published main, what both stations run).
R0170 = "ade513cdf9cd955bb83fc99297eae04cc35b7bf1"
R0170_TREE = "91abdc97f83853a69f84816365a85a7b9b6fd331"
# The accepted investigation, the reviewed service, and the service with its one correction: the release's parent.
INVESTIGATION = "7e6354dcf14eb4ebfcb863388212390bdd4504ab"
REVIEWED = "f8175a62b11105d4fd6e253ee8894a3f8c97f211"
ENGINEERING = "f8feebcde2ecb725ced5edad25b0a1a9000a0f37"
ENGINEERING_TREE = "aa855803833109808711259bd9d53e0031128a68"
SERVICES = ("media_integrity", "media_repair", "media_structure")
COMMANDS = ("check_media_integrity", "stage_flac_repair")
PRODUCT = {f"library/services/{name}.py" for name in SERVICES} | {
    f"library/management/commands/{name}.py" for name in COMMANDS}
ENGINEERING_FILES = PRODUCT | {
    "docs/MEDIA_INTEGRITY.md", "docs/flac_fh_r10a/REPORT.md", "docs/flac_fh_r10a/results.json",
    "library/tests/media_integrity_fixtures.py", "library/tests/test_media_integrity.py",
}
MANIFEST = "deploy/releases/r0171.json"
RELEASE_FILES = {
    MANIFEST, "docs/releases/r0171.md", "docs/releases/r0171_installation.md",
    "updatecenter/tests/test_r0171_release.py",
}


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0171ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = git("show", f"{cls.release}:{MANIFEST}") + "\n"
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.policy = previous.previous.previous.previous.active_policy()
        cls.units = trusted_release.resolve_known_managed_units(active_policy=cls.policy)
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def blob(self, path):
        return git("show", f"{self.release}:{path}")

    def test_history_is_linear_from_r0170_through_the_accepted_commits(self):
        self.assertEqual(git("rev-list", "-1", "--parents", self.release).split(), [self.release, ENGINEERING])
        for commit, tree in ((R0170, R0170_TREE), (ENGINEERING, ENGINEERING_TREE)):
            self.assertEqual(git("rev-parse", f"{commit}^{{tree}}"), tree, commit)
        history = git("rev-list", f"{R0170}..{self.release}").splitlines()
        self.assertEqual(history[:4], [self.release, ENGINEERING, REVIEWED, INVESTIGATION])
        self.assertEqual(len(history), 5)
        self.assertEqual(git("rev-list", "--merges", f"{R0170}..{self.release}"), "")      # GitHub rule on main

    def test_every_file_is_new(self):
        def changes(old, new):
            return set(git("diff", "--name-status", "--no-renames", old, new).splitlines())
        self.assertEqual(changes(ENGINEERING, self.release), {f"A\t{path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0170, self.release), {f"A\t{path}" for path in ENGINEERING_FILES | RELEASE_FILES})

    def test_nothing_that_runs_by_itself_uses_the_new_modules(self):
        # Why no service needs a restart: only the two operator commands reach the new code, and nothing starts them.
        names = "|".join(SERVICES + COMMANDS)
        users = git("grep", "-lE", rf"\b({names})\b", self.release, "--", ":!docs", ":!*/tests/*", ":!deploy/releases")
        self.assertEqual({line.removeprefix(f"{self.release}:") for line in users.splitlines()}, PRODUCT)

    def test_chain_identifies_r0171_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 172)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0170", R0170), ("r0171", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0171")
        self.assertEqual(installed_release_id(R0170), "r0170")
        self.assertIsNone(installed_release_id(ENGINEERING))

    def test_manifest_declares_no_work(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0171", "r0170", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0170")
        self.assertEqual(tuple(manifest.migrations_required), ())
        self.assertEqual(self.manifest["services_requiring_restart"], [])
        for field in base.EMPTY_FIELDS:
            self.assertEqual(self.manifest[field], [], field)
        for field in base.FALSE_FIELDS:
            self.assertIs(self.manifest[field], False, field)       # includes collectstatic_required
        self.assertIsNone(manifest.protected_runtime)
        self.assertIsNone(manifest.requirements_sha256)
        self.assertLessEqual(len(self.manifest["summary"]), 500)
        self.assertEqual(self.raw, json.dumps(self.manifest, indent=2) + "\n")
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0170,
        )), [])

    def test_trusted_plan_restarts_nothing_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0170, "r0171", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0170", R0170, self.release, ("r0171",)))
        self.assertEqual(plan.services_requiring_restart, ())
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual(plan.migrations_required, ())
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob("docs/releases/r0171.md").replace("**", "").split())
        runbook = " ".join(self.blob("docs/releases/r0171_installation.md").replace("**", "").split())
        for text in (notes, runbook):
            self.assertIn(R0170, text)
            self.assertIn("does not restart the audio engine", text)
            self.assertIn("WRJE", text)
        for text in ("Do not run `stage_flac_repair`", "--limit 10 --minutes 5", "Updates go forward only",
                     "needs its own authorization", "UNCHANGED"):
            self.assertIn(text, runbook, text)
