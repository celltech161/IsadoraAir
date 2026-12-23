"""Immutable r0175 release contract: the KanDrive road report for winter storms, from r0174."""

import json
import re
import subprocess

from django.test import SimpleTestCase

from . import test_r0174_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0174 release commit (published main, what both stations run).
R0174 = "0c25b07585d2111d7ac1faed553a2e30c78a2df2"
R0174_TREE = "617083436e5903779ab0e28d86286c2c4024025c"
# The accepted candidate: the parent.
ACCEPTED = "0f618026bd0ad9ef4125ff3a0ae84efce0fbbf19"
ACCEPTED_TREE = "9933409ad5db71739d52cb8545170128222b8b4c"
MANIFEST = "deploy/releases/r0175.json"
NOTES, RUNBOOK = "docs/releases/r0175.md", "docs/releases/r0175_installation.md"
RELEASE_FILES = {MANIFEST, NOTES, RUNBOOK, "updatecenter/tests/test_r0175_release.py"}
#: Every file outside documentation and tests that differs from r0174.
PRODUCT = {
    "A road_conditions/surface.py", "M road_conditions/report.py", "M road_conditions/text_normalize.py",
    "M road_conditions/management/commands/generate_road_condition_audio.py",
}
RESTARTS = ("isadoraair-gunicorn",)


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0175ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = git("show", f"{cls.release}:{MANIFEST}") + "\n"
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def blob(self, path):
        return git("show", f"{self.release}:{path}")

    def test_history_is_linear_from_r0174_through_the_accepted_commit(self):
        self.assertEqual(git("rev-list", "-1", "--parents", self.release).split(), [self.release, ACCEPTED])
        for commit, tree in ((R0174, R0174_TREE), (ACCEPTED, ACCEPTED_TREE)):
            self.assertEqual(git("rev-parse", f"{commit}^{{tree}}"), tree, commit)
        self.assertEqual(git("rev-list", "--parents", f"{R0174}..{self.release}").splitlines(),
                         [f"{self.release} {ACCEPTED}", f"{ACCEPTED} {R0174}"])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_four_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(ACCEPTED, self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0174, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0175_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 176)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0174", R0174), ("r0175", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0175")
        self.assertEqual(installed_release_id(R0174), "r0174")
        for commit in (ACCEPTED,):
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0174, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_no_migration_and_one_restart(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0175", "r0174", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0174")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility),
                         ((), None))
        self.assertEqual(tuple(manifest.services_requiring_restart), RESTARTS)
        for field in base.EMPTY_FIELDS:
            self.assertEqual(self.manifest[field], [], field)
        for field in base.FALSE_FIELDS:
            self.assertIs(self.manifest[field], False, field)       # includes collectstatic_required
        self.assertIsNone(manifest.protected_runtime)
        self.assertIsNone(manifest.requirements_sha256)
        self.assertLessEqual(len(self.manifest["summary"]), 500)
        self.assertEqual(self.raw, json.dumps(self.manifest, indent=2) + "\n")
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0174,
        )), [])

    def test_trusted_plan_restarts_gunicorn_only_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0174, "r0175", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0174", R0174, self.release, ("r0175",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((), None))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0174, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0174}:{path}"), path)

    def test_no_migration_and_no_change_outside_the_road_report(self):
        self.assertEqual(git("diff", "--name-only", R0174, self.release, "--", ":(glob)**/migrations/**", ":(glob)**/models.py",
                             "road_conditions/services.py", "road_conditions/synthesis.py", "road_conditions/trigger.py",
                             "library", "isadoraair", "weather", "monitoring"), "")

    def test_only_the_road_condition_jobs_load_the_report_code(self):
        """Why no service besides Gunicorn restarts: everything else that imports it is a short scheduled run."""
        users = git("grep", "-lE", r"road_conditions\.(report|surface|text_normalize)|from \.(report|surface|text_normalize)",
                    self.release, "--", "*.py", ":(exclude,glob)**/tests/**").splitlines()
        self.assertEqual({line.partition(":")[2] for line in users}, {
            "road_conditions/management/commands/generate_road_condition_audio.py",
            "road_conditions/management/commands/sync_road_conditions.py",
            "road_conditions/report.py", "road_conditions/surface.py"})

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        raw = self.blob(RUNBOOK)
        runbook = " ".join(raw.replace("**", "").split())
        for text in (notes, runbook):
            for needle in (R0174, "does not restart the audio engine", "There is no migration"):
                self.assertIn(needle, text)
        self.assertIn("Its length as audio has not been measured", notes)
        for text in ("needs its own authorization", "Updates go forward only", "Do not use `--force`",
                     "do not load recorded storm data", "analyzed with D4-P, Ready to Air"):
            self.assertIn(text, runbook, text)
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)
