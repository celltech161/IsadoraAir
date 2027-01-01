"""Immutable r0164 release contract: the guarded recurring-media publication core, from r0163."""

import hashlib
import json

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

from . import test_r0163_release as previous
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations
from unittest.mock import Mock

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
R0163 = "8ca1cfc32b47c7e726ace4c1c59b3e6aa47e9421"
R0163_TREE = "bbc32d9193fb071ca079e69cc13c1fd6a0d20c0f"
# The accepted implementation: three commits directly on r0163, independently accepted at its tip.
GUARD = "29e792fe43e649d98dd40a1afb3a6ea47f7d1ef6"
BINDING = "d67218e5d1d4f5f68f31ab8009ffbe05da84707b"
IMPLEMENTATION = "a622cda44a98df66d8144661db3fe966830b15ca"
IMPLEMENTATION_TREE = "1b9e713b65e6de14a9aa8d1f30d30bf9e7f117ef"
# Release preparation: the one test-only correction between the accepted implementation and the release commit.
CORRECTION = "a7b5dc550a9ce0b737f4f3c636f96f11d0bbd799"
CORRECTION_FILES = {"updatecenter/tests/test_r0163_release.py"}
PRODUCT_FILES = {
    "library/management/commands/analyze_tracks.py", "library/management/commands/find_category_drift.py",
    "library/management/commands/fix_unknown_artists.py", "library/management/commands/import_songs.py",
    "library/management/commands/publish_media.py", "library/management/commands/remove_track_file.py",
    "library/management/commands/sync_track_file.py", "library/migrations/0109_mediapublicationreceipt.py",
    "library/models.py", "library/services/cue_markers.py", "library/services/engine.py",
    "library/services/media_publication.py", "library/services/source_paths.py",
    "library/services/waveform_cache.py", "library/tests/test_media_publication.py", "library/views.py",
}
ACCEPTED_BLOBS = {
    "library/migrations/0109_mediapublicationreceipt.py": "b3cecc88eee9f264a5e35245beabfb6352099561",
    "library/services/media_publication.py": "ffb9e5ec7e19f1b2be1588cd7685242f961201bc",
    "library/services/engine.py": "a09aeab91c97180fe87f9a7b638cab4d3a4be997",
}
MANIFEST = "deploy/releases/r0164.json"
RELEASE_FILES = {
    MANIFEST, "docs/releases/r0164.md", "docs/releases/r0164_installation.md",
    "updatecenter/tests/test_r0164_release.py",
}
MIGRATIONS = ("library.0109_mediapublicationreceipt",)
BASELINE_MIGRATIONS = (("library", "0108_tuneinconfig_api_url"),)
# Migrations introduced by later releases. They are not part of r0164's contract and are not applied at its baseline;
# apps whose current leaf is such a migration are held at their state before it.
LATER_MIGRATIONS = (("library", "0110_category_analysis_backend"), ("library", "0111_trackanalysisjob"),
                    ("library", "0112_trackintegritycheck"), ("library", "0113_automatic_cue_out"),
                    ("library", "0114_hour_refill_swap_and_arming"), ("library", "0115_analysis_config_graduation"), ("library", "0116_media_review"), ("library", "0117_media_remediation"), ("library", "0118_recurring_deliveries"),
                    ("weather", "0010_weatherconfig_iweather_alerts"),
                    ("weather", "0011_iweather_observations_identity"),
                    ("weather", "0012_weatherconfig_nws_alerts_enabled"),
                    ("weather", "0013_weatherconfig_forecast_music_bed"),
                    ("weather", "0014_weatherconfig_rbds_weather_radiotext"),
                    ("rbds", "0017_alter_rbdsmessage_source_type"),
                    ("library", "0119_upload_history"), ("library", "0120_track_split"),
                    ("library", "0121_integrity_census"), ("library", "0122_waveform_refresh"), ("library", "0123_registration_source"),
                    ("library", "0124_analysis_backend_retired"), ("library", "0125_deleted_track_file"),
                    ("library", "0126_rotation_policy_new_music"), ("library", "0127_default_weight_two"), ("library", "0128_logitem_new_music_selection"),
                    ("library", "0129_hybrid_promotion"))
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)
LATER_BASELINE_MIGRATIONS = (("weather", "0009_weatherconfig_alert_sound_trigger_events_and_more"),
                             ("rbds", "0016_rename_dynamic_ps_mode_4"))
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine")
NOT_RESTARTED = (
    "isadoraair-manual-aircheck", "isadoraair-encoders", "isadoraair-monitoring", "isadoraair-rbds",
    "isadoraair-spoken-render-worker", "isadoraair-active-message-worker",
)
RECORDER = previous.RECORDER
RUNTIME_POLICY = previous.RUNTIME_POLICY


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


