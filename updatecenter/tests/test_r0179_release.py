"""Immutable r0179 release contract: Hour Refill general availability, from r0178.

R is one metadata commit on the accepted candidate. C, its direct child, adds only the migration authorization. Assertions
resolve the commits that introduced the manifest and the companion, so later releases cannot redefine r0179.
"""

import hashlib
import json
import re
import subprocess
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TransactionTestCase

from . import test_r0178_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import ExecutionError, Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, migration_authorization, planner
from updatecenter.management.commands import updatecenter_probe as probe_command


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0178 release commit (published main, what both stations run).
R0178 = "ec23a58c6b09fd5b5e27787163b193155ac790dd"
R0178_TREE = "41ea511d02ca116f00234bd54353b789eaa98be6"
# The independently reviewed commits, newest first. The first is the accepted candidate: the direct parent.
REVIEWED = (
    "4845c581ba8b313516861ec4e3fdc23c4ac16ca5",
    "b00736337ba06d65e44df44bc6ae8617a3250a88",
    "b40f74357722e6e57bd414c20768da361f58915f",
    "aa986f3a3c27fb14589516591319db0d52c7472f",
    "1dd6ba0ff4c6abd83a3705a1e96a02d9cf36df35",
    "f692a097bba2a16a602fbcac5bd3906e39bbd639",
    "729c22c74081196ac3fa07401fb6b47154512943",
    "f32e4e704a60f384d0b320bf516c6168dc574b83",
)
ACCEPTED_TREE = "4f7663bce655d017c2017e8399597dd9b232db0e"
MIGRATION = "library.0114_hour_refill_swap_and_arming"
MIGRATION_PATH = "library/migrations/0114_hour_refill_swap_and_arming.py"
MIGRATION_SHA256 = "f28b6a5b06f290f046b64274ec59fb2f5480b4d1f0c31d5f7565547cb178a415"
OPERATIONS = [("AddField", "additive")] * 5 + [
    ("AlterField", "additive"), ("AddField", "additive"), ("AlterField", "additive"),
    ("RemoveConstraint", "manual"), ("AddConstraint", "manual"), ("AddConstraint", "manual"), ("AddConstraint", "manual"),
]
MANUAL = [(8, "RemoveConstraint", "hour_refill_cause_known_type"), (9, "AddConstraint", "hour_refill_cause_known_type"),
          (10, "AddConstraint", "hour_refill_cause_operator_swap_fields"),
          (11, "AddConstraint", "hour_refill_cause_interrupted_fields")]
IDENTITIES = frozenset((MIGRATION, MIGRATION_SHA256, index, operation, "manual") for index, operation, _ in MANUAL)
MANIFEST, COMPANION = "deploy/releases/r0179.json", "deploy/migration_authorizations/r0179.json"
NOTES, RUNBOOK = "docs/releases/r0179.md", "docs/releases/r0179_installation.md"
RELEASE_FILES = {MANIFEST, NOTES, RUNBOOK, "updatecenter/tests/test_r0179_release.py"}
#: Every file outside documentation and tests that differs from r0178.
PRODUCT = {
    "M isadoraair/settings.py", "M library/admin.py", f"A {MIGRATION_PATH}", "M library/models.py",
    "M library/services/engine.py", "A library/services/hour_refill_arming.py", "M library/services/hour_refill_causality.py",
    "M library/services/hour_refill_install.py", "A library/services/hour_refill_interrupted.py",
    "M library/services/hour_refill_projection.py", "M library/services/hour_refill_runner.py",
    "M library/services/hour_refill_status.py", "M library/services/queue_replace.py", "M library/views.py",
}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine")
# Migrations introduced by later releases. They are not part of r0179's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0115_analysis_config_graduation"), ("library", "0116_media_review"), ("library", "0117_media_remediation"), ("library", "0118_recurring_deliveries"),
                    ("library", "0119_upload_history"), ("library", "0120_track_split"),
                    ("library", "0121_integrity_census"), ("library", "0122_waveform_refresh"), ("library", "0123_registration_source"),
                    ("library", "0124_analysis_backend_retired"), ("library", "0125_deleted_track_file"),
                    ("library", "0126_rotation_policy_new_music"), ("library", "0127_default_weight_two"), ("library", "0128_logitem_new_music_selection"),
                    ("library", "0129_hybrid_promotion"))
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)


