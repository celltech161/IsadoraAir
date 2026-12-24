"""Immutable r0183 release contract: a FLAC's own checksum and sample count, report only, from r0182."""

import json
import re
import subprocess

from django.test import SimpleTestCase

from . import test_r0182_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0182 release commit (published main).
R0182 = "60b8b4ec0bd422f530a8e5631a0b0c26535cb7e6"
R0182_TREE = "d64ffc771e3c1c482e18ad346f33ed9b82bf5ca8"
# The independently reviewed commits, newest first. The first is the accepted candidate with its three corrections: the direct parent.
REVIEWED = ("09d5aa5fa6218ea8504d2a1aac2c1b7938a6940f", "a60833531b2a9b320ffb1af9fc34a6d33053342a",
            "b4550894cb690556766db4e879da46d0d1a8ee79")
ACCEPTED_TREE = "420d0178802770017d3c992fb00c602f5ca89d0c"
MANIFEST = "deploy/releases/r0183.json"
NOTES, RUNBOOK = "docs/releases/r0183.md", "docs/releases/r0183_installation.md"
RELEASE_FILES = {MANIFEST, NOTES, RUNBOOK, "updatecenter/tests/test_r0183_release.py"}
#: Every file outside documentation and tests that differs from r0182.
PRODUCT = {"A library/services/native_flac.py", "M library/management/commands/analyze_tracks.py",
           "M library/services/media_publication.py", "M library/services/media_structure.py",
           "M library/services/stereo_analysis.py", "M library/templates/library/track_detail.html", "M library/views.py"}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-active-message-worker")


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0183ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0182_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0182}^{{tree}}"), R0182_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0182]
        self.assertEqual(git("rev-list", "--parents", f"{R0182}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_four_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0182, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0183_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 184)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0182", R0182), ("r0183", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0183")
        self.assertEqual(installed_release_id(R0182), "r0182")
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0182, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_no_migration_and_two_restarts(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0183", "r0182", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0182")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0182,
        )), [])

    def test_trusted_plan_restarts_two_services_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0182, "r0183", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0182", R0182, self.release, ("r0183",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((), None))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0182, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0182}:{path}"), path)

    def test_the_engine_reads_nothing_that_changed(self):
        for path in ("library/services/engine.py", "library/services/playout_end.py", "library/services/waveform_cache.py",
                     "library/services/audio_identity.py", "library/services/cue_out.py", "library/services/cue_markers.py",
                     "library/management/commands/run_engine.py"):
            self.assertEqual(self.blob(path), git("show", f"{R0182}:{path}"), path)
            self.assertNotIn("native_flac", self.blob(path), path)

    def test_only_the_track_page_reads_the_findings(self):
        """Report only: whoever may decide something does not know them."""
        users = git("grep", "-l", "native_flac", self.release, "--", "*.py", "*.html", ":!docs",
                    ":(exclude,glob)**/tests/**").replace(f"{self.release}:", "").splitlines()
        # The inspector has a function of that name of its own, as in r0182.
        self.assertEqual(self.blob("library/services/media_integrity.py"), git("show", f"{R0182}:library/services/media_integrity.py"))
        self.assertEqual(set(users) - {"library/services/media_integrity.py"},
                         {path[2:] for path in PRODUCT if "media_structure" not in path})
        for path in ("library/management/commands/analyze_tracks.py", "library/services/media_publication.py",
                     "library/services/stereo_analysis.py"):
            self.assertNotRegex(self.blob(path), r"native_flac\.(current|describe|usable|MISMATCH|SHORTER|LONGER)", path)
        self.assertEqual(self.blob("library/views.py").count("native_flac.current("), 1)

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        raw = self.blob(RUNBOOK)
        runbook = " ".join(raw.replace("**", "").split())
        for text in (notes, runbook):
            for needle in (R0182, "does not restart the audio engine", "There is no migration", "Not verified", "Gunicorn and the Active Message worker"):
                self.assertIn(needle.lower(), text.lower())
        for text in ("report-only verification", "Nothing is reanalyzed by the update", "24 kHz dedication speech",
                     "additional output of the decoder", "killed or the time runs out", "30-minute fallback timer",
                     "cannot run in the test sandbox", "Until then its recordings are registered as before"):
            self.assertIn(text, notes, text)
        for text in ("Each station needs its own authorization", "Updates go forward only", "finish with both started again",
                     "This does not stop an analysis that is running", "Do not start the Update Center job until this prints `inactive`",
                     "must still print `inactive`", "Do not reanalyze a whole category or library", "the queue is in the database",
                     "taken up again by itself", "no recording, no finalization or registration pending"):
            self.assertIn(text, runbook, text)
        order = [raw.index(text) for text in (
            "stop isadoraair-analyze.path isadoraair-analyze.timer", "is-active isadoraair-analyze.service",
            "stop isadoraair-analyze.service", "TrackAnalysisJob", "## 2. Install and verify",
            "start isadoraair-analyze.path isadoraair-analyze.timer", "restart isadoraair-manual-aircheck.service",
            "## 5. Qualification", "## 6. Recovery")]
        self.assertEqual(order, sorted(order))
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)
