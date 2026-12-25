"""Immutable r0185 release contract: operator holds on air, range-verified Cue Out and Track Detail, from r0184."""

import json
import re
import subprocess

from django.test import SimpleTestCase

from . import test_r0184_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0184 release commit (published main).
R0184 = "c9f6a536fc076d13c93490dc1eb0e221fe4d68b4"
R0184_TREE = "2a263843da5640b15ff9bec85abda7e843d2433a"
# The engineering commits, newest first. The third is the accepted candidate; the second corrects the integrity status after it, and the
# first, the direct parent, a test alone.
REVIEWED = ("ad6564756c2d8102f52c0df951025b57ae870b5c",
            "c573abf89b83318c5b8e307681e1c554d1e5ee7c",
            "4980f8c94de6dcb91533a882909459a140d8c34b",
            "59d1a918e222940147f4e376fd39b348b02e64dd",
            "43d5770df7b73f6cf2db7f4819f3ba06e4dae7c0",
            "d8995e78e45b66da7ca0ec794408d4fcf2671c63",
            "113c9b562c85ad3df70a0b961566ff0dc4f5143e",
            "717677a87d436dbfc3e3d77187737f0538c11a18",
            "c42b716c98b0acbac9345475d46dc3e04d06e168",
            "47a2c32c180d62ff367a60f9ee5ed87b7a1a8368",
            "6ba7de830b3ce19177efb59e2bbe9279d1851a21",
            "63ccbbc067ade46cce47e2f87534b25ede4ae166",
            "1f2c73ee64af305a33dc097dbda33ae83a70f7da")
PARENT_TREE, ACCEPTED_TREE = "3d32fc6cbe619a7c6644a1e5a8d514d4972657d9", "94628e0a8137822c8ceb51bade2e14d810749bfb"
#: All that the last correction touched, outside documentation and tests.
CORRECTION = {"library/services/integrity_checks.py", "library/services/media_review.py",
              "library/templates/library/_media_review.html", "library/templates/library/track_detail.html"}
MANIFEST = "deploy/releases/r0185.json"
NOTES, RUNBOOK = "docs/releases/r0185.md", "docs/releases/r0185_installation.md"
RELEASE_FILES = {MANIFEST, NOTES, RUNBOOK, "updatecenter/tests/test_r0185_release.py"}
#: Every file outside documentation and tests that differs from r0184.
PRODUCT = {
    "M library/models.py",
    "M library/services/cue_markers.py",
    "M library/services/engine.py",
    "M library/services/hour_refill_causality.py",
    "M library/services/hour_refill_install.py",
    "M library/services/hour_refill_projection.py",
    "M library/services/hour_refill_proposal.py",
    "M library/services/integrity_checks.py",
    "M library/services/log_builder.py",
    "A library/services/media_holds.py",
    "M library/services/media_review.py",
    "M library/services/native_flac.py",
    "M library/services/playout_end.py",
    "M library/services/queue_replace.py",
    "A library/services/tag_edits.py",
    "M library/services/waveform_cache.py",
    "M library/templates/library/_media_review.html",
    "M library/templates/library/dashboard.html",
    "M library/templates/library/logs.html",
    "M library/templates/library/track_detail.html",
    "M library/urls.py",
    "M library/views.py",
    "M webrequests/ingest.py",
    "M webrequests/services.py",
}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine")


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0185ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0184_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0184}^{{tree}}"), R0184_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), PARENT_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[2]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0184]
        self.assertEqual(git("rev-list", "--parents", f"{R0184}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_four_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0184, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)
        touched = git("diff", "--name-only", REVIEWED[2], REVIEWED[0], "--", ".", ":!docs", ":(exclude,glob)**/tests/**")
        self.assertEqual(set(touched.splitlines()), CORRECTION)

    def test_chain_identifies_r0185_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 186)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0184", R0184), ("r0185", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0185")
        self.assertEqual(installed_release_id(R0184), "r0184")
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0184, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_two_restarts_and_no_migration(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0185", "r0184", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0184")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0184,
        )), [])

    def test_trusted_plan_restarts_gunicorn_and_the_engine_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0184, "r0185", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0184", R0184, self.release, ("r0185",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((), None))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_migration_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0184, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt", ":(glob)**/migrations/**"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0184}:{path}"), path)

    def test_the_services_that_go_on_neither_changed_nor_load_media_for_air(self):
        """Why the Active Message worker, the Aircheck recorder and Monitoring are not restarted."""
        self.assertEqual(git("diff", "--name-only", R0184, self.release, "--", "active_messages", "aircheck", "monitoring", "rbds",
                             "encoders", "isadoraair", "library/management", "library/services/media_publication.py"), "")
        for call in git("grep", "-hE", r"ready2air *=", self.release, "--", "active_messages/*.py", "aircheck/*.py",
                        ":(exclude,glob)**/tests/**").splitlines():
            self.assertRegex(call, r"ready2air=False", call)

    def test_only_an_operator_holds_a_track(self):
        holders = git("grep", "-lE", r"MediaReview\.objects\.(create|bulk_create)|MediaReview\(", self.release, "--", "*.py", ":!docs",
                      ":(exclude,glob)**/tests/**", ":(exclude,glob)**/migrations/**").replace(f"{self.release}:", "").splitlines()
        self.assertEqual(set(holders) - {"library/models.py"}, {"library/services/media_review.py"})
        self.assertNotRegex(self.blob("library/services/media_holds.py"), r"Decision\.HELD\s*\)?\.(create|save)|ready2air=True")

    def test_a_good_status_needs_the_complete_witness(self):
        body = self.blob("library/services/media_review.py")
        condition = body.split("def condition(")[1].split("\ndef ")[0]
        self.assertIn('check.report.get("strict") is True and audio_identity.same_witness(check.source, witness)', condition)
        self.assertNotIn("_same(", condition.replace("audio_identity.same_witness(", ""))
        self.assertIn("audio_identity.same_witness(check.source, witness)", body.split("def _in_range(")[1].split("\ndef ")[0])

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        raw = self.blob(RUNBOOK)
        runbook = " ".join(raw.replace("**", "").split())
        for text in (notes, runbook):
            for needle in (R0184, "no migration", "the audio engine", "30-minute fallback timer"):
                self.assertIn(needle, text)
        for text in ("Existing suspect media stays eligible for broadcast", "never interrupted", "plays to the end of its file",
                     "Holds made with r0184 take full effect", "Bit Rate in Track Detail", "BULK_TAGS.md",
                     "index of FLAC checksum and sample count differences", "repair, replacement, and the review of new imports",
                     "Active Message worker, the Manual Aircheck recorder and Monitoring"):
            self.assertIn(text, notes, text)
        for text in ("each needs its own authorization", "Updates go forward only", "finish with both started again",
                     "This does not stop an analysis that is running", "Do not start the Update Center job until this prints `inactive`",
                     "must still print `inactive`", "Gunicorn and the engine have a new PID", "the same held Tracks", "Release Hold",
                     "Playback was not verified", "range:", "Cue Out playout > Disabled", "Do not check out r0184 by hand",
                     "following numbered release", "do not reverse migrations"):
            self.assertIn(text, runbook, text)
        order = [raw.index(text) for text in (
            "stop isadoraair-analyze.path isadoraair-analyze.timer", "is-active isadoraair-analyze.service",
            "stop isadoraair-analyze.service", "TrackAnalysisJob", "## 2. Install and verify",
            "start isadoraair-analyze.path isadoraair-analyze.timer", "## 4. Qualification", "## 5. Recovery")]
        self.assertEqual(order, sorted(order))
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)