def introducing(path):
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H", "HEAD", "--", path).splitlines()
    assert len(commits) <= 1, f"{path} introduction commits: {commits!r}"
    return commits[0] if commits else None


def release_identity():
    commit = introducing(MANIFEST)
    assert commit, "r0179 has not been committed"
    return commit


def trusted_tip():
    return introducing(COMPANION) or release_identity()


def trusted_plan(tip):
    units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
    return trusted_release.derive_plan(repository(), tip, R0178, "r0179", known_units=units), units


class R0179ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = git("show", f"{cls.release}:{MANIFEST}") + "\n"
        cls.manifest = json.loads(cls.raw)
        cls.chain = trusted_release.load_chain(repository(), trusted_tip())

    def blob(self, path):
        return git("show", f"{self.release}:{path}")

    def test_history_is_linear_from_r0178_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0178}^{{tree}}"), R0178_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0178]
        self.assertEqual(git("rev-list", "--parents", f"{R0178}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_four_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0178, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0179_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 180)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0178", R0178), ("r0179", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0179")
        self.assertEqual(installed_release_id(R0178), "r0178")
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0178, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_the_migration_and_two_restarts(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0179", "r0178", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0178")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0178,
        )), [])

    def test_trusted_plan_restarts_gunicorn_and_the_engine(self):
        plan, units = trusted_plan(trusted_tip())
        # The station installs the release commit, not the companion at the tip.
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0178", R0178, self.release, ("r0179",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0178, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0178}:{path}"), path)

    def test_only_the_web_application_and_the_engine_use_the_changed_code(self):
        """Why no other service restarts."""
        users = git("grep", "-lE", r"hour_refill_|queue_replace", self.release, "--", "*.py",
                    ":(exclude,glob)**/tests/**", ":(exclude,glob)**/migrations/**").splitlines()
        outside = {line.partition(":")[2] for line in users}
        self.assertEqual({path for path in outside if not path.startswith("library/")},
                         {"webrequests/services.py", "production/management/commands/test_isolation_preflight.py"})  # test tool
        self.assertEqual(git("diff", "--name-only", R0178, self.release, "--", "aircheck", "active_messages", "rbds",
                             "monitoring", "encoders", "webrequests"), "")

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        raw = self.blob(RUNBOOK)
        runbook = " ".join(raw.replace("**", "").split())
        for text in (notes, runbook):
            for needle in (R0178, MIGRATION, "the program is interrupted briefly", "Follow legacy configuration", "WRJE"):
                self.assertIn(needle, text)
        self.assertIn("off after the update", notes)
        self.assertIn("The leftover-time PSA stays off", notes)
        for text in ("needs its own authorization", "Updates go forward only", "do not reverse the migration",
                     "Do not approve it locally", "Do not cut the power, stop the engine or shorten a live hour"):
            self.assertIn(text, runbook, text)
        order = [raw.index(text) for text in ("## 2. Install and verify", "Choose **Allow installation**",
                                              "Check **Song Swap cause**", "Check **Interrupted Playback Recovery cause**",
                                              "install admin 7", "## 5. Turning it off")]
        self.assertEqual(order, sorted(order))
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)


