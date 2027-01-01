"""Immutable r0176 release contract: automatic Cue Out, off by default, from r0175."""

import hashlib
import json
import re
import subprocess
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

from . import test_r0175_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0175 release commit (published main).
R0175 = "4f9c883e7a4b23dc15f317d4f58d41a3b0deae58"
R0175_TREE = "8924600608c8782ccd77f64ffcf34146a23c5b91"
# The accepted commits carried onto r0175 (reviewed as 8a53201..eb04946), then the correction its review asked for: the parent.
CARRIED = (
    "21389aa38fde4e1c68ee805ea87817909fd5297e",
    "b7810776f2a47e73422d064a009bea5db30298f4",
    "fbc8cd3cecb3c6922e2272e02ceb8e48242ed458",
    "e11c6507e6e7278bcd5f5f8eb7804f83e2e37ea4",
    "621afcfb11e9b27d62761e4150326b0abc1b2fb3",
)
CORRECTION = "bd096571295142b95e530b377d7d79eeb75ab4fc"
CORRECTION_TREE = "0102cdccdc785bb75c1e6be01ae042731d0981a5"
MIGRATION = "library.0113_automatic_cue_out"
MANIFEST = "deploy/releases/r0176.json"
NOTES, RUNBOOK = "docs/releases/r0176.md", "docs/releases/r0176_installation.md"
RELEASE_FILES = {MANIFEST, NOTES, RUNBOOK, "updatecenter/tests/test_r0176_release.py"}
#: Every file outside documentation and tests that differs from r0175.
PRODUCT = {
    "M library/admin.py", "M library/management/commands/analyze_tracks.py", "A library/migrations/0113_automatic_cue_out.py",
    "M library/models.py", "M library/services/analysis_jobs.py", "M library/services/analysis_worker.py",
    "M library/services/audio_identity.py", "M library/services/cue_markers.py", "A library/services/cue_out.py",
    "M library/services/media_publication.py", "M library/services/stereo_analysis.py",
    "M library/templates/library/categories.html", "M library/templates/library/track_detail.html", "M library/views.py",
}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-active-message-worker")
# Migrations introduced by later releases. They are not part of r0176's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0114_hour_refill_swap_and_arming"), ("library", "0115_analysis_config_graduation"), ("library", "0116_media_review"), ("library", "0117_media_remediation"), ("library", "0118_recurring_deliveries"),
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


class R0176ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0175_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0175}^{{tree}}"), R0175_TREE)
        self.assertEqual(git("rev-parse", f"{CORRECTION}^{{tree}}"), CORRECTION_TREE)
        line = [self.release, CORRECTION, *CARRIED, R0175]
        self.assertEqual(git("rev-list", "--parents", f"{R0175}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_four_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(CORRECTION, self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0175, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0176_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 177)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0175", R0175), ("r0176", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0176")
        self.assertEqual(installed_release_id(R0175), "r0175")
        for commit in (*CARRIED, CORRECTION):
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0175, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_the_migration_and_two_restarts(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0176", "r0175", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0175")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0175,
        )), [])

    def test_trusted_plan_restarts_the_two_services_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0175, "r0176", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0175", R0175, self.release, ("r0176",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0175, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0175}:{path}"), path)

    def test_playout_and_scheduling_know_nothing_of_the_feature(self):
        self.assertEqual(git("diff", "--name-only", R0175, self.release, "--", "library/management/commands/run_engine.py",
                             "isadoraair", "aircheck", "active_messages", "rbds", "encoders", "road_conditions", "weather"), "")
        # Playout and scheduling do not read the new measurement or settings.
        users = git("grep", "-lE", r"cue_out_mode|cue_out_threshold|services\.cue_out|import .*cue_out|restates_cue_out",
                    self.release, "--", "*.py", ":!docs", ":(exclude,glob)**/tests/**").splitlines()
        self.assertEqual({line.partition(":")[2] for line in users} - {line[2:] for line in PRODUCT}, set())

    def test_automatic_cue_out_is_off_by_default(self):
        migration = self.blob("library/migrations/0113_automatic_cue_out.py")
        self.assertEqual(migration.count("migrations.AddField("), 4)
        self.assertEqual(re.findall(r"migrations\.([A-Z]\w+)\(", migration), ["AddField"] * 4)
        self.assertIn("default='off'", migration)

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
            for needle in (R0175, MIGRATION, "does not restart the audio engine", "WRJE", "Active Message worker"):
                self.assertIn(needle, text)
        self.assertIn("Automatic Cue Out is Off after the update", notes)
        self.assertIn("Every Track still plays to the end of its file", notes)
        for text in ("needs its own authorization", "Updates go forward only", "finish with both started again",
                     "do not reverse the migration", "Do not reanalyze the whole library",
                     "none scheduled to start within 30 minutes"):
            self.assertIn(text, runbook, text)
        order = [raw.index(text) for text in (
            "stop isadoraair-analyze.path isadoraair-analyze.timer", "## 2. Install and verify",
            "start isadoraair-analyze.path isadoraair-analyze.timer", "restart isadoraair-manual-aircheck.service",
            "## 5. Qualification", "## 6. Recovery")]
        self.assertEqual(order, sorted(order))
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)


class R0176MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_leaves_the_settings_as_they_were(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0175, "r0176", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        node = tuple(MIGRATION.split(".", 1))
        baseline = sorted(set(leaves) - {node, *LATER_MIGRATIONS} | {("library", "0112_trackintegritycheck")})
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            config, _ = apps.get_model("library", "AnalysisConfig").objects.get_or_create(pk=1)
            kind, _ = apps.get_model("library", "CategoryKind").objects.get_or_create(code="music", defaults={"name": "Music"})
            category = apps.get_model("library", "Category").objects.create(code="Example", name="Example", kind=kind)
            before = {model: apps.get_model("library", model).objects.filter(pk=pk).values().get()
                      for model, pk in (("AnalysisConfig", config.pk), ("Category", category.pk))}
            raw = build_probe_payload(release_id="r0176", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0176.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((MIGRATION, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] == MIGRATION],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            operations = probe["plan"][0]["operations"]
            self.assertEqual([(entry["operation"], entry["classification"]) for entry in operations],
                             [("AddField", "additive")] * 4)
            self.assertEqual((probe["manual_operations"], probe["conflicts"]), ([], {}))
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(list(verifier._validate_target_schema(
                plan, probe, current, "r0176-fixture", migration_already_started=False, trusted_tip=release,
            )), [MIGRATION])
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            MigrationExecutor(connection).migrate(leaves)
            # What a service still running r0175 reads and writes: its own columns, through its own models.
            for model, row in before.items():
                old = apps.get_model("library", model).objects
                self.assertEqual(old.filter(pk=row["id"]).values().get(), row)
                self.assertEqual(old.filter(pk=row["id"]).update(**{k: v for k, v in row.items() if k != "id"}), 1)
            apps.get_model("library", "Category").objects.create(code="Later", name="Later", kind=kind)
            with connection.cursor() as cursor:
                cursor.execute("SELECT cue_out_mode, cue_out_threshold_db FROM library_analysisconfig")
                self.assertEqual(cursor.fetchall(), [("off", -90.0)])
                cursor.execute("SELECT DISTINCT cue_out_mode_override, cue_out_threshold_db_override FROM library_category")
                self.assertEqual(cursor.fetchall(), [(None, None)])
            final = build_probe_payload(release_id="r0176", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [MIGRATION, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
