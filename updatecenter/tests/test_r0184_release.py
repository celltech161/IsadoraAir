"""Immutable r0184 release contract: media review by an operator, from r0183."""

import hashlib
import json
import re
import subprocess
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone

from . import test_r0183_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0183 release commit (published main).
R0183 = "c8eda757fae7b33c23ca850fb9c2ed929b8d4560"
R0183_TREE = "ad24d23c0ad3bfdc6ea97769175227a7c424b800"
# The independently reviewed commits, newest first. The first is the accepted candidate: the direct parent.
REVIEWED = ("85990bb3245d96cabe2d78b090f56ba925cc7052",
            "49a8d92f5cbe7980572cd5d72c3b70a24b3acfb7",
            "73f61d0334ce5ef31e4001e227975b503b791c57",
            "b69f39ef8eb4487f0bfee42c72c8719e9d1e0969",
            "8bf059c80817a920df5638ca225f8199db4d37b7",
            "cc2fdbed0ca96744768fbedb0192c5e34361fa5c",
            "d5b73152862722333a5b1a3f50e82ea5345c98b7",
            "72b839fbd86d683fc47f64287621eff4429c2e92",
            "7cc0c867b65f96086db7168eb767af0bd5860235",
            "16dd27074ce286da2ab3e858f2fc4ba342605d05")
ACCEPTED_TREE = "fba07fbc09c79dfea5615f1ebf82ed0ab7194cfa"
MIGRATION = "library.0116_media_review"
MANIFEST = "deploy/releases/r0184.json"
NOTES, RUNBOOK = "docs/releases/r0184.md", "docs/releases/r0184_installation.md"
RELEASE_FILES = {MANIFEST, NOTES, RUNBOOK, "updatecenter/tests/test_r0184_release.py"}
#: Every file outside documentation and tests that differs from r0183.
PRODUCT = {
    "M library/admin.py",
    "A library/migrations/0116_media_review.py",
    "M library/models.py",
    "M library/services/analysis_worker.py",
    "M library/services/media_gst_probe.py",
    "M library/services/media_relocation.py",
    "A library/services/media_review.py",
    "A library/services/playback_checks.py",
    "M library/services/track_bulk_edit.py",
    "A library/templates/library/_media_review.html",
    "M library/templates/library/reconciliation.html",
    "M library/templates/library/track_detail.html",
    "M library/urls.py",
    "M library/views.py",
}
RESTARTS = ("isadoraair-gunicorn",)
TABLES = ("library_mediareview", "library_trackplaybackcheck")
# Migrations introduced by later releases. They are not part of r0184's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0117_media_remediation"), ("library", "0118_recurring_deliveries"),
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


