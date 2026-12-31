"""Immutable r0168 release contract: iWeather Release C (alert sources, music bed, regeneration), from r0167."""

import hashlib
import json
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

from . import test_r0167_release as previous
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0167 release commit (what stations have installed) and the documentation-only commit published on top of it.
R0167 = "ac114c80dbb0c217e7bee571ce177e5c0ef4d876"
R0167_TREE = "058f53db989c1263e6f23cb06c45aceb22c45468"
PUBLISHED = "b09efd1a7f7b5275f02c7fccc19070795ffe40e8"
# The accepted engineering candidate.
IMPLEMENTATION = "8774e4e47cc5f176d9df13b50633cd1fec7678de"
IMPLEMENTATION_TREE = "3972f00e92cda83459afc854cf7f0ea1bc5091c1"
ENGINEERING_COUNT = 12                                              # published tip .. implementation
MANIFEST = "deploy/releases/r0168.json"
RELEASE_FILES = {
    MANIFEST, "docs/releases/r0168.md", "docs/releases/r0168_installation.md",
    "updatecenter/tests/test_r0168_release.py",
}
MIGRATIONS = ("weather.0012_weatherconfig_nws_alerts_enabled", "weather.0013_weatherconfig_forecast_music_bed")
OPERATIONS = (["AddField"], ["AddField"] * 3)
BASELINE_MIGRATIONS = (("weather", "0011_iweather_observations_identity"), ("rbds", "0016_rename_dynamic_ps_mode_4"))
# Migrations introduced by later releases. They are not part of r0168's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("weather", "0014_weatherconfig_rbds_weather_radiotext"),
                    ("rbds", "0017_alter_rbdsmessage_source_type"),
                    ("library", "0121_integrity_census"))
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine", "isadoraair-monitoring")
SPEECH_UNITS = ("wx-current-temp", "wx-forecast-1day-day", "wx-forecast-1day-night", "wx-forecast-3day-day",
                "wx-forecast-3day-night")
NEW_COLUMNS = {"nws_alerts_enabled", "forecast_music_bed_enabled", "forecast_music_bed_path",
               "forecast_music_bed_gain_db"}
