"""Immutable r0163 release contract: the consolidated operator-cleanup and Liquidsoap release from r0162."""

import hashlib
import json

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

from . import test_r0160_release as base
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations
from protected_bootstrap.policy import parse_policy_dict
from unittest.mock import Mock

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository = base.ROOT, base.git, base.repository
R0162 = "87dd1f3d38138ea9bff9f6ec2af7b8b4ed40b492"
R0162_TREE = "b29bb7b41bbfcdcc10891fb5dfc54b323daf010a"
OPERATOR = "c1aa48bc0a2172353fc15addda778e7bed481500"
OPERATOR_TREE = "ed3a5d802b61c01de0a1e13af12841033bcdee5b"
# The accepted Liquidsoap commits, as cherry-picked (-x) onto the operator candidate to keep main linear. The
# original SHAs are recorded in the commit trailers; their contents are pinned by the blob ids below.
LIQUIDSOAP = "aeeb438bf50d3fc8d5b59b83296386f7d8967419"
LIQUIDSOAP_RUNTIME = "e111ad6d39cbe072271cb17515e13cd8bea1cfef"
PICK_RUNTIME = "3caf5a2490ea99c8b98fbe3c23dfffa62d1649c3"
IMPLEMENTATION = "c3eccd4bbb8471bcdeb8cb017fac72482d52d927"
IMPLEMENTATION_TREE = "134abbb5231abd58111d6e756bb67ce812df0461"   # identical to the qualified merge tree
LIQUIDSOAP_FILES = {
    "docs/NOW_PLAYING_METADATA.md", "encoders/services/encoder_manager.py", "encoders/services/lkg.py",
    "encoders/tests/test_encoder_manager.py", "encoders/tests/test_now_playing_reader.py",
    "updatecenter/tests/test_r0157_release.py",
}
LIQUIDSOAP_RUNTIME_BLOBS = {
    "encoders/services/encoder_manager.py": "d5477a39ecea9b4eafdf1effc1e52056dfc98f02",
    "encoders/services/lkg.py": "8ee1f27623d22789f254af80c14f30dad927d51e",
}
R0161 = "e8c08ea810718ebb6d054546e8d078b244713855"
MANIFEST = "deploy/releases/r0163.json"
RELEASE_FILES = {
    MANIFEST, "docs/releases/r0163.md", "docs/releases/r0163_installation.md",
    "updatecenter/tests/test_r0163_release.py",
}
MIGRATIONS = ("aircheck.0007_manualrecordingissueacknowledgement", "library.0108_tuneinconfig_api_url")
BASELINE_MIGRATIONS = (("aircheck", "0006_scheduled_recording"), ("library", "0107_remove_track_file_hash"))
# Migrations introduced by later releases. They are not part of r0163's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0109_mediapublicationreceipt"), ("library", "0110_category_analysis_backend"),
                    ("library", "0111_trackanalysisjob"),
                    ("library", "0112_trackintegritycheck"), ("library", "0113_automatic_cue_out"),
                    ("library", "0114_hour_refill_swap_and_arming"), ("library", "0115_analysis_config_graduation"), ("library", "0116_media_review"), ("library", "0117_media_remediation"), ("library", "0118_recurring_deliveries"),
                    ("library", "0119_upload_history"), ("library", "0120_track_split"),
                    ("weather", "0010_weatherconfig_iweather_alerts"),
                    ("weather", "0011_iweather_observations_identity"),
                    ("weather", "0012_weatherconfig_nws_alerts_enabled"),
                    ("weather", "0013_weatherconfig_forecast_music_bed"),
                    ("weather", "0014_weatherconfig_rbds_weather_radiotext"),
                    ("rbds", "0017_alter_rbdsmessage_source_type"),
                    ("library", "0121_integrity_census"), ("library", "0122_waveform_refresh"), ("library", "0123_registration_source"),
                    ("library", "0124_analysis_backend_retired"), ("library", "0125_deleted_track_file"),
                    ("library", "0126_rotation_policy_new_music"), ("library", "0127_default_weight_two"), ("library", "0128_logitem_new_music_selection"),
                    ("library", "0129_hybrid_promotion"))
# Apps whose current leaf is a later release's migration are held at their state before it.
LATER_BASELINE_MIGRATIONS = (("weather", "0009_weatherconfig_alert_sound_trigger_events_and_more"),
                             ("rbds", "0016_rename_dynamic_ps_mode_4"))
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine", "isadoraair-encoders")
RECORDER = "isadoraair-manual-aircheck.service"
RUNTIME_POLICY = "deploy/updater_runtime/protected-policy.json"
SECURE_DEFAULT = "https://air.radiotime.com/Playing.ashx"


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


