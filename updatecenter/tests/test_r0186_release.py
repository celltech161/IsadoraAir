"""Immutable r0186 release contract: repair and replacement of media, approval policy, On Hold cause, from r0185."""

import contextlib
import hashlib
import io
import json
import re
import subprocess
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from . import test_r0185_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0185 release commit (published main).
R0185 = "69760afc31a2eeafde3cb5cdbe487fcf8e00bb8a"
R0185_TREE = "a3d57334e94cf6d864fd7ba2d4bb7016353e8b86"
# The engineering commits, newest first. The second is the accepted candidate; the first, the direct parent, is the small correction of the
# rule for historical cue points that the acceptance asked for.
REVIEWED = ("9d526f4e453f1c976f0e546d56a971eb4779c0aa",
            "ec0408e906dd6d4dc4db952988675f14f3506398",
            "683ca7cca7448fe869dec1e9dbd5d8249ed7318d",
            "981c9a99b7c7c4d3145e5bcf2f846ff3283dda76")
PARENT_TREE, ACCEPTED_TREE = "add6694d74406add80755114677c70dce63b3f46", "5638d662b825d34326a2e7f2b3471347daeca53c"
#: All that the last correction touched, outside documentation and tests.
CORRECTION = {"library/services/media_remediation.py"}
MIGRATION = "library.0117_media_remediation"
MANIFEST = "deploy/releases/r0186.json"
NOTES = "docs/releases/r0186.md"
GUIDES = {station: f"docs/releases/r0186_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
RELEASE_FILES = {MANIFEST, NOTES, *GUIDES.values(), "updatecenter/tests/test_r0186_release.py"}
#: Every file outside documentation and tests that differs from r0185.
PRODUCT = {
    "M library/admin.py",
    "M library/management/commands/analyze_tracks.py",
    "A library/migrations/0117_media_remediation.py",
    "M library/models.py",
    "M library/services/analysis_jobs.py",
    "M library/services/analysis_worker.py",
    "M library/services/cue_markers.py",
    "M library/services/engine.py",
    "M library/services/hour_refill_causality.py",
    "M library/services/hour_refill_evidence.py",
    "M library/services/hour_refill_install.py",
    "M library/services/hour_refill_projection.py",
    "M library/services/hour_refill_proposal.py",
    "M library/services/hour_refill_runner.py",
    "M library/services/integrity_checks.py",
    "M library/services/media_publication.py",
    "A library/services/media_remediation.py",
    "M library/services/media_repair.py",
    "M library/services/media_review.py",
    "M library/services/tag_edits.py",
    "M library/templates/library/_media_review.html",
    "M library/templates/library/track_detail.html",
    "M library/urls.py",
    "M library/views.py",
}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine")
TABLES = ("library_mediaremediation", "library_mediaadmissionconfig")
# Migrations introduced by later releases. They are not part of r0186's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0118_recurring_deliveries"),
                    ("library", "0119_upload_history"), ("library", "0120_track_split"),
                    ("library", "0121_integrity_census"), ("library", "0122_waveform_refresh"), ("library", "0123_registration_source"),
                    ("library", "0124_analysis_backend_retired"), ("library", "0125_deleted_track_file"),
                    ("library", "0126_rotation_policy_new_music"), ("library", "0127_default_weight_two"), ("library", "0128_logitem_new_music_selection"),
                    ("library", "0129_hybrid_promotion"))
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0186ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0185_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0185}^{{tree}}"), R0185_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), PARENT_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[1]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0185]
        self.assertEqual(git("rev-list", "--parents", f"{R0185}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_five_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0185, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)
        touched = git("diff", "--name-only", REVIEWED[1], REVIEWED[0], "--", ".", ":!docs", ":(exclude,glob)**/tests/**")
        self.assertEqual(set(touched.splitlines()), CORRECTION)

    def test_chain_identifies_r0186_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 187)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0185", R0185), ("r0186", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0186")
        self.assertEqual(installed_release_id(R0185), "r0185")
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0185, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_the_migration_and_two_restarts(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0186", "r0185", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0185")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility),
                         ((MIGRATION,), "additive"))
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0185,
        )), [])

    def test_trusted_plan_restarts_gunicorn_and_the_engine_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0185, "r0186", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0185", R0185, self.release, ("r0186",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})     # none needed
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0185, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0185}:{path}"), path)

    def test_the_services_that_go_on_did_not_change(self):
        """Why the Active Message worker, the Aircheck recorder and Monitoring are not restarted."""
        self.assertEqual(git("diff", "--name-only", R0185, self.release, "--", "active_messages", "aircheck", "monitoring", "rbds",
                             "encoders", "isadoraair", "weather", "spoken"), "")
        users = git("grep", "-lE", "media_remediation|MediaRemediation|MediaAdmissionConfig|swap_audio", self.release, "--", "*.py", ":!docs",
                    ":(exclude,glob)**/tests/**").replace(f"{self.release}:", "").splitlines()
        self.assertTrue(all(path.startswith("library/") for path in users), users)

    def test_only_an_operator_repairs_replaces_holds_or_approves(self):
        body = self.blob("library/services/media_remediation.py")
        self.assertNotRegex(body, r"ready2air\s*=(?!=)|[\"']ready2air[\"']\s*:|Decision\.HELD\s*\)?\.(create|save)")
        callers = git("grep", "-lE", r"request_repair\(|request_replacement\(|request_original\(|media_remediation\.approve\(", self.release, "--",
                      "*.py", ":!docs", ":(exclude,glob)**/tests/**").replace(f"{self.release}:", "").splitlines()
        self.assertEqual(set(callers), {"library/services/media_remediation.py", "library/views.py"})
        models = self.blob("library/models.py")
        self.assertIn("choices=Approval.choices, default=Approval.REPORT", models)
        self.assertIn('choices=HOLD_CHOICES, default="follow", null=True', models)

    def test_the_marker_authority_decides_what_a_cue_point_is(self):
        body = self.blob("library/services/media_remediation.py")
        self.assertIn("any(cue_markers.meaningful(name, row) for name in cue_markers.MARKERS)", body)

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        for text in (R0185, MIGRATION, "Existing suspect media stays eligible for broadcast", "never interrupted", "at least 90 days",
                     "no migration authorization is needed", "Report only is the default", "MP3 has no repair", "30-minute fallback timer",
                     "Active Message worker, the Manual Aircheck recorder and Monitoring", "does not prove that a recording is complete",
                     "recurring deliveries", "BULK_TAGS.md", "Bit Rate in Track Detail"):
            self.assertIn(text.replace("Report only is", "*Report only* is"), notes, text)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                raw = self.blob(path)
                guide = " ".join(raw.replace("**", "").split())
                for text in (R0185, MIGRATION, f"This guide is for {station} only", "needs its own authorization", "the audio engine",
                             "Updates go forward only", "finish with both started again", "This does not stop an analysis that is running",
                             "Do not start the Update Center job until this prints `inactive`", "must still print `inactive`",
                             "[X] 0117_media_remediation", "Gunicorn and the engine have a new PID", "the same held Tracks", "approval: report",
                             "on hold: follow", "*On Hold cause*", "the hold is still there", "hold ends only now", "NOT VERIFIED",
                             "Lossless FLAC repair, if there is a candidate", "Leave *Media Review and Admission* at *Report only*",
                             "Do not check out r0185 by hand", "do not reverse the migration", "following numbered release",
                             "30-minute fallback timer"):
                    self.assertIn(text, guide, text)
                order = [raw.index(text) for text in (
                    "stop isadoraair-analyze.path isadoraair-analyze.timer", "is-active isadoraair-analyze.service",
                    "stop isadoraair-analyze.service", "TrackAnalysisJob", "## 2. Install and verify", "showmigrations library",
                    "start isadoraair-analyze.path isadoraair-analyze.timer", "## 4. Qualification", "## 5. Recovery")]
                self.assertEqual(order, sorted(order))
                for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
                    subprocess.run(["bash", "-n"], input=block, text=True, check=True)
        self.assertIn("damaged MP3 that the operator chose", " ".join(self.blob(GUIDES["WRJE"]).replace("**", "").split()))


