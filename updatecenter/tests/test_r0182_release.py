"""Immutable r0182 release contract: range-verified background analysis, from r0181."""

import json
import re
import subprocess

from django.test import SimpleTestCase

from . import test_r0181_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0181 release commit (published main).
R0181 = "9f55f164a3889db553a3de9211958dfb47fe7d8a"
R0181_TREE = "95833c6fb3c635c144f6b588a85b8e48c30d6e54"
# The independently reviewed commits, newest first. The first is the accepted candidate with its two corrections: the direct parent.
REVIEWED = ("9e00a80cbd9d8dfc22d022149884a7ec7d22ee73", "573124de4c448b7a98187cfc3e807e1cebfa1e25",
            "39d925a4392467ae5f0df40c2f8a8feaab2fb227", "c68289b8153b255ad64234339f51db0f630ca0b8",
            "512811006a299e3eea6eb8875505836df2033a80")
ACCEPTED_TREE = "76687723d73b7517c9862ad063dc25bd4a7cda16"
MANIFEST = "deploy/releases/r0182.json"
NOTES, RUNBOOK = "docs/releases/r0182.md", "docs/releases/r0182_installation.md"
RELEASE_FILES = {MANIFEST, NOTES, RUNBOOK, "updatecenter/tests/test_r0182_release.py"}
#: Every file outside documentation and tests that differs from r0181.
PRODUCT = {"A library/services/decoder_errors.py", "A library/services/range_analysis.py",
           "M library/management/commands/analyze_tracks.py", "M library/templates/library/track_detail.html", "M library/views.py"} | {
    f"M library/services/{name}.py" for name in (
        "analysis_jobs", "analysis_worker", "audio_identity", "cue_markers", "integrity_checks", "media_integrity",
        "stereo_analysis", "waveform_cache")}
RESTARTS = ("isadoraair-gunicorn",)


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0182ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0181_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0181}^{{tree}}"), R0181_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0181]
        self.assertEqual(git("rev-list", "--parents", f"{R0181}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_four_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0181, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0182_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 183)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0181", R0181), ("r0182", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0182")
        self.assertEqual(installed_release_id(R0181), "r0181")
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0181, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_no_migration_and_only_gunicorn(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0182", "r0181", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0181")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0181,
        )), [])

    def test_trusted_plan_restarts_gunicorn_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0181, "r0182", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0181", R0181, self.release, ("r0182",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((), None))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0181, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0181}:{path}"), path)

    def test_who_need_not_restart(self):
        """The engine reads saved waveforms only, and the reader it may load later suits the audio_identity it already holds."""
        for path in ("library/services/engine.py", "library/services/playout_end.py", "library/services/media_publication.py",
                     "library/management/commands/run_engine.py"):
            self.assertEqual(self.blob(path), git("show", f"{R0181}:{path}"), path)
        for path in ("library/services/engine.py", "library/services/playout_end.py", "library/services/media_publication.py",
                     "library/management/commands/sync_track_file.py", "road_conditions/synthesis.py",
                     "isadoraair/announcements/renderer.py"):
            self.assertNotRegex(self.blob(path), r"range_analysis|range_fallback|\.measurable|measured_revision", path)
        self.assertIn('getattr(audio_identity, "RANGE_ALGORITHM", None)', self.blob("library/services/waveform_cache.py"))
        self.assertIn("range_fallback=False", self.blob("library/management/commands/analyze_tracks.py"))

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        raw = self.blob(RUNBOOK)
        runbook = " ".join(raw.replace("**", "").split())
        for text in (notes, runbook):
            for needle in (R0181, "does not restart the audio engine", "There is no migration", "range verified"):
                self.assertIn(needle.lower(), text.lower())
        for text in ("Nothing is queued or tried again", "is not made ready to air", "not used on air", "The manual exception stays",
                     "does not prove that a recording is complete", "30-minute fallback timer", "cannot run in the test sandbox"):
            self.assertIn(text, notes, text)
        for text in ("Each station needs its own authorization", "Updates go forward only", "finish with both started again",
                     "This does not stop an analysis that is running", "Do not start the Update Center job until this prints `inactive`",
                     "must still print `inactive`", "do not request the failed Tracks again", "the queue is in the database",
                     "taken up again by itself"):
            self.assertIn(text, runbook, text)
        order = [raw.index(text) for text in (
            "stop isadoraair-analyze.path isadoraair-analyze.timer", "is-active isadoraair-analyze.service",
            "stop isadoraair-analyze.service", "TrackAnalysisJob", "## 2. Install and verify",
            "start isadoraair-analyze.path isadoraair-analyze.timer", "## 4. Qualification", "## 5. Recovery")]
        self.assertEqual(order, sorted(order))
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)