def active_policy():
    return previous.parse_policy_dict(json.loads(git("show", f"{R0163}:{RUNTIME_POLICY}")), label="generation 16")


class R0164ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_and_preserves_the_accepted_implementation(self):
        chain = (self.release, CORRECTION, IMPLEMENTATION, BINDING, GUARD, R0163)
        for child, parent in zip(chain, chain[1:]):
            self.assertEqual(git("rev-list", "-1", "--parents", child).split(), [child, parent], child)
        for commit, tree in ((R0163, R0163_TREE), (IMPLEMENTATION, IMPLEMENTATION_TREE)):
            self.assertEqual(git("rev-parse", f"{commit}^{{tree}}"), tree, commit)
        self.assertEqual(git("rev-list", "--merges", f"{R0163}..{self.release}"), "")      # GitHub rule on main
        self.assertEqual(git("rev-list", "--count", f"{R0163}..{self.release}"), "5")
        self.assertEqual(set(git("diff", "--name-only", IMPLEMENTATION, CORRECTION).splitlines()), CORRECTION_FILES)
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", CORRECTION, self.release).splitlines()),
                         {f"A\t{path}" for path in RELEASE_FILES})

    def test_product_change_is_exactly_the_accepted_implementation(self):
        self.assertEqual(set(git("diff", "--name-only", R0163, IMPLEMENTATION).splitlines()), PRODUCT_FILES)
        # Nothing but the accepted product files, the one test correction and the release files differ from r0163.
        self.assertEqual(set(git("diff", "--name-only", R0163, self.release).splitlines()),
                         PRODUCT_FILES | CORRECTION_FILES | RELEASE_FILES)
        for path in PRODUCT_FILES:
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{IMPLEMENTATION}:{path}"), path)
        for path, blob in ACCEPTED_BLOBS.items():
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), blob, path)

    def test_chain_identifies_r0164_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 165)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0163", R0163), ("r0164", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0164")
        self.assertEqual(installed_release_id(R0163), "r0163")
        for commit in (IMPLEMENTATION, CORRECTION, BINDING, GUARD):
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations", "docs/releases")
        before = git("ls-tree", "-r", R0163, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] not in RELEASE_FILES], before)

    def test_manifest_declares_the_actual_migration_restarts_and_no_other_change(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0164", "r0163", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0163")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility),
                         (MIGRATIONS, "additive"))
        self.assertEqual(tuple(manifest.services_requiring_restart), RESTARTS)
        for order in (planner.RESTART_ORDER, trusted_release.RESTART_ORDER):
            self.assertEqual(tuple(unit for unit in order if unit in RESTARTS), RESTARTS)
        for field in base.EMPTY_FIELDS:
            self.assertEqual(self.manifest[field], [], field)
        for field in base.FALSE_FIELDS:
            self.assertIs(self.manifest[field], False, field)       # includes collectstatic_required
        self.assertIsNone(manifest.protected_runtime)
        self.assertIsNone(manifest.requirements_sha256)
        self.assertEqual(self.raw, json.dumps(self.manifest, indent=2) + "\n")
        self.assertEqual(set(git("diff", "--name-status", R0163, self.release, "--",
                                 ":(glob)**/migrations/**").splitlines()),
                         {f"A\t{app}/migrations/{name}.py" for app, name in (ref.split(".", 1) for ref in MIGRATIONS)})
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0163,
        )), [])

    def test_no_static_template_dependency_unit_nginx_or_protected_runtime_change(self):
        self.assertEqual(git("diff", "--name-only", R0163, self.release, "--", ":(glob)**/static/**",
                             ":(glob)**/templates/**", "static", "templates", "deploy/updater_runtime",
                             "deploy/updater_bootstrap", "deploy/updater_attestations", "requirements.txt",
                             "deploy/*.service", "deploy/*.timer", "deploy/*.socket", "deploy/isadoraair.nginx",
                             "isadoraair/settings.py", "isadoraair/static_storage.py",
                             "isadoraair/static_generations.py", "isadoraair/wsgi.py", ":(glob)updatecenter/*.py",
                             "isadoraair_updater", "protected_bootstrap"), "")
        descriptor = json.loads(git("show", f"{self.release}:deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        policy = self.policy.as_mapping()
        self.assertEqual(policy[RECORDER], "INSTALL_ONLY")
        self.assertEqual([policy[f"{unit}.service"] for unit in RESTARTS], ["ENABLE_NOW"] * 2)
        for unit in (*NOT_RESTARTED,):
            self.assertNotIn(unit, self.manifest["services_requiring_restart"], unit)
        with self.assertRaises(trusted_release.ReleaseError):      # the recorder can never be given a restart
            trusted_release.parse_manifest(dict(self.manifest, services_requiring_restart=[
                *RESTARTS, "isadoraair-manual-aircheck"]), label=MANIFEST)

    def test_encoder_renderer_format_is_unchanged_at_8(self):
        for commit in (R0163, self.release):
            self.assertIn("ENCODER_CONFIG_FORMAT_VERSION = 8",
                          git("show", f"{commit}:encoders/services/lkg.py").splitlines(), commit)

    def test_trusted_plan_requires_restart_gate_and_exact_supported_predecessor(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0163, "r0164", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_release_id, plan.target_commit,
                          plan.releases_in_plan), ("r0163", R0163, "r0164", self.release, ("r0164",)))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), (MIGRATIONS, "additive"))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan.collectstatic_required)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        for field in (*base.EMPTY_FIELDS, "manual_bootstrap_required", "python_requirements_changed", "nginx_changed",
                      "runtime_components_changed", "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)
        for invalid, message in (
            (previous.R0162, "installed release is older than r0164 permits"),
            (IMPLEMENTATION, "live HEAD must exactly equal one independently resolved release commit"),
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(trusted_release.ReleaseError, message):
                trusted_release.derive_plan(self.repo, self.release, invalid, "r0164", known_units=self.units)


class R0164MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_preserves_the_r0163_state(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0163, "r0164", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        target_nodes = {tuple(ref.split(".", 1)) for ref in MIGRATIONS}
        baseline = sorted(set(leaves).difference(target_nodes, LATER_MIGRATIONS).union(
            BASELINE_MIGRATIONS, LATER_BASELINE_MIGRATIONS))
        table = "library_mediapublicationreceipt"
        try:
            executor.migrate(baseline)
            self.assertNotIn(table, connection.introspection.table_names())
            apps = executor.loader.project_state(baseline).apps
            apps.get_model("library", "TuneInConfig").objects.update_or_create(pk=1, defaults={
                "station_id": "s1", "partner_id": "pid", "partner_key": "key", "enabled": True,
                "last_pushed_play_event_id": 7,
            })
            raw = build_probe_payload(release_id="r0164", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0164. Everything it plans beyond
            # r0164's own migration must be exactly the later releases' migrations; r0164's contract is then
            # verified on its own entries.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted(MIGRATIONS + LATER_REFS))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] in MIGRATIONS],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            self.assertEqual(tuple(entry["ref"] for entry in probe["plan"]), MIGRATIONS)
            for entry in probe["plan"]:
                self.assertEqual([operation["operation"] for operation in entry["operations"]], ["CreateModel"])
                self.assertTrue(all(operation["classification"] == "additive" for operation in entry["operations"]))
            self.assertEqual(probe["manual_operations"], [])
            self.assertEqual(probe["conflicts"], {})
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref not in MIGRATIONS}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(verifier._validate_target_schema(
                plan, probe, current, "r0164-fixture", migration_already_started=False, trusted_tip=release,
            ), MIGRATIONS)
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            migrated = MigrationExecutor(connection).migrate(leaves).apps
            self.assertIn(table, connection.introspection.table_names())
            self.assertEqual(migrated.get_model("library", "MediaPublicationReceipt").objects.count(), 0)
            config = migrated.get_model("library", "TuneInConfig").objects.get(pk=1)       # existing rows untouched
            self.assertEqual((config.station_id, config.partner_id, config.partner_key, config.enabled,
                              config.last_pushed_play_event_id, config.api_url),
                             ("s1", "pid", "key", True, 7, previous.SECURE_DEFAULT))
            final = build_probe_payload(release_id="r0164", target_commit=release)
            self.assertEqual(final["plan"], [])
            self.assertEqual(final["applied"], sorted(probe["applied"] + list(MIGRATIONS) + list(LATER_REFS)))
        finally:
            MigrationExecutor(connection).migrate(leaves)