class R0186GuideCommandTests(TestCase):
    def test_the_read_only_programs_of_the_guides_run(self):
        """Those that use the new tables cannot run at a station before the update."""
        for path in GUIDES.values():
            raw = git("show", f"{release_identity()}:{path}")
            programs = re.findall(r"<<'EOF'\n(.*?)\nEOF", raw, re.S)
            self.assertEqual(len(programs), 3)
            said = io.StringIO()
            for program in programs:
                with contextlib.redirect_stdout(said):
                    exec(compile(program, path, "exec"), {})
            self.assertIn("approval: report | on hold: follow | operations: 0", said.getvalue())
            self.assertIn("0 found", said.getvalue())


class R0186MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_changes_no_track(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0185, "r0186", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        node = tuple(MIGRATION.split(".", 1))
        baseline = sorted(set(leaves) - {node, *LATER_MIGRATIONS} | {("library", "0116_media_review")})
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            kind, _ = apps.get_model("library", "CategoryKind").objects.get_or_create(code="music", defaults={"name": "Music"})
            category = apps.get_model("library", "Category").objects.create(code="Example", name="Example", kind=kind)
            artist = apps.get_model("library", "Artist").objects.create(name="Example")
            tracks, jobs = apps.get_model("library", "Track").objects, apps.get_model("library", "TrackAnalysisJob").objects
            rows = [tracks.create(title=str(n), artist=artist, category=category, filepath=f"/nonexistent/{n}.flac", ready2air=n != 1)
                    for n in range(3)]
            jobs.create(track=rows[0], state="failed", origin="operator", requested_at=timezone.now(), error_code="undecodable")
            policy = apps.get_model("library", "HourRefillPolicy").objects
            policy.update_or_create(pk=1, defaults={"enabled": True, "capture_automatic_skip": True})
            before = list(tracks.order_by("pk").values()), list(jobs.order_by("pk").values())
            switches = policy.values().get()
            raw = build_probe_payload(release_id="r0186", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0186.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((MIGRATION, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] == MIGRATION],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            operations = probe["plan"][0]["operations"]
            self.assertEqual([(entry["operation"], entry["classification"]) for entry in operations],
                             [("CreateModel", "additive"), ("AddField", "additive"), ("CreateModel", "additive")])
            self.assertEqual((probe["manual_operations"], probe["conflicts"]), ([], {}))
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(list(verifier._validate_target_schema(
                plan, probe, current, "r0186-fixture", migration_already_started=False, trusted_tip=release,
            )), [MIGRATION])
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            MigrationExecutor(connection).migrate(leaves)
            # No Track and no job changed, also not the failed one, and nobody decided anything.
            self.assertEqual((list(tracks.order_by("pk").values()), list(jobs.order_by("pk").values())), before)
            self.assertEqual(policy.values().get(), switches)
            from library.models import HourRefillPolicy
            self.assertEqual(HourRefillPolicy.captures_media_hold(), True)          # it follows Automatic skip
            with connection.cursor() as cursor:
                for table in TABLES:
                    cursor.execute(f"SELECT count(*) FROM {table}")
                    self.assertEqual(cursor.fetchone(), (0,), table)
            # A service still running r0185 goes on: its own models write and delete Tracks.
            self.assertEqual(tracks.filter(pk=rows[1].pk).update(ready2air=True), 1)
            tracks.filter(pk=rows[2].pk).delete()
            tracks.create(title="Later", artist=artist, category=category, filepath="/nonexistent/later.flac", ready2air=True)
            final = build_probe_payload(release_id="r0186", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [MIGRATION, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