def active_policy():
    return parse_policy_dict(json.loads(git("show", f"{R0162}:{RUNTIME_POLICY}")), label="generation 16")


class R0163ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = git("show", f"{cls.release}:{MANIFEST}") + "\n"
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.policy = active_policy()
        cls.units = trusted_release.resolve_known_managed_units(active_policy=cls.policy)
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def test_history_is_linear_and_both_accepted_candidates_are_preserved(self):
        self.assertEqual(git("rev-list", "-1", "--parents", self.release).split(), [self.release, IMPLEMENTATION])
        self.assertEqual(git("rev-list", "-1", "--parents", IMPLEMENTATION).split(),
                         [IMPLEMENTATION, PICK_RUNTIME])
        self.assertEqual(git("rev-list", "-1", "--parents", PICK_RUNTIME).split(), [PICK_RUNTIME, OPERATOR])
        for commit, tree in ((R0162, R0162_TREE), (OPERATOR, OPERATOR_TREE), (IMPLEMENTATION, IMPLEMENTATION_TREE)):
            self.assertEqual(git("rev-parse", f"{commit}^{{tree}}"), tree, commit)
        self.assertEqual(git("merge-base", R0162, OPERATOR), R0162)
        git("merge-base", "--is-ancestor", OPERATOR, self.release)
        self.assertEqual(git("rev-list", "--merges", f"{R0162}..{self.release}"), "")      # GitHub rule on main
        self.assertEqual(git("rev-list", "--count", f"{OPERATOR}..{self.release}"), "3")
        self.assertEqual(git("rev-list", "--count", f"{R0162}..{self.release}"), "20")
        # cherry-pick -x trailers keep the accepted originals referenced
        self.assertIn(f"(cherry picked from commit {LIQUIDSOAP_RUNTIME})", git("log", "-1", "--format=%B", PICK_RUNTIME))
        self.assertIn(f"(cherry picked from commit {LIQUIDSOAP})", git("log", "-1", "--format=%B", IMPLEMENTATION))
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", IMPLEMENTATION,
                                 self.release).splitlines()), {f"A\t{path}" for path in RELEASE_FILES})

    def test_integrated_tree_is_exactly_the_operator_candidate_plus_the_accepted_liquidsoap_files(self):
        operator = set(git("diff", "--name-only", R0162, OPERATOR).splitlines())
        liquidsoap = set(git("diff", "--name-only", OPERATOR, IMPLEMENTATION).splitlines())
        integrated = set(git("diff", "--name-only", R0162, IMPLEMENTATION).splitlines())
        self.assertEqual((len(operator), len(liquidsoap), len(integrated)), (37, 6, 43))
        self.assertEqual(liquidsoap, LIQUIDSOAP_FILES)
        self.assertEqual(operator & liquidsoap, set())
        self.assertEqual(integrated, operator | liquidsoap)
        for path in operator:                      # the accepted operator files are byte-identical
            self.assertEqual(git("rev-parse", f"{IMPLEMENTATION}:{path}"), git("rev-parse", f"{OPERATOR}:{path}"), path)
        for path, blob in LIQUIDSOAP_RUNTIME_BLOBS.items():     # the accepted runtime implementation is byte-identical
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), blob, path)

    def test_chain_identifies_r0163_only_at_introduction_and_preserves_historical_blobs(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 164)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0162", R0162), ("r0163", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0163")
        self.assertEqual(installed_release_id(R0162), "r0162")
        for commit in (IMPLEMENTATION, PICK_RUNTIME, OPERATOR):
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations", "docs/releases")
        before = git("ls-tree", "-r", R0162, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] not in RELEASE_FILES], before)

    def test_manifest_matches_migrations_static_and_restart_order(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0163", "r0162", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0162")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility),
                         (MIGRATIONS, "additive"))
        self.assertEqual(tuple(manifest.services_requiring_restart), RESTARTS)
        for order in (planner.RESTART_ORDER, trusted_release.RESTART_ORDER):
            self.assertEqual(tuple(unit for unit in order if unit in RESTARTS), RESTARTS)
        for field in base.EMPTY_FIELDS:
            self.assertEqual(self.manifest[field], [], field)
        for field in set(base.FALSE_FIELDS) - {"collectstatic_required"}:
            self.assertIs(self.manifest[field], False, field)
        self.assertIs(self.manifest["collectstatic_required"], True)
        self.assertIsNone(manifest.protected_runtime)
        self.assertIsNone(manifest.requirements_sha256)
        self.assertEqual(self.raw, json.dumps(self.manifest, indent=2) + "\n")
        self.assertEqual(set(git("diff", "--name-status", R0162, self.release, "--",
                                 ":(glob)**/migrations/**").splitlines()),
                         {f"A\t{app}/migrations/{name}.py" for app, name in (ref.split(".", 1) for ref in MIGRATIONS)})
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0162,
        )), [])

    def test_protected_runtime_units_dependencies_and_recorder_are_unchanged(self):
        self.assertEqual(git("diff", "--name-only", R0162, self.release, "--", "deploy/updater_runtime",
                             "deploy/updater_bootstrap", "deploy/updater_attestations", "requirements.txt",
                             "deploy/*.service", "deploy/*.timer", "deploy/*.socket", "deploy/isadoraair.nginx",
                             "isadoraair/settings.py", "isadoraair/static_storage.py",
                             "isadoraair/static_generations.py", "isadoraair/wsgi.py", ":(glob)updatecenter/*.py",
                             "isadoraair_updater", "protected_bootstrap"), "")
        descriptor = json.loads(git("show", f"{self.release}:deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        policy = self.policy.as_mapping()
        self.assertEqual(policy[RECORDER], "INSTALL_ONLY")
        self.assertEqual([policy[f"{unit}.service"] for unit in RESTARTS], ["ENABLE_NOW"] * 3)
        with self.assertRaises(trusted_release.ReleaseError):      # the recorder can never be given a restart
            trusted_release.parse_manifest(dict(self.manifest, services_requiring_restart=[
                *RESTARTS, "isadoraair-manual-aircheck"]), label=MANIFEST)

    def test_encoder_renderer_format_advances_from_7_to_8(self):
        for commit, version in ((R0162, 7), (self.release, 8)):
            self.assertIn(f"ENCODER_CONFIG_FORMAT_VERSION = {version}",
                          git("show", f"{commit}:encoders/services/lkg.py").splitlines(), commit)

    def test_trusted_plan_requires_restart_gate_and_exact_supported_predecessor(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0162, "r0163", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_release_id, plan.target_commit,
                          plan.releases_in_plan), ("r0162", R0162, "r0163", self.release, ("r0163",)))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), (MIGRATIONS, "additive"))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan.collectstatic_required)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        for field in (*base.EMPTY_FIELDS, "manual_bootstrap_required", "python_requirements_changed", "nginx_changed",
                      "runtime_components_changed", "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)
        for invalid, message in (
            (R0161, "installed release is older than r0163 permits"),
            (IMPLEMENTATION, "live HEAD must exactly equal one independently resolved release commit"),
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(trusted_release.ReleaseError, message):
                trusted_release.derive_plan(self.repo, self.release, invalid, "r0163", known_units=self.units)


class R0163MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_preserves_the_r0162_state(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0162, "r0163", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        target_nodes = {tuple(ref.split(".", 1)) for ref in MIGRATIONS}
        baseline = sorted(set(leaves).difference(target_nodes, LATER_MIGRATIONS).union(
            BASELINE_MIGRATIONS, LATER_BASELINE_MIGRATIONS))
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            apps.get_model("library", "TuneInConfig").objects.update_or_create(pk=1, defaults={
                "station_id": "s1", "partner_id": "pid", "partner_key": "key", "enabled": True,
                "last_pushed_play_event_id": 7,
            })
            raw = build_probe_payload(release_id="r0163", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0163. Everything it plans beyond
            # r0163's own migrations must be exactly the later releases' migrations; r0163's contract is then
            # verified on its own entries.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted(MIGRATIONS + LATER_REFS))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] in MIGRATIONS],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            self.assertEqual(tuple(entry["ref"] for entry in probe["plan"]), MIGRATIONS)
            for entry, expected in zip(probe["plan"], (["CreateModel"], ["AddField"]), strict=True):
                self.assertEqual([operation["operation"] for operation in entry["operations"]], expected)
                self.assertTrue(all(operation["classification"] == "additive" for operation in entry["operations"]))
            self.assertEqual(probe["manual_operations"], [])
            self.assertEqual(probe["conflicts"], {})
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref not in MIGRATIONS}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(verifier._validate_target_schema(
                plan, probe, current, "r0163-fixture", migration_already_started=False, trusted_tip=release,
            ), MIGRATIONS)
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            migrated = MigrationExecutor(connection).migrate(leaves).apps
            config = migrated.get_model("library", "TuneInConfig").objects.get(pk=1)
            self.assertEqual((config.station_id, config.partner_id, config.partner_key, config.enabled,
                              config.last_pushed_play_event_id, config.api_url),
                             ("s1", "pid", "key", True, 7, SECURE_DEFAULT))
            final = build_probe_payload(release_id="r0163", target_commit=release)
            self.assertEqual(final["plan"], [])
            self.assertEqual(final["applied"], sorted(probe["applied"] + list(MIGRATIONS) + list(LATER_REFS)))
        finally:
            MigrationExecutor(connection).migrate(leaves)