class R0184ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0183_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0183}^{{tree}}"), R0183_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0183]
        self.assertEqual(git("rev-list", "--parents", f"{R0183}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_four_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0183, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0184_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 185)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0183", R0183), ("r0184", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0184")
        self.assertEqual(installed_release_id(R0183), "r0183")
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0183, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_the_migration_and_one_restart(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0184", "r0183", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0183")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0183,
        )), [])

    def test_trusted_plan_restarts_only_gunicorn_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0183, "r0184", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0183", R0183, self.release, ("r0184",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})     # none needed
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0183, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0183}:{path}"), path)

    def test_the_migration_only_creates_two_tables(self):
        migration = self.blob("library/migrations/0116_media_review.py")
        self.assertEqual(re.findall(r"migrations\.([A-Z]\w+)\(", migration), ["CreateModel", "CreateModel"])
        self.assertEqual(migration.count("db_constraint=False"), 2)

    def test_the_other_services_use_nothing_that_changed(self):
        """Why Gunicorn alone is restarted. The analyzer starts anew for each run; the probe is a program of its own."""
        self.assertEqual(git("diff", "--name-only", R0183, self.release, "--", "library/services/engine.py",
                             "library/services/media_health.py", "library/services/media_publication.py", "library/management", "isadoraair",
                             "active_messages", "aircheck", "monitoring", "rbds", "encoders", "weather", "road_conditions", "schedule"), "")
        users = git("grep", "-lE", "media_review|playback_checks|MediaReview|TrackPlaybackCheck", self.release, "--", "*.py", ":!docs",
                    ":(exclude,glob)**/tests/**").replace(f"{self.release}:", "").splitlines()
        self.assertEqual(set(users), {
            "library/admin.py", "library/migrations/0116_media_review.py", "library/models.py", "library/urls.py", "library/views.py",
            "library/services/analysis_worker.py", "library/services/media_relocation.py", "library/services/media_review.py",
            "library/services/playback_checks.py", "library/services/track_bulk_edit.py"})
        self.assertEqual(json.loads(self.raw)["services_requiring_restart"], list(RESTARTS))

    def test_only_a_decision_changes_ready_to_air_and_nothing_starts_an_analysis(self):
        review = self.blob("library/services/media_review.py")
        self.assertEqual(len(re.findall(r"ready2air\s*=(?!=)|update\([^)]*ready2air", review.split("def _record(")[0])), 0)
        for path in ("library/services/media_review.py", "library/services/playback_checks.py"):
            self.assertNotRegex(self.blob(path), r"analysis_jobs\.request|analysis_requested_at\s*=|filepath\s*=[^=]", path)

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        raw = self.blob(RUNBOOK)
        runbook = " ".join(raw.replace("**", "").split())
        for text in (notes, runbook):
            for needle in (R0183, MIGRATION, "does not restart the audio engine"):
                self.assertIn(needle, text)
        for text in ("Existing suspect media stays eligible for broadcast", "Technical findings alone never withdraw approval",
                     "An explicit operator hold is the only hold", "Loaded and playing decks are never interrupted",
                     "An acceptance does not erase or improve a finding", "Until r0185", "are not in the list", "FLAC-G/FLAC-J",
                     "sound effects cart", "no migration authorization is needed", "30-minute fallback timer"):
            self.assertIn(text, notes, text)
        for text in ("Each station needs its own authorization", "Updates go forward only", "finish with both started again",
                     "This does not stop an analysis that is running", "Do not start the Update Center job until this prints `inactive`",
                     "must still print `inactive`", "[X] 0116_media_review", "only Gunicorn has a new PID", "Check on-air playback",
                     "Ready to Air is as before, and there is no hold", "no bulk decisions, no quarantine, no repair, and no reanalysis",
                     "do not reverse the migration", "If the list is empty"):
            self.assertIn(text, runbook, text)
        panel = self.blob("library/templates/library/_media_review.html")
        for text in ("Check on-air playback", "Check media integrity again", "Accept as-is…", "Hold: needs repair or replacement…", "Release hold…"):
            self.assertIn(text, panel, text)
        order = [raw.index(text) for text in (
            "stop isadoraair-analyze.path isadoraair-analyze.timer", "is-active isadoraair-analyze.service",
            "stop isadoraair-analyze.service", "TrackAnalysisJob", "## 2. Install and verify", "showmigrations library",
            "start isadoraair-analyze.path isadoraair-analyze.timer", "## 4. Qualification", "## 5. Recovery")]
        self.assertEqual(order, sorted(order))
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)


class R0184MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_changes_no_track(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0183, "r0184", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        node = tuple(MIGRATION.split(".", 1))
        baseline = sorted(set(leaves) - {node, *LATER_MIGRATIONS} | {("library", "0115_analysis_config_graduation")})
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
            before = list(tracks.order_by("pk").values()), list(jobs.order_by("pk").values())
            raw = build_probe_payload(release_id="r0184", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0184.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((MIGRATION, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] == MIGRATION],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            operations = probe["plan"][0]["operations"]
            self.assertEqual([(entry["operation"], entry["classification"]) for entry in operations],
                             [("CreateModel", "additive"), ("CreateModel", "additive")])
            self.assertEqual((probe["manual_operations"], probe["conflicts"]), ([], {}))
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(list(verifier._validate_target_schema(
                plan, probe, current, "r0184-fixture", migration_already_started=False, trusted_tip=release,
            )), [MIGRATION])
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            MigrationExecutor(connection).migrate(leaves)
            # No Track and no job changed, also not the failed one, and nobody decided anything.
            self.assertEqual((list(tracks.order_by("pk").values()), list(jobs.order_by("pk").values())), before)
            with connection.cursor() as cursor:
                for table in TABLES:
                    cursor.execute(f"SELECT count(*) FROM {table}")
                    self.assertEqual(cursor.fetchone(), (0,), table)
            # A service still running r0183 goes on: its own models write and delete Tracks.
            self.assertEqual(tracks.filter(pk=rows[1].pk).update(ready2air=True), 1)
            tracks.filter(pk=rows[2].pk).delete()
            tracks.create(title="Later", artist=artist, category=category, filepath="/nonexistent/later.flac", ready2air=True)
            final = build_probe_payload(release_id="r0184", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [MIGRATION, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
