"""Immutable r0180 release contract: analysis settings in Django Admin, from r0179."""

import hashlib
import json
import re
import subprocess
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

from . import test_r0179_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0179 release commit (what both stations run) and the authorization commit after it (published main).
R0179 = "519671f2fd7d817e1c7217c8b21092f816c12a0b"
R0179_TREE = "bd25bab9c815fe775dd5b875b08d504b2dd1e15c"
R0179_AUTHORIZATION = "8859c04c1f20e3745b53f823c80b95a65e5a46e5"
COMPANION = "deploy/migration_authorizations/r0179.json"
# The independently reviewed commits, newest first. The first is the accepted candidate: the direct parent.
REVIEWED = ("8180b779657f6260c3a74e774731533caa4010fc", "575377563b4a79f8bba173611f785dc58c166ede")
ACCEPTED_TREE = "f945f9cd6273e45381a49d7a0c743213a9848799"
MIGRATION = "library.0115_analysis_config_graduation"
MANIFEST = "deploy/releases/r0180.json"
NOTES, RUNBOOK = "docs/releases/r0180.md", "docs/releases/r0180_installation.md"
RELEASE_FILES = {MANIFEST, NOTES, RUNBOOK, "updatecenter/tests/test_r0180_release.py"}
#: Every file outside documentation and tests that differs from r0179.
PRODUCT = {
    "M library/admin.py", "M library/management/commands/analyze_tracks.py", "A library/migrations/0115_analysis_config_graduation.py",
    "M library/models.py", "M library/services/analysis_backend.py", "M library/services/analysis_jobs.py",
    "M library/services/analysis_worker.py", "M library/services/engine.py", "M library/services/playout_end.py",
}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine", "isadoraair-active-message-worker")
# Migrations introduced by later releases. They are not part of r0180's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0116_media_review"), ("library", "0117_media_remediation"), ("library", "0118_recurring_deliveries"),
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


class R0180ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0179_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0179}^{{tree}}"), R0179_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0179_AUTHORIZATION, R0179]
        self.assertEqual(git("rev-list", "--parents", f"{R0179}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_four_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0179, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}", f":!{COMPANION}"), PRODUCT)

    def test_chain_identifies_r0180_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 181)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0179", R0179), ("r0180", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0180")
        self.assertEqual(installed_release_id(R0179), "r0179")
        for commit in (*REVIEWED, R0179_AUTHORIZATION):
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0179_AUTHORIZATION, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_the_migration_and_three_restarts(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0180", "r0179", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0179")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0179,
        )), [])

    def test_trusted_plan_restarts_the_three_services_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0179, "r0180", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0179", R0179, self.release, ("r0180",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})     # none needed
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0179, self.release, "--", "deploy", f":!{MANIFEST}", f":!{COMPANION}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0179}:{path}"), path)

    def test_the_environment_settings_and_their_safe_defaults_remain(self):
        self.assertEqual(git("diff", "--name-only", R0179, self.release, "--", "isadoraair", "library/management/commands/run_engine.py",
                             "aircheck", "active_messages", "rbds", "encoders", "road_conditions", "weather", "schedule"), "")
        text = self.blob("isadoraair/settings.py")
        self.assertRegex(text, r"PLAYOUT_CUE_OUT_ENABLED = config\(\s*['\"]PLAYOUT_CUE_OUT_ENABLED['\"], default=False, cast=bool\)")
        self.assertRegex(text, r"TRACK_ANALYSIS_BACKEND = config\(\s*['\"]TRACK_ANALYSIS_BACKEND['\"], default=['\"]legacy['\"]\)")

    def test_the_migration_adds_two_settings_that_follow_the_environment(self):
        migration = self.blob("library/migrations/0115_analysis_config_graduation.py")
        self.assertEqual(re.findall(r"migrations\.([A-Z]\w+)\(", migration), ["AddField", "AddField", "AlterField"])
        self.assertEqual(migration.count("default='follow'"), 2)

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
            for needle in (R0179, MIGRATION, "the program is interrupted briefly", "Active Message worker",
                           "Follow legacy configuration", "TRACK_ANALYSIS_BACKEND", "PLAYOUT_CUE_OUT_ENABLED"):
                self.assertIn(needle, text)
        for text in ("Each station's present behavior", "Active Message publication tests cannot run", "--require-backend",
                     "30-minute fallback timer"):
            self.assertIn(text, notes)
        for text in ("Each station needs its own authorization", "Updates go forward only", "finish with both started again",
                     "do not reverse the migration", "Do not reanalyze the whole library", "Leave both `.env` lines in place",
                     "none scheduled to start within 30 minutes", "Choose D4-P and Enabled", "`True admin`"):
            self.assertIn(text, runbook, text)
        order = [raw.index(text) for text in (
            "stop isadoraair-analyze.path isadoraair-analyze.timer", "## 2. Install and verify",
            "start isadoraair-analyze.path isadoraair-analyze.timer", "restart isadoraair-manual-aircheck.service",
            "## 5. Move to Admin control", "## 6. Acceptance", "## 7. Turning it back")]
        self.assertEqual(order, sorted(order))
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)


class R0180MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_leaves_the_settings_as_they_were(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0179, "r0180", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        node = tuple(MIGRATION.split(".", 1))
        baseline = sorted(set(leaves) - {node, *LATER_MIGRATIONS} | {("library", "0114_hour_refill_swap_and_arming")})
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            config, _ = apps.get_model("library", "AnalysisConfig").objects.get_or_create(pk=1)
            kind, _ = apps.get_model("library", "CategoryKind").objects.get_or_create(code="music", defaults={"name": "Music"})
            category = apps.get_model("library", "Category").objects.create(code="Example", name="Example", kind=kind)
            before = {model: apps.get_model("library", model).objects.filter(pk=pk).values().get()
                      for model, pk in (("AnalysisConfig", config.pk), ("Category", category.pk))}
            raw = build_probe_payload(release_id="r0180", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0180.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((MIGRATION, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] == MIGRATION],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            operations = probe["plan"][0]["operations"]
            self.assertEqual([(entry["operation"], entry["classification"]) for entry in operations],
                             [("AddField", "additive"), ("AddField", "additive"), ("AlterField", "additive")])
            self.assertEqual((probe["manual_operations"], probe["conflicts"]), ([], {}))
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(list(verifier._validate_target_schema(
                plan, probe, current, "r0180-fixture", migration_already_started=False, trusted_tip=release,
            )), [MIGRATION])
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            MigrationExecutor(connection).migrate(leaves)
            # What a service still running r0179 reads and writes: its own columns, through its own models.
            for model, row in before.items():
                old = apps.get_model("library", model).objects
                self.assertEqual(old.filter(pk=row["id"]).values().get(), row)
                self.assertEqual(old.filter(pk=row["id"]).update(**{k: v for k, v in row.items() if k != "id"}), 1)
            apps.get_model("library", "Category").objects.create(code="Later", name="Later", kind=kind)
            with connection.cursor() as cursor:
                cursor.execute("SELECT track_analysis_backend, cue_out_playout FROM library_analysisconfig")
                self.assertEqual(cursor.fetchall(), [("follow", "follow")])
            final = build_probe_payload(release_id="r0180", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [MIGRATION, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
