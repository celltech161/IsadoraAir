"""Immutable r0181 release contract: D4-P measures mono at its own level, from r0180."""

import json
import re
import subprocess

from django.test import SimpleTestCase

from . import test_r0180_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0180 release commit (published main).
R0180 = "6662acb3126b53cbda0abfb5aad20e94ec917da1"
R0180_TREE = "85577ad80545295a746cac3769c2b8adb07338cc"
# The independently reviewed commits, newest first. The first is the accepted candidate: the direct parent.
REVIEWED = ("8085e088b59e995147ee9dbd99475f3b36adfef8", "5497fffb951dfbe58c2276b49e0fb10c55533613",
            "c38275a2aa7f146e2c4a7cc62bdd04cbb94d7e6f")
ACCEPTED_TREE = "28623de4653dbbc9d40ea6931d53ff9a06842a26"
MANIFEST = "deploy/releases/r0181.json"
NOTES, RUNBOOK = "docs/releases/r0181.md", "docs/releases/r0181_installation.md"
RELEASE_FILES = {MANIFEST, NOTES, RUNBOOK, "updatecenter/tests/test_r0181_release.py"}
#: Every file outside documentation and tests that differs from r0180.
PRODUCT = {"M library/management/commands/analyze_tracks.py", "M library/services/stereo_analysis.py"}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-active-message-worker")


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0181ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0180_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0180}^{{tree}}"), R0180_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0180]
        self.assertEqual(git("rev-list", "--parents", f"{R0180}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_four_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0180, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0181_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 182)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0180", R0180), ("r0181", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0181")
        self.assertEqual(installed_release_id(R0180), "r0180")
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0180, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_no_migration_and_two_restarts(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0181", "r0180", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0180")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0180,
        )), [])

    def test_trusted_plan_restarts_two_services_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0180, "r0181", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0180", R0180, self.release, ("r0181",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((), None))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0180, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0180}:{path}"), path)

    def test_the_engine_does_not_analyze(self):
        """Why it needs no restart: it only reads saved waveforms, and the name of their method is unchanged."""
        for path in ("library/services/engine.py", "library/services/playout_end.py", "library/management/commands/run_engine.py"):
            self.assertNotRegex(self.blob(path), r"stereo_analysis|analyze_one_track|repick_from_payload", path)
        for commit in (R0180, self.release):
            self.assertIn('ENVELOPE_METHOD = "stereo_m2_v1"', git("show", f"{commit}:library/services/stereo_analysis.py"))

    def test_the_recorder_is_the_operators_to_restart(self):
        self.assertIn("isadoraair-active-message-worker.service", self.units)
        self.assertNotIn("manual-aircheck", self.raw)
        policy = json.loads(self.blob("deploy/updater_runtime/protected-policy.json"))["managed_units"]
        self.assertEqual({entry["unit"]: entry["policy"] for entry in policy}["isadoraair-manual-aircheck.service"],
                         "INSTALL_ONLY")

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        raw = self.blob(RUNBOOK)
        runbook = " ".join(raw.replace("**", "").split())
        for text in (notes, runbook):
            for needle in (R0180, "does not restart the audio engine", "There is no migration", "Active Message worker",
                           "Reset Cue Points"):
                self.assertIn(needle.lower(), text.lower())
        for text in ("Nothing is reanalyzed or queued", "a close correction, not a new analysis", "few hundredths of a dB",
                     "Active Message publication tests cannot run", "30-minute fallback timer"):
            self.assertIn(text, notes, text)
        for text in ("Each station needs its own authorization", "Updates go forward only", "finish with both started again",
                     "Do not reanalyze a whole category or library", "none scheduled to start within 30 minutes", "`True admin`"):
            self.assertIn(text, runbook, text)
        order = [raw.index(text) for text in (
            "stop isadoraair-analyze.path isadoraair-analyze.timer", "## 2. Install and verify",
            "start isadoraair-analyze.path isadoraair-analyze.timer", "restart isadoraair-manual-aircheck.service",
            "## 5. Qualification", "## 6. Recovery")]
        self.assertEqual(order, sorted(order))
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)
