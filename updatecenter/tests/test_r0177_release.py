"""Immutable r0177 release contract: Cue Out during playout, off by default, from r0176."""

import json
import re
import subprocess

from django.test import SimpleTestCase

from . import test_r0176_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0176 release commit (published main, what both stations run).
R0176 = "460424329b2c7e884bbcb6e9d675d086e89a5d12"
R0176_TREE = "d0f16b641e87f52d1f50f2cf6f68e43bf5fcd6c2"
# The reviewed candidate, newest first, then the correction its review asked for: the parent.
REVIEWED = (
    "2f66df68cd167ab73915bc41b8cad2cf591c4796",
    "9c307156fd4e8de2a3829381e564d638f2cb6c83",
    "e96d4b90384c152b23e12af19cd7518693bbd189",
    "b1ff587caea570b06767d5fc53ac5444c3778f67",
)
CORRECTION = "e9ada37f59e4e4a2463fe61ebddb1eeaf68cf519"
CORRECTION_TREE = "5394ca0faf68447be53cbc65aa862594d57c3e44"
MANIFEST = "deploy/releases/r0177.json"
NOTES, RUNBOOK = "docs/releases/r0177.md", "docs/releases/r0177_installation.md"
RELEASE_FILES = {MANIFEST, NOTES, RUNBOOK, "updatecenter/tests/test_r0177_release.py"}
#: Every file outside documentation and tests that differs from r0176.
PRODUCT = {
    "M isadoraair/settings.py", "M isadoraair/test_isolation.py", "M library/services/engine.py",
    "A library/services/playout_end.py", "M library/templates/library/categories.html",
    "M library/templates/library/dashboard.html",
}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine")


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0177ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0176_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0176}^{{tree}}"), R0176_TREE)
        self.assertEqual(git("rev-parse", f"{CORRECTION}^{{tree}}"), CORRECTION_TREE)
        line = [self.release, CORRECTION, *REVIEWED, R0176]
        self.assertEqual(git("rev-list", "--parents", f"{R0176}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_four_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(CORRECTION, self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0176, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0177_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 178)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0176", R0176), ("r0177", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0177")
        self.assertEqual(installed_release_id(R0176), "r0176")
        for commit in (*REVIEWED, CORRECTION):
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0176, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_two_restarts_and_no_migration(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0177", "r0176", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0176")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0176,
        )), [])

    def test_trusted_plan_restarts_the_two_services_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0176, "r0177", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0176", R0176, self.release, ("r0177",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))                   # the restart-safety gate applies
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((), None))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0176, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0176}:{path}"), path)

    def test_cue_out_playout_is_off_unless_the_station_sets_it(self):
        self.assertRegex(self.blob("isadoraair/settings.py"),
                         r"PLAYOUT_CUE_OUT_ENABLED = config\(\s*['\"]PLAYOUT_CUE_OUT_ENABLED['\"], default=False, cast=bool\)")
        # One place reads the switch; the engine is its only user.
        def users(pattern):
            return {line.partition(":")[2] for line in git("grep", "-lE", pattern, self.release, "--", "*.py",
                    ":!docs", ":(exclude,glob)**/tests/**").splitlines()}
        self.assertEqual(users("PLAYOUT_CUE_OUT_ENABLED"),
                         {"isadoraair/settings.py", "isadoraair/test_isolation.py", "library/services/playout_end.py"})
        self.assertEqual(users("import .*playout_end|playout_end import"), {"library/services/engine.py"})

    def test_detection_markers_and_schedule_are_untouched(self):
        self.assertEqual(git("diff", "--name-only", R0176, self.release, "--", "library/services/cue_out.py",
                             "library/services/cue_markers.py", "library/services/media_publication.py", "library/migrations",
                             "library/models.py", "active_messages", "aircheck", "weather", "road_conditions"), "")

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        raw = self.blob(RUNBOOK)
        runbook = " ".join(raw.replace("**", "").split())
        for text in (notes, runbook):
            for needle in (R0176, "the program is interrupted briefly", "WRJE", "PLAYOUT_CUE_OUT_ENABLED=True", "5 seconds"):
                self.assertIn(needle, text)
        self.assertIn("Off after the update", notes)
        self.assertIn("a separate, future investigation", notes)
        for text in ("own authorization to install, and another to switch Cue Out playout on", "Updates go forward only",
                     "No cue point, waveform or file changes in either direction", "Do not reanalyze the whole library"):
            self.assertIn(text, runbook, text)
        order = [raw.index(text) for text in ("## 1. Before", "## 2. Install and verify", "## 3. Switch it on",
                                              "## 4. Qualification", "## 5. Rollback")]
        self.assertEqual(order, sorted(order))
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            if "manage.py shell" in block:
                self.assertIn("default_transaction_read_only=on", block)
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)
