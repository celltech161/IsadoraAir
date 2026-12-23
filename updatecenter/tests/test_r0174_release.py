"""Immutable r0174 release contract: D4-P's shorter windows for short audio, from r0173."""

import json
import re
import subprocess

from django.test import SimpleTestCase

from . import test_r0173_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0173 release commit (published main, what both stations run).
R0173 = "efdcd397c725bd03c81f0a72654ecef266634027"
R0173_TREE = "5ffff93c211d91352f333f0689ec3ec001f273a0"
FEATURE = "848e5a40c22b9be3395db31bbdd5a88a50c8f295"
# The accepted candidate, and the compatibility correction its acceptance asked for: the parent.
ACCEPTED = "f602a298e092ddef4e5afce408b0865d847b62b2"
ACCEPTED_TREE = "68c981b81e6dd1371eac5630ae4224b9eef9ddb9"
CORRECTION = "d659419f7594a62cd9c5f004e52fa5aea1f78d27"
CORRECTION_TREE = "9dc16204ecad658a90f45f8ff9049989c8e0f4b8"
CORRECTION_CHANGES = {"M library/management/commands/analyze_tracks.py", "M library/services/media_publication.py",
                      "M library/tests/test_adaptive_window.py"}
MANIFEST = "deploy/releases/r0174.json"
NOTES, RUNBOOK = "docs/releases/r0174.md", "docs/releases/r0174_installation.md"
RELEASE_FILES = {MANIFEST, NOTES, RUNBOOK, "updatecenter/tests/test_r0174_release.py"}
#: Every file outside documentation and tests that differs from r0173.
PRODUCT = {
    "M library/admin.py", "M library/management/commands/analyze_tracks.py", "M library/services/analysis_jobs.py",
    "M library/services/media_publication.py", "M library/services/stereo_analysis.py",
}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-active-message-worker")


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0174ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0173_through_the_accepted_commits(self):
        self.assertEqual(git("rev-list", "-1", "--parents", self.release).split(), [self.release, CORRECTION])
        for commit, tree in ((R0173, R0173_TREE), (ACCEPTED, ACCEPTED_TREE), (CORRECTION, CORRECTION_TREE)):
            self.assertEqual(git("rev-parse", f"{commit}^{{tree}}"), tree, commit)
        self.assertEqual(git("rev-list", f"{R0173}..{self.release}").splitlines(),
                         [self.release, CORRECTION, ACCEPTED, FEATURE])
        self.assertEqual(git("rev-list", "--merges", f"{R0173}..{self.release}"), "")      # GitHub rule on main

    def test_the_release_is_the_accepted_product_its_correction_and_four_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(CORRECTION, self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(ACCEPTED, CORRECTION), CORRECTION_CHANGES)
        self.assertEqual(changes(R0173, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0174_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 175)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0173", R0173), ("r0174", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0174")
        self.assertEqual(installed_release_id(R0173), "r0173")
        for commit in (FEATURE, ACCEPTED, CORRECTION):
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0173, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_no_migration_and_the_two_restarts(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0174", "r0173", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0173")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0173,
        )), [])

    def test_trusted_plan_restarts_the_two_services_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0173, "r0174", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0173", R0173, self.release, ("r0174",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((), None))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0173, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")
        self.assertIn("OnUnitActiveSec=1min", self.blob("deploy/isadoraair-analyze.timer"))

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0173}:{path}"), path)

    def test_the_worker_is_the_updaters_to_restart_and_the_recorder_is_not(self):
        self.assertIn("isadoraair-active-message-worker.service", self.units)
        self.assertNotIn("manual-aircheck", self.raw)
        policy = json.loads(self.blob("deploy/updater_runtime/protected-policy.json"))["managed_units"]
        self.assertEqual({entry["unit"]: entry["policy"] for entry in policy
                          if "aircheck" in entry["unit"]}["isadoraair-manual-aircheck.service"], "INSTALL_ONLY")

    def test_callers_accept_the_result_of_an_analyzer_module_loaded_before_r0174(self):
        for path in ("library/management/commands/analyze_tracks.py", "library/services/media_publication.py"):
            self.assertNotIn("result.window_seconds", self.blob(path), path)
            self.assertIn('getattr(result, "window_seconds", window', self.blob(path), path)

    def test_no_migration_and_no_change_to_identity_markers_or_the_cache_format(self):
        self.assertEqual(git("diff", "--name-only", R0173, self.release, "--", ":(glob)**/migrations/**", "library/models.py",
                             "library/services/audio_identity.py", "library/services/cue_markers.py",
                             "library/services/waveform_cache.py"), "")

    def test_global_analysis_default_is_unchanged(self):
        self.assertEqual(git("diff", "--name-only", R0173, self.release, "--", "isadoraair/settings.py",
                             "library/services/analysis_backend.py"), "")

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        raw = self.blob(RUNBOOK)
        runbook = " ".join(raw.replace("**", "").split())
        for text in (notes, runbook):
            for needle in (R0173, "does not restart the audio engine", "WRJE", "Active Message worker"):
                self.assertIn(needle, text)
        self.assertIn("Nothing is reanalyzed by the update", notes)
        for text in ("needs its own authorization", "Updates go forward only", "finish with both started again",
                     "Do not reanalyze a whole category or library", "none scheduled to start within 30 minutes"):
            self.assertIn(text, runbook, text)
        order = [raw.index(text) for text in (
            "stop isadoraair-analyze.path isadoraair-analyze.timer", "## 2. Install and verify",
            "start isadoraair-analyze.path isadoraair-analyze.timer", "restart isadoraair-manual-aircheck.service",
            "## 5. Qualification", "## 6. Recovery")]
        self.assertEqual(order, sorted(order))
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)
