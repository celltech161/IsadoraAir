"""Immutable r0166 release contract: iWeather Release A (native NWS alerts), from r0165."""

import hashlib
import json

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

from . import test_r0164_release as base_release
from . import test_r0165_release as previous
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations
from protected_bootstrap.policy import parse_policy_dict
from unittest.mock import Mock

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, base_release.base
R0164 = previous.R0164
R0165 = "d0308be9f4c155d087147a23ace07f59f1031424"
R0165_TREE = "24cff9ca924f216badc8be93225223a03af93dbf"
# The held multi-county engineering branch, kept in linear ancestry beneath the accepted iWeather commits.
HELD = "e728230493c1ee29cb79056fb3fc7f4f86828932"
HELD_TREE = "3f8714cbd6aa8563efc5cfdea8750f6251b3032b"
FIRST_IWEATHER = "21aebf2f8fb66358929e949a229ab2a8959d9fe5"
# The independently accepted implementation (Release A plus the three accepted corrections).
IMPLEMENTATION = "7a3dfbe8165166f7fea9942027a28710b0d36f18"
IMPLEMENTATION_TREE = "67140fd54f5319de410e38ec1310474ca789a72e"
# Release preparation: the N1 documentation commit and one test-only correction before the release commit.
DOCS = "38b46e07cdd9b7edfb7f138aab072b51150abd69"
DOCS_FILES = {"docs/WEATHER_ALERT_COMBINED.md", "docs/WRJE_IWEATHER_ALERT_CUTOVER.md"}
CORRECTION = "8f629fa6280da664a079189c2dbeea4533a5a2ba"
CORRECTION_FILES = {"updatecenter/tests/test_r0163_release.py", "updatecenter/tests/test_r0164_release.py"}
# Test-only: import the weather_ingest test support at module level (isolation check under the runner settings).
TEST_IMPORT = "1b11b97d73b17131ca07780619cf1b0fffa0ff32"
TEST_IMPORT_FILES = {"weather/tests/test_publication.py"}
ACCEPTED_BLOBS = {
    "library/migrations/0110_category_analysis_backend.py": "19937e42f2c78810789170cd02b4c2fcd586f7af",
    "weather/migrations/0010_weatherconfig_iweather_alerts.py": "af2c1a74a78334bd6f12ba00c86fb55b740bec72",
    "isadoraair/wx_alert_state.py": "b3fbaec2537d5b9cf1fbd30e8b524e111a2513f4",
    "weather_ingest/wx_alert.py": "0698bbb4024a9e10e268fd2c1b4d3421cf916993",
    "weather_ingest/lib/nws_alerts.py": "3f82a86c0eeea87ecb1100b648e73c138b600ded",
    "weather_ingest/update_local_wx_data.py": "ac455108445742aa42b5dc8edf0a0fee854596c1",
    "library/services/analysis_backend.py": "7ecafda8e43984d1f6d1fb0378792533bc1d8e5e",
    "library/services/wx_alert_playout.py": "41679ccab3cadf908968379fd7851d26ce978c0b",
    "weather/diagnostics.py": "18ae644233961d05c4c58590082915cb059d90e9",
}
ACCEPTED_TEMPLATE = "weather/templates/admin/weather/nws_discovery.html"
MANIFEST = "deploy/releases/r0166.json"
RELEASE_FILES = {
    MANIFEST, "docs/releases/r0166.md", "docs/releases/r0166_installation.md",
    "updatecenter/tests/test_r0166_release.py",
}
MIGRATIONS = ("library.0110_category_analysis_backend", "weather.0010_weatherconfig_iweather_alerts")
OPERATIONS = (["AddField"], ["AddField"] * 7 + ["AlterField", "CreateModel"])
BASELINE_MIGRATIONS = (("library", "0109_mediapublicationreceipt"),
                       ("weather", "0009_weatherconfig_alert_sound_trigger_events_and_more"),
                       ("rbds", "0016_rename_dynamic_ps_mode_4"))
# Migrations introduced by later releases. They are not part of r0166's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0111_trackanalysisjob"),
                    ("library", "0112_trackintegritycheck"), ("library", "0113_automatic_cue_out"),
                    ("library", "0114_hour_refill_swap_and_arming"), ("library", "0115_analysis_config_graduation"), ("library", "0116_media_review"), ("library", "0117_media_remediation"), ("library", "0118_recurring_deliveries"),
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
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine", "isadoraair-monitoring")
NOT_RESTARTED = (
    "isadoraair-manual-aircheck", "isadoraair-encoders", "isadoraair-rbds",
    "isadoraair-spoken-render-worker", "isadoraair-active-message-worker",
)
RECORDER = "isadoraair-manual-aircheck.service"
RUNTIME_POLICY = "deploy/updater_runtime/protected-policy.json"


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


def active_policy():
    return parse_policy_dict(json.loads(git("show", f"{R0165}:{RUNTIME_POLICY}")), label="generation 16")


