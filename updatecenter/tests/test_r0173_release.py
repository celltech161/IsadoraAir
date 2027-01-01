"""Immutable r0173 release contract: media integrity on Track Detail, from r0172."""

import ast
import hashlib
import json
import re
import subprocess
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone

from . import test_r0172_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0172 release commit (published main).
R0172 = "77131d269c28fcb9cc9bf90ea2defa673af98c1d"
R0172_TREE = "248e8e470425956bf395c37cdd474aa20d61c830"
FEATURE = "b9e80a846c68ad259e87e8e90ff648276b1385f5"
# The accepted candidate, and the separate presentation of the three answers that its review asked for: the parent.
ACCEPTED = "535bb6bac70b27723d50ae1371dab2afd28d0c07"
ACCEPTED_TREE = "de34c15fee01893c167f68192143778bba8137f4"
PRESENTATION = "df45c9f4b6ba1abb66eea1aa4bab1c779c1896e4"
PRESENTATION_TREE = "5724d9c3109713248b4e1204e721bebebd09d209"
PRESENTATION_PRODUCT = {"library/services/integrity_checks.py", "library/templates/library/track_detail.html"}
MANIFEST = "deploy/releases/r0173.json"
NOTES, RUNBOOK = "docs/releases/r0173.md", "docs/releases/r0173_installation.md"
RELEASE_FILES = {MANIFEST, NOTES, RUNBOOK, "updatecenter/tests/test_r0173_release.py"}
#: Every file outside documentation and tests that differs from r0172.
PRODUCT = {
    "A library/migrations/0112_trackintegritycheck.py", "M library/models.py", "M library/services/analysis_jobs.py",
    "M library/services/analysis_worker.py", "A library/services/integrity_checks.py",
    "M library/services/media_integrity.py", "M library/templates/library/categories.html",
    "M library/templates/library/track_detail.html", "M library/urls.py", "M library/views.py",
}
MIGRATION = "library.0112_trackintegritycheck"
RESTARTS = ("isadoraair-gunicorn",)
TABLE = "library_trackintegritycheck"
# Migrations introduced by later releases. They are not part of r0173's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0113_automatic_cue_out"), ("library", "0114_hour_refill_swap_and_arming"), ("library", "0115_analysis_config_graduation"), ("library", "0116_media_review"), ("library", "0117_media_remediation"), ("library", "0118_recurring_deliveries"),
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