class R0179MigrationAuthorizationTests(SimpleTestCase):
    def test_final_migration_has_exactly_the_four_manual_operations(self):
        self.assertEqual(hashlib.sha256((ROOT / MIGRATION_PATH).read_bytes()).hexdigest(), MIGRATION_SHA256)
        loader = MigrationLoader(None, ignore_no_migrations=True)
        item, = probe_command._serialize_exact_plan(loader, [MIGRATION])
        self.assertEqual((item["migration_file_sha256"], item["dependencies"]),
                         (MIGRATION_SHA256, ["library.0113_automatic_cue_out"]))
        self.assertEqual([(entry["operation"], entry["classification"]) for entry in item["operations"]], OPERATIONS)
        operations = loader.disk_migrations[tuple(MIGRATION.split(".", 1))].operations
        named = [(index, type(operations[index]).__name__,
                  getattr(operations[index], "name", None) or operations[index].constraint.name) for index, _, _ in MANUAL]
        self.assertEqual(named, MANUAL)
        self.assertEqual({operations[index].model_name for index, _, _ in MANUAL}, {"hourrefillcause"})

    def test_companion_authorizes_exactly_those_and_nothing_else(self):
        tip, release = introducing(COMPANION), release_identity()
        if tip is None:
            self.skipTest("C is created only after R is immutable")
        self.assertEqual(git("rev-list", "--parents", "-n", "1", tip).split(), [tip, release])
        self.assertEqual(git("diff", "--name-status", "--no-renames", release, tip), f"A\t{COMPANION}")
        raw = git("show", f"{tip}:{COMPANION}") + "\n"
        record = migration_authorization.parse_companion(raw.encode())
        self.assertEqual(raw, json.dumps(record, indent=2) + "\n")
        manifest = (git("show", f"{release}:{MANIFEST}") + "\n").encode()
        self.assertEqual((record["release_id"], record["target_commit"], record["manifest_sha256"]),
                         ("r0179", release, hashlib.sha256(manifest).hexdigest()))
        self.assertEqual(frozenset(migration_authorization.validate_release_companion(
            ROOT, tip, release_id="r0179", release_commit=release, migrations_required=[MIGRATION])), IDENTITIES)
        plan, _ = trusted_plan(tip)
        self.assertEqual(load_plan_authorizations(repository(), tip, plan), {"r0179": IDENTITIES})
        self.assertEqual(load_plan_authorizations(repository(), release, plan), {})


class R0179MigrationContractTests(TransactionTestCase):
    def test_protected_executor_accepts_the_migration_only_with_the_companion_and_settings_survive(self):
        release, tip = release_identity(), introducing(COMPANION)
        if tip is None:
            self.skipTest("C is created only after R is immutable")
        plan, _ = trusted_plan(tip)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        node = tuple(MIGRATION.split(".", 1))
        baseline = sorted(set(leaves) - {node, *LATER_MIGRATIONS} | {("library", "0113_automatic_cue_out")})
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            # Both stations: master on, Observation only off, all five causes on.
            old = apps.get_model("library", "HourRefillPolicy").objects
            old.all().delete()
            old.create(pk=1, enabled=True, dry_run_only=False, capture_request_substitution=True, capture_operator_eject=True,
                       capture_start_next=True, capture_automatic_skip=True, capture_media_failure=True)
            before = old.filter(pk=1).values().get()
            raw = probe_command.build_probe_payload(release_id="r0179", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            # The probe describes the whole checkout, which may be newer than r0179.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((MIGRATION, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] == MIGRATION],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            self.assertEqual([(entry["operation_index"], entry["operation"]) for entry in probe["manual_operations"]],
                             [(index, operation) for index, operation, _ in MANUAL])
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repository()
            verifier.store = Mock()
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None

            def validate(trusted):
                return list(verifier._validate_target_schema(plan, probe, current, "r0179-fixture",
                                                             migration_already_started=False, trusted_tip=trusted))
            with self.assertRaises(ExecutionError) as refused:
                validate(release)
            self.assertEqual(refused.exception.classification, "MIGRATION_OPERATION_MANUAL")
            verifier.approval_store.reset_mock()
            self.assertEqual(validate(tip), [MIGRATION])
            self.assertEqual(verifier.last_authorization_source, "central")
            verifier.approval_store.find.assert_not_called()

            MigrationExecutor(connection).migrate(leaves)
            # What a process still running r0178 reads and writes: its own columns, through its own models.
            self.assertEqual(old.filter(pk=1).values().get(), before)
            self.assertEqual(old.filter(pk=1).update(**{k: v for k, v in before.items() if k != "id"}), 1)
            with connection.cursor() as cursor:
                cursor.execute("SELECT install_arming, capture_operator_swap, capture_interrupted_playback "
                               "FROM library_hourrefillpolicy")
                self.assertEqual(cursor.fetchall(), [("legacy", False, False)])
            final = probe_command.build_probe_payload(release_id="r0179", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [MIGRATION, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