class R0166ReleaseContractTests(SimpleTestCase):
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
        chain = (self.release, TEST_IMPORT, CORRECTION, DOCS, IMPLEMENTATION)
        for child, parent in zip(chain, chain[1:]):
            self.assertEqual(git("rev-list", "-1", "--parents", child).split(), [child, parent], child)
        self.assertEqual(git("rev-list", "-1", "--parents", FIRST_IWEATHER).split(), [FIRST_IWEATHER, HELD])
        for commit, tree in ((R0165, R0165_TREE), (HELD, HELD_TREE), (IMPLEMENTATION, IMPLEMENTATION_TREE)):
            self.assertEqual(git("rev-parse", f"{commit}^{{tree}}"), tree, commit)
        for ancestor in (R0165, HELD, IMPLEMENTATION):
            git("merge-base", "--is-ancestor", ancestor, self.release)
        self.assertEqual(git("rev-list", "--merges", f"{R0165}..{self.release}"), "")      # GitHub rule on main
        self.assertEqual(git("rev-list", "--count", f"{R0165}..{IMPLEMENTATION}"), "26")
        self.assertEqual(git("rev-list", "--count", f"{R0165}..{self.release}"), "30")
        self.assertEqual(set(git("diff", "--name-only", IMPLEMENTATION, DOCS).splitlines()), DOCS_FILES)
        self.assertEqual(set(git("diff", "--name-only", DOCS, CORRECTION).splitlines()), CORRECTION_FILES)
        self.assertEqual(set(git("diff", "--name-only", CORRECTION, TEST_IMPORT).splitlines()), TEST_IMPORT_FILES)
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", TEST_IMPORT, self.release).splitlines()),
                         {f"A\t{path}" for path in RELEASE_FILES})

    def test_product_change_is_exactly_the_accepted_implementation(self):
        product = set(git("diff", "--name-only", R0165, IMPLEMENTATION).splitlines())
        self.assertEqual(len(product), 71)
        self.assertLessEqual(DOCS_FILES, product)
        self.assertEqual(product & (CORRECTION_FILES | RELEASE_FILES), set())
        self.assertEqual(set(git("diff", "--name-only", R0165, self.release).splitlines()),
                         product | CORRECTION_FILES | RELEASE_FILES)
        self.assertLessEqual(TEST_IMPORT_FILES, product)
        for path in product - DOCS_FILES - TEST_IMPORT_FILES:   # accepted source, tests and data are byte-identical
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{IMPLEMENTATION}:{path}"),
                             path)
        for path, blob in ACCEPTED_BLOBS.items():
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), blob, path)

    def test_chain_identifies_r0166_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 167)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0165", R0165), ("r0166", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0166")
        self.assertEqual(installed_release_id(R0165), "r0165")
        for commit in (IMPLEMENTATION, DOCS, CORRECTION, TEST_IMPORT, HELD, FIRST_IWEATHER):
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations", "docs/releases")
        before = git("ls-tree", "-r", R0165, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] not in RELEASE_FILES], before)

    def test_manifest_declares_the_actual_migrations_restarts_and_no_other_change(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0166", "r0165", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0165")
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
        self.assertEqual(set(git("diff", "--name-status", R0165, self.release, "--",
                                 ":(glob)**/migrations/**").splitlines()),
                         {f"A\t{app}/migrations/{name}.py" for app, name in (ref.split(".", 1) for ref in MIGRATIONS)})
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0165,
        )), [])

    def test_no_static_dependency_unit_nginx_or_protected_runtime_change(self):
        self.assertEqual(git("diff", "--name-only", R0165, self.release, "--", ":(glob)**/static/**", "static",
                             ":(glob)**/requirements*.txt", "isadoraair/runtime_requirements.py",
                             "deploy/updater_runtime", "deploy/updater_bootstrap", "deploy/updater_attestations",
                             "deploy/*.service", "deploy/*.timer", "deploy/*.socket", "deploy/isadoraair.nginx",
                             "isadoraair/settings.py", "isadoraair/static_storage.py",
                             "isadoraair/static_generations.py", "isadoraair/wsgi.py", ":(glob)updatecenter/*.py",
                             "isadoraair_updater", "protected_bootstrap"), "")
        # The only template change is the accepted admin discovery page, served by Gunicorn (no static collection).
        self.assertEqual(git("diff", "--name-only", R0165, self.release, "--", ":(glob)**/templates/**",
                             "templates"), ACCEPTED_TEMPLATE)
        descriptor = json.loads(git("show", f"{self.release}:deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        self.assertEqual(git("rev-parse", f"{self.release}:deploy/updater_runtime"),
                         git("rev-parse", f"{R0165}:deploy/updater_runtime"))
        policy = self.policy.as_mapping()
        self.assertEqual(policy[RECORDER], "INSTALL_ONLY")
        self.assertEqual([policy[f"{unit}.service"] for unit in RESTARTS], ["ENABLE_NOW"] * 3)
        for unit in NOT_RESTARTED:
            self.assertNotIn(unit, self.manifest["services_requiring_restart"], unit)
        with self.assertRaises(trusted_release.ReleaseError):      # the recorder can never be given a restart
            trusted_release.parse_manifest(dict(self.manifest, services_requiring_restart=[
                *RESTARTS, "isadoraair-manual-aircheck"]), label=MANIFEST)

    def test_global_analysis_default_and_encoder_format_are_unchanged(self):
        for commit in (R0165, self.release):
            settings = git("show", f"{commit}:isadoraair/settings.py").splitlines()
            self.assertIn('TRACK_ANALYSIS_BACKEND = config("TRACK_ANALYSIS_BACKEND", default="legacy")', settings)
            self.assertIn("ENCODER_CONFIG_FORMAT_VERSION = 8",
                          git("show", f"{commit}:encoders/services/lkg.py").splitlines(), commit)

    def test_release_documents_carry_the_operational_prerequisites(self):
        notes = git("show", f"{self.release}:docs/releases/r0166.md")
        runbook = git("show", f"{self.release}:docs/releases/r0166_installation.md")
        wrje = git("show", f"{self.release}:docs/WRJE_IWEATHER_ALERT_CUTOVER.md")
        prerequisite = "Weather Health monitoring must be enabled, with appropriate warning notifications"
        self.assertIn(prerequisite, wrje)
        self.assertIn("Weather Health notifications (required)", runbook)
        self.assertIn("management email delivery", runbook)
        for text in (runbook, notes):
            self.assertIn("isadoraair-monitoring", text)
            self.assertIn("weather.0010_weatherconfig_iweather_alerts", text)
        for unit in ("wx-alert-beep.timer", "isadoraair-analyze.timer", "wx-update-local-data.timer",
                     "amber-alert-poll.timer"):
            self.assertIn(unit, runbook)
        self.assertIn("Update Center only advances releases", runbook)
        for text in ("Track 51519", "Weather/wrje_weather_report.mp3", "natural",
                     "neutral station RadioText", "AMBER"):
            self.assertIn(text, wrje)


class R0166MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_preserves_the_r0165_state(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0165, "r0166", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        target_nodes = {tuple(ref.split(".", 1)) for ref in MIGRATIONS}
        baseline = sorted(set(leaves).difference(target_nodes, LATER_MIGRATIONS).union(BASELINE_MIGRATIONS))
        table = "weather_weatheralerttype"
        try:
            executor.migrate(baseline)
            self.assertNotIn(table, connection.introspection.table_names())
            apps = executor.loader.project_state(baseline).apps
            apps.get_model("weather", "WeatherConfig").objects.update_or_create(pk=1, defaults={
                "nws_alert_zone": "KSC143", "voice_schedule": [["day", 0, 23]],
                "alert_sound_enabled": False, "alert_sound_trigger_events": [],
            })
            kind, _ = apps.get_model("library", "CategoryKind").objects.get_or_create(
                code="imaging", defaults={"name": "Imaging"})
            category = apps.get_model("library", "Category").objects.create(
                code="WxTemp", name="Temperature", kind=kind,
                cue_in_threshold_db_override=-44, next_start_threshold_db_override=-31)
            raw = build_probe_payload(release_id="r0166", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0166. Everything it plans beyond
            # r0166's own migrations must be exactly the later releases' migrations; r0166's
            # contract is then verified on its own entries.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted(MIGRATIONS + LATER_REFS))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] in MIGRATIONS],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            for entry, expected in zip(probe["plan"], OPERATIONS, strict=True):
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
                plan, probe, current, "r0166-fixture", migration_already_started=False, trusted_tip=release,
            ), MIGRATIONS)
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            migrated = MigrationExecutor(connection).migrate(leaves).apps
            self.assertIn(table, connection.introspection.table_names())
            self.assertEqual(migrated.get_model("weather", "WeatherAlertType").objects.count(), 0)
            config = migrated.get_model("weather", "WeatherConfig").objects.get(pk=1)     # existing station kept
            self.assertEqual((config.nws_alert_zone, config.voice_schedule, config.alert_sound_enabled,
                              config.alert_sound_trigger_events), ("KSC143", [["day", 0, 23]], False, []))
            self.assertEqual((config.nws_alert_areas, config.alert_confirmation_required, config.alerts_confirmed_at,
                              config.timed_reminders_enabled, config.timed_reminder_interval_minutes,
                              config.critical_override_enabled, config.alert_types_seeded),
                             (None, False, None, False, 30, False, False))
            cat = migrated.get_model("library", "Category").objects.get(pk=category.pk)
            self.assertEqual((cat.analysis_backend, cat.cue_in_threshold_db_override,
                              cat.next_start_threshold_db_override), (None, -44, -31))
            final = build_probe_payload(release_id="r0166", target_commit=release)
            self.assertEqual(final["plan"], [])
            self.assertEqual(final["applied"], sorted(probe["applied"] + list(MIGRATIONS) + list(LATER_REFS)))
        finally:
            MigrationExecutor(connection).migrate(leaves)