class R0173ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0172_through_the_accepted_commits(self):
        self.assertEqual(git("rev-list", "-1", "--parents", self.release).split(), [self.release, PRESENTATION])
        for commit, tree in ((R0172, R0172_TREE), (ACCEPTED, ACCEPTED_TREE), (PRESENTATION, PRESENTATION_TREE)):
            self.assertEqual(git("rev-parse", f"{commit}^{{tree}}"), tree, commit)
        self.assertEqual(git("rev-list", f"{R0172}..{self.release}").splitlines(),
                         [self.release, PRESENTATION, ACCEPTED, FEATURE])
        self.assertEqual(git("rev-list", "--merges", f"{R0172}..{self.release}"), "")      # GitHub rule on main

    def test_the_release_is_the_accepted_product_its_presentation_and_four_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        product = (".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**", f":!{MANIFEST}")
        self.assertEqual(changes(PRESENTATION, self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(ACCEPTED, PRESENTATION, *product), {f"M {path}" for path in PRESENTATION_PRODUCT})
        self.assertEqual(changes(R0172, self.release, *product), PRODUCT)

    def test_chain_identifies_r0173_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 174)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0172", R0172), ("r0173", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0173")
        self.assertEqual(installed_release_id(R0172), "r0172")
        for commit in (FEATURE, ACCEPTED, PRESENTATION):
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0172, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_the_migration_and_gunicorn_only(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0173", "r0172", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0172")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0172,
        )), [])

    def test_trusted_plan_restarts_gunicorn_only_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0172, "r0173", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0172", R0172, self.release, ("r0173",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0172, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")
        self.assertIn("OnUnitActiveSec=1min", self.blob("deploy/isadoraair-analyze.timer"))

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0172}:{path}"), path)

    def test_no_service_that_keeps_running_needs_the_new_modules(self):
        # The engine, recorder and message worker keep r0172's modules; without a database-level foreign key they can
        # still delete a Track. Only Gunicorn and the analyzer, which starts as its own process, use the checks.
        users = git("grep", "-lE", r"integrity_checks|TrackIntegrityCheck", self.release, "--", "*.py",
                    ":(exclude,glob)**/tests/**")
        self.assertEqual({line.removeprefix(f"{self.release}:") for line in users.splitlines()}, {
            "library/views.py", "library/models.py", "library/migrations/0112_trackintegritycheck.py",
            "library/services/analysis_jobs.py", "library/services/analysis_worker.py",
            "library/services/integrity_checks.py", "library/services/media_integrity.py"})
        self.assertIn("('track', models.OneToOneField(db_constraint=False",
                      self.blob("library/migrations/0112_trackintegritycheck.py"))

    def test_the_integrity_algorithms_are_unchanged(self):
        self.assertEqual(git("diff", "--name-only", R0172, self.release, "--", "library/services/media_structure.py",
                             "library/services/audio_identity.py", "library/services/stereo_analysis.py",
                             "library/services/cue_markers.py", "library/services/waveform_cache.py"), "")
        # The service itself: only its module docstring.
        def code(commit):
            tree = ast.parse(git("show", f"{commit}:library/services/media_integrity.py"))
            return ast.dump(ast.Module(tree.body[1:], []))
        self.assertEqual(code(R0172), code(self.release))

    def test_global_analysis_default_is_unchanged(self):
        self.assertEqual(git("diff", "--name-only", R0172, self.release, "--", "isadoraair/settings.py",
                             "library/services/analysis_backend.py"), "")

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        raw = self.blob(RUNBOOK)
        runbook = " ".join(raw.replace("**", "").split())
        for text in (notes, runbook):
            for needle in (R0172, MIGRATION, "does not restart the audio engine", "WRJE"):
                self.assertIn(needle, text)
        self.assertIn("Checks only report", notes)
        for text in ("needs its own authorization", "Updates go forward only", "do not reverse the migration",
                     "finish with both started again", "no email or SMS", "Do not reanalyze or check the whole library"):
            self.assertIn(text, runbook, text)
        order = [raw.index(text) for text in (
            "stop isadoraair-analyze.path isadoraair-analyze.timer", "## 2. Install and verify",
            "start isadoraair-analyze.path isadoraair-analyze.timer", "## 4. Qualification", "## 5. Recovery")]
        self.assertEqual(order, sorted(order))
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)


class R0173MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_leaves_the_library_as_it_was(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0172, "r0173", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        node = tuple(MIGRATION.split(".", 1))
        baseline = sorted(set(leaves) - {node, *LATER_MIGRATIONS} | {("library", "0111_trackanalysisjob")})
        try:
            executor.migrate(baseline)
            self.assertNotIn(TABLE, connection.introspection.table_names())
            apps = executor.loader.project_state(baseline).apps
            artist = apps.get_model("library", "Artist").objects.create(name="Example")
            asked = timezone.now()
            old = apps.get_model("library", "Track").objects.create(
                filepath="/srv/example/song.flac", filename="song.flac", title="Song", artist=artist,
                next_start_seconds=180.5, analysis_requested_at=asked)
            raw = build_probe_payload(release_id="r0173", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0173.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((MIGRATION, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] == MIGRATION],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            operations = probe["plan"][0]["operations"]
            self.assertEqual({operation["operation"] for operation in operations} - {"AddIndex"}, {"CreateModel"})
            self.assertTrue(all(operation["classification"] == "additive" for operation in operations))
            self.assertEqual((probe["manual_operations"], probe["conflicts"]), ([], {}))
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(list(verifier._validate_target_schema(
                plan, probe, current, "r0173-fixture", migration_already_started=False, trusted_tip=release,
            )), [MIGRATION])
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            migrated = MigrationExecutor(connection).migrate(leaves).apps
            self.assertIn(TABLE, connection.introspection.table_names())
            with connection.cursor() as cursor:
                relations = connection.introspection.get_relations(cursor, TABLE)
            self.assertNotIn("track_id", relations)                 # an older process can still delete a Track
            self.assertEqual(migrated.get_model("library", "TrackIntegrityCheck").objects.count(), 0)
            track = migrated.get_model("library", "Track")
            kept = track.objects.get(pk=old.pk)
            self.assertEqual((kept.next_start_seconds, kept.analysis_requested_at), (180.5, asked))
            final = build_probe_payload(release_id="r0173", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [MIGRATION, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