RUNTIME_POLICY = previous.RUNTIME_POLICY


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0168ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = git("show", f"{cls.release}:{MANIFEST}") + "\n"
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.policy = previous.active_policy()
        cls.units = trusted_release.resolve_known_managed_units(active_policy=cls.policy)
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def blob(self, path):
        return git("show", f"{self.release}:{path}")

    def test_history_is_linear_from_r0167_through_the_accepted_candidate(self):
        self.assertEqual(git("rev-list", "-1", "--parents", self.release).split(), [self.release, IMPLEMENTATION])
        self.assertEqual(git("rev-list", "-1", "--parents", PUBLISHED).split(), [PUBLISHED, R0167])
        for commit, tree in ((R0167, R0167_TREE), (IMPLEMENTATION, IMPLEMENTATION_TREE)):
            self.assertEqual(git("rev-parse", f"{commit}^{{tree}}"), tree, commit)
        git("merge-base", "--is-ancestor", PUBLISHED, IMPLEMENTATION)
        self.assertEqual(git("rev-list", "--merges", f"{R0167}..{self.release}"), "")      # GitHub rule on main
        self.assertEqual(git("rev-list", "--count", f"{PUBLISHED}..{IMPLEMENTATION}"), str(ENGINEERING_COUNT))

    def test_the_release_adds_only_its_four_files_to_the_accepted_candidate(self):
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", IMPLEMENTATION, self.release).splitlines()),
                         {f"A\t{path}" for path in RELEASE_FILES})

    def test_chain_identifies_r0168_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 169)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0167", R0167), ("r0168", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0168")
        self.assertEqual(installed_release_id(R0167), "r0167")
        for commit in (IMPLEMENTATION, PUBLISHED):
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", PUBLISHED, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] not in RELEASE_FILES], before)

    def test_manifest_declares_the_actual_migrations_restarts_and_no_other_change(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0168", "r0167", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0167")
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
        self.assertLessEqual(len(self.manifest["summary"]), 500)
        self.assertEqual(self.raw, json.dumps(self.manifest, indent=2) + "\n")
        self.assertEqual(set(git("diff", "--name-status", R0167, self.release, "--",
                                 ":(glob)**/migrations/**").splitlines()),
                         {f"A\t{app}/migrations/{name}.py" for app, name in (ref.split(".", 1) for ref in MIGRATIONS)})
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0167,
        )), [])

    def test_trusted_plan_restarts_the_engine_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0167, "r0168", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0167", R0167, self.release, ("r0168",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))                   # the restart-safety gate applies
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), (MIGRATIONS, "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_static_dependency_unit_nginx_or_protected_runtime_change(self):
        self.assertEqual(git("diff", "--name-only", R0167, self.release, "--", ":(glob)**/static/**", "static",
                             ":(glob)**/requirements*.txt", "isadoraair/runtime_requirements.py",
                             "isadoraair/settings.py", "deploy/updater_runtime", "deploy/updater_bootstrap",
                             "deploy/updater_attestations", "deploy/*.service", "deploy/*.timer", "deploy/*.socket",
                             "deploy/isadoraair.nginx", "deploy/isadoraair-locations.conf",
                             "isadoraair/static_storage.py", "isadoraair/static_generations.py", "isadoraair/wsgi.py",
                             ":(glob)updatecenter/*.py", "isadoraair_updater", "protected_bootstrap"), "")
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        self.assertEqual(git("rev-parse", f"{self.release}:deploy/updater_runtime"),
                         git("rev-parse", f"{R0167}:deploy/updater_runtime"))
        policy = self.policy.as_mapping()
        self.assertEqual([policy[f"{unit}.service"] for unit in RESTARTS], ["ENABLE_NOW"] * 3)

    def test_the_engine_restart_is_needed(self):
        changed = set(git("diff", "--name-only", R0167, self.release).splitlines())
        self.assertLessEqual({"isadoraair/wx_alert_state.py", "library/services/wx_alert_playout.py"}, changed)
        self.assertIn("from library.services import media_publication, wx_alert_playout",
                      self.blob("library/services/engine.py"))

    def test_the_weather_jobs_set_the_application_root_themselves(self):
        for path, levels in (("weather_ingest/lib/conditions.py", ".parents[2]"),
                             ("weather_ingest/current_temp.py", ".parent.parent"),
                             ("weather_ingest/wx_forecast.py", ".parent.parent"),
                             ("weather_ingest/update_local_wx_data.py", ".parent.parent")):
            self.assertIn(f"sys.path.insert(0, str(Path(__file__).resolve(){levels}))", self.blob(path), path)

    def test_global_analysis_default_and_encoder_format_are_unchanged(self):
        for commit in (R0167, self.release):
            settings = git("show", f"{commit}:isadoraair/settings.py").splitlines()
            self.assertIn('TRACK_ANALYSIS_BACKEND = config("TRACK_ANALYSIS_BACKEND", default="legacy")', settings)
            self.assertIn("ENCODER_CONFIG_FORMAT_VERSION = 8",
                          git("show", f"{commit}:encoders/services/lkg.py").splitlines(), commit)

    def test_release_documents_carry_the_override_removal_and_the_station_plans(self):
        notes = self.blob("docs/releases/r0168.md")
        runbook = self.blob("docs/releases/r0168_installation.md")
        for text in (notes, runbook):
            for ref in MIGRATIONS:
                self.assertIn(ref, text)
            self.assertIn("isadoraair-engine", text)
            self.assertIn("PYTHONPATH", text)
        for unit in SPEECH_UNITS:
            self.assertIn(f"/etc/systemd/system/{unit}.service.d/90-iweather-import-path.conf", runbook, unit)
        # Removed after the installation and before any native generation is tried.
        order = [runbook.index(heading) for heading in (
            "## Install and verify", "## Remove the temporary `PYTHONPATH` overrides",
            "## Qualify native generation", "## Verify the first polls")]
        self.assertEqual(order, sorted(order))
        flat = " ".join(runbook.replace("**", "").split())
        self.assertIn("Do not create artificial alerts", flat)
        self.assertIn("do not hold the acceptance open for a natural alert", flat)
        for step in (f"N{number}" for number in range(1, 11)):
            self.assertIn(f"| {step} |", runbook, step)
        for text in ("Track 51519", "Weather/wrje_weather_report.mp3", "KSTJ", "Kokoro", "D4-P",
                     "WxObs/current_obs.flac", "separately authorized", "OnCalendar=*-*-* *:50:00"):
            self.assertIn(text, runbook, text)


class R0168MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_preserves_the_r0167_state(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=previous.active_policy())
        plan = trusted_release.derive_plan(repo, release, R0167, "r0168", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        target_nodes = {tuple(ref.split(".", 1)) for ref in MIGRATIONS}
        baseline = sorted(set(leaves).difference(target_nodes, LATER_MIGRATIONS).union(BASELINE_MIGRATIONS))
        table = "weather_weatherconfig"

        def columns():
            with connection.cursor() as cursor:
                return {c.name for c in connection.introspection.get_table_description(cursor, table)}

        try:
            executor.migrate(baseline)
            self.assertFalse(NEW_COLUMNS & columns())
            apps = executor.loader.project_state(baseline).apps
            apps.get_model("weather", "WeatherConfig").objects.update_or_create(pk=1, defaults={
                "nws_alert_zone": "KSC143", "voice_schedule": [["day", 0, 23]], "alert_sound_enabled": False,
                "observation_provider": "gw3000", "conditions_product_enabled": True,
                "spoken_station_name": "Example Radio",
            })
            raw = build_probe_payload(release_id="r0168", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0168 (as in r0167's test).
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted(MIGRATIONS + LATER_REFS))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] in MIGRATIONS],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS})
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
                plan, probe, current, "r0168-fixture", migration_already_started=False, trusted_tip=release,
            ), MIGRATIONS)
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            migrated = MigrationExecutor(connection).migrate(leaves).apps
            self.assertLessEqual(NEW_COLUMNS, columns())
            config = migrated.get_model("weather", "WeatherConfig").objects.get(pk=1)     # existing station kept
            self.assertEqual((config.nws_alert_zone, config.voice_schedule, config.alert_sound_enabled,
                              config.observation_provider, config.conditions_product_enabled,
                              config.spoken_station_name),
                             ("KSC143", [["day", 0, 23]], False, "gw3000", True, "Example Radio"))
            # NWS alerts stay announced and no forecast gains a music bed.
            self.assertEqual((config.nws_alerts_enabled, config.forecast_music_bed_enabled,
                              config.forecast_music_bed_path, config.forecast_music_bed_gain_db),
                             (True, False, "", -13.0))
            final = build_probe_payload(release_id="r0168", target_commit=release)
            self.assertEqual(final["plan"], [])
            self.assertEqual(final["applied"], sorted(probe["applied"] + list(MIGRATIONS) + list(LATER_REFS)))
        finally:
            MigrationExecutor(connection).migrate(leaves)
