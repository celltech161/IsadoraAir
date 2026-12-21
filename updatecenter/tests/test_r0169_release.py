"""Immutable r0169 release contract: iWeather Release D (RadioText, music bed upload, provenance, Weather Health), from r0168."""

import hashlib
import json
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

from . import test_r0168_release as previous
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0168 release commit (published main, what stations install from).
R0168 = "8225731f23648f45627d9b5350d0ad04c3dea456"
R0168_TREE = "8fbd56496c27bec8d95de5384e14f632ebf30719"
# The independently accepted engineering candidate, and the one correction made after its acceptance.
ACCEPTED = "365a4d7ced343cf9a5d218bd1fa4aefe55d19431"
ACCEPTED_TREE = "ba6740cfacccd970f67369f81c2a51d3b9c7f84f"
IMPLEMENTATION = "5a3fc77c0300853652839f62d50f2d7cfc1a9b73"          # accepted + coordinator subprocess failure visibility
IMPLEMENTATION_TREE = "de6523e8a303840a0f293e5bf451beb858deaded"
ENGINEERING_COUNT = 14                                              # r0168 .. implementation
CORRECTION_FILES = {
    "isadoraair/wx_alert_coordination.py", "isadoraair/wx_alert_decision.py", "weather/diagnostics.py",
    "weather_ingest/amber_poll.py", "weather_ingest/update_local_wx_data.py",
    "weather/tests/test_wx_alert_coordination.py", "docs/WEATHER_ALERT_COMBINED.md",
    "docs/iweather_release_d/ENGINEERING_REPORT.md", "docs/iweather_release_d/QUALIFICATION.md",
}
MANIFEST = "deploy/releases/r0169.json"
RELEASE_FILES = {
    MANIFEST, "docs/releases/r0169.md", "docs/releases/r0169_installation.md",
    "updatecenter/tests/test_r0169_release.py",
}
MIGRATIONS = ("weather.0014_weatherconfig_rbds_weather_radiotext", "rbds.0017_alter_rbdsmessage_source_type")
OPERATIONS = (["AddField"] * 3, ["AlterField"])
BASELINE_MIGRATIONS = (("weather", "0013_weatherconfig_forecast_music_bed"), ("rbds", "0016_rename_dynamic_ps_mode_4"))
RESTARTS = ("isadoraair-gunicorn", "isadoraair-monitoring", "isadoraair-rbds")
NOT_RESTARTED = ("isadoraair-engine", "isadoraair-encoders", "isadoraair-manual-aircheck",
                 "isadoraair-spoken-render-worker", "isadoraair-active-message-worker")
# Everything the audio engine reads about a Weather announcement: unchanged since r0168, so the engine keeps its code.
ENGINE_SIDE = ("isadoraair/wx_alert_state.py", "library/services/wx_alert_playout.py", "library/services/engine.py")
NEW_COLUMNS = {"rbds_weather_mode", "rbds_amber_enabled"}
NEW_TYPE_COLUMNS = {"radiotext"}
RUNTIME_POLICY = previous.RUNTIME_POLICY


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0169ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = git("show", f"{cls.release}:{MANIFEST}") + "\n"
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.policy = previous.previous.active_policy()
        cls.units = trusted_release.resolve_known_managed_units(active_policy=cls.policy)
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def blob(self, path):
        return git("show", f"{self.release}:{path}")

    def test_history_is_linear_from_r0168_through_the_accepted_candidate_and_its_one_correction(self):
        self.assertEqual(git("rev-list", "-1", "--parents", self.release).split(), [self.release, IMPLEMENTATION])
        self.assertEqual(git("rev-list", "-1", "--parents", IMPLEMENTATION).split(), [IMPLEMENTATION, ACCEPTED])
        for commit, tree in ((R0168, R0168_TREE), (ACCEPTED, ACCEPTED_TREE), (IMPLEMENTATION, IMPLEMENTATION_TREE)):
            self.assertEqual(git("rev-parse", f"{commit}^{{tree}}"), tree, commit)
        git("merge-base", "--is-ancestor", R0168, ACCEPTED)
        self.assertEqual(git("rev-list", "--merges", f"{R0168}..{self.release}"), "")      # GitHub rule on main
        self.assertEqual(git("rev-list", "--count", f"{R0168}..{IMPLEMENTATION}"), str(ENGINEERING_COUNT))
        self.assertEqual(set(git("diff", "--name-only", ACCEPTED, IMPLEMENTATION).splitlines()), CORRECTION_FILES)

    def test_the_release_adds_only_its_four_files_to_the_corrected_candidate(self):
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", IMPLEMENTATION, self.release).splitlines()),
                         {f"A\t{path}" for path in RELEASE_FILES})

    def test_chain_identifies_r0169_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 170)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0168", R0168), ("r0169", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0169")
        self.assertEqual(installed_release_id(R0168), "r0168")
        for commit in (ACCEPTED, IMPLEMENTATION):
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0168, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] not in RELEASE_FILES], before)

    def test_manifest_declares_the_actual_migrations_restarts_and_no_other_change(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0169", "r0168", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0168")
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
        self.assertEqual(set(git("diff", "--name-status", R0168, self.release, "--",
                                 ":(glob)**/migrations/**").splitlines()),
                         {f"A\t{app}/migrations/{name}.py" for app, name in (ref.split(".", 1) for ref in MIGRATIONS)})
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0168,
        )), [])

    def test_trusted_plan_does_not_restart_the_engine_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0168, "r0169", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0168", R0168, self.release, ("r0169",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))                  # no engine restart, so no restart-safety gate
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), (MIGRATIONS, "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_static_dependency_unit_nginx_or_protected_runtime_change(self):
        self.assertEqual(git("diff", "--name-only", R0168, self.release, "--", ":(glob)**/static/**", "static",
                             ":(glob)**/requirements*.txt", "isadoraair/runtime_requirements.py",
                             "isadoraair/settings.py", "deploy/updater_runtime", "deploy/updater_bootstrap",
                             "deploy/updater_attestations", "deploy/*.service", "deploy/*.timer", "deploy/*.socket",
                             "deploy/isadoraair.nginx", "deploy/isadoraair-locations.conf",
                             "isadoraair/static_storage.py", "isadoraair/static_generations.py", "isadoraair/wsgi.py",
                             ":(glob)updatecenter/*.py", "isadoraair_updater", "protected_bootstrap"), "")
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        self.assertEqual(git("rev-parse", f"{self.release}:deploy/updater_runtime"),
                         git("rev-parse", f"{R0168}:deploy/updater_runtime"))
        policy = self.policy.as_mapping()
        self.assertEqual([policy[f"{unit}.service"] for unit in RESTARTS], ["ENABLE_NOW"] * 3)

    def test_the_audio_engine_is_not_restarted_because_nothing_it_runs_changed(self):
        self.assertEqual(git("diff", "--name-only", R0168, self.release, "--", *ENGINE_SIDE), "")
        for unit in NOT_RESTARTED:
            self.assertNotIn(unit, self.manifest["services_requiring_restart"])
        # The new shared modules are imported only by Gunicorn, Monitoring, RBDS and the one-shot Weather programs.
        importers = set(git("grep", "-lE", "wx_alert_decision|wx_alert_coordination|wx_radiotext|rbds_source", self.release,
                            "--", "*.py").replace(f"{self.release}:", "").splitlines())
        importers = {path for path in importers if "/tests/" not in path}
        self.assertEqual(importers, {
            "isadoraair/wx_alert_coordination.py", "isadoraair/wx_alert_decision.py", "isadoraair/wx_radiotext.py",
            "rbds/services/rbds_manager.py", "weather/admin.py", "weather/diagnostics.py",
            "weather/rbds_source.py", "weather_ingest/amber_poll.py", "weather_ingest/update_local_wx_data.py",
            "weather_ingest/wx_alert.py",
        })

    def test_the_weather_jobs_still_set_the_application_root_themselves(self):
        for path, levels in (("weather_ingest/lib/conditions.py", ".parents[2]"),
                             ("weather_ingest/current_temp.py", ".parent.parent"),
                             ("weather_ingest/wx_forecast.py", ".parent.parent"),
                             ("weather_ingest/update_local_wx_data.py", ".parent.parent")):
            self.assertIn(f"sys.path.insert(0, str(Path(__file__).resolve(){levels}))", self.blob(path), path)

    def test_global_analysis_default_and_encoder_format_are_unchanged(self):
        for commit in (R0168, self.release):
            settings = git("show", f"{commit}:isadoraair/settings.py").splitlines()
            self.assertIn('TRACK_ANALYSIS_BACKEND = config("TRACK_ANALYSIS_BACKEND", default="legacy")', settings)
            self.assertIn("ENCODER_CONFIG_FORMAT_VERSION = 8",
                          git("show", f"{commit}:encoders/services/lkg.py").splitlines(), commit)

    def test_release_documents_carry_the_station_procedures(self):
        notes = self.blob("docs/releases/r0169.md")
        runbook = self.blob("docs/releases/r0169_installation.md")
        for text in (notes, runbook):
            for ref in MIGRATIONS:
                self.assertIn(ref, text)
            self.assertIn("isadoraair-rbds", text)
            self.assertIn("r0168", text)
        flat = " ".join(runbook.replace("**", "").split())
        self.assertIn("Do not create artificial alerts", flat)
        self.assertIn("do not hold the acceptance open for a natural alert", flat)
        self.assertIn("does not restart the audio engine", " ".join(notes.replace("**", "").split()))
        for heading in ("## KOGR", "## WRJE (separate authorization)", "### WRJE part 1", "### WRJE part 2",
                        "## Recovery"):
            self.assertIn(heading, runbook, heading)
        for text in ("weather_root", "/opt/isadoraair/weather_ingest", "updater-bootstrapd.service",
                     "Existing separate messages", "Combined", "Regenerate Short Forecast", "cue", "provenance",
                     "wx_alert_coordination_nws.json", "natural", "weather_diagnostics"):
            self.assertIn(text, runbook, text)
        # Weather timers are quiesced before the job, drained, and restored only afterwards.
        order = [runbook.index(heading) for heading in (
            "## Hold and drain", "## Install and verify", "## Verify the first polls")]
        self.assertEqual(order, sorted(order))


class R0169MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_preserves_the_r0168_state(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=previous.previous.active_policy())
        plan = trusted_release.derive_plan(repo, release, R0168, "r0169", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        target_nodes = {tuple(ref.split(".", 1)) for ref in MIGRATIONS}
        baseline = sorted(set(leaves).difference(target_nodes).union(BASELINE_MIGRATIONS))
        table = "weather_weatherconfig"

        def columns(name=table):
            with connection.cursor() as cursor:
                return {c.name for c in connection.introspection.get_table_description(cursor, name)}

        try:
            executor.migrate(baseline)
            self.assertFalse(NEW_COLUMNS & columns())
            apps = executor.loader.project_state(baseline).apps
            apps.get_model("weather", "WeatherConfig").objects.update_or_create(pk=1, defaults={
                "nws_alert_zone": "KSC143", "voice_schedule": [["day", 0, 23]], "alert_sound_enabled": False,
                "observation_provider": "gw3000", "conditions_product_enabled": True,
                "spoken_station_name": "Example Radio", "forecast_music_bed_enabled": True,
                "forecast_music_bed_path": "WxObs/bed.flac", "forecast_music_bed_gain_db": -15.0,
            })
            apps.get_model("rbds", "RBDSMessage").objects.create(
                name="Temp", source_type="file", file_path="/var/lib/isadoraair/weather/rds_temp.txt", enabled=True)
            raw = build_probe_payload(release_id="r0169", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            self.assertEqual(tuple(entry["ref"] for entry in sorted(probe["plan"], key=lambda e: MIGRATIONS.index(e["ref"]))),
                             MIGRATIONS)
            for entry, expected in zip(sorted(probe["plan"], key=lambda e: MIGRATIONS.index(e["ref"])), OPERATIONS, strict=True):
                self.assertEqual([operation["operation"] for operation in entry["operations"]], expected)
                self.assertTrue(all(operation["classification"] == "additive" for operation in entry["operations"]))
            self.assertEqual(probe["manual_operations"], [])
            self.assertEqual(probe["conflicts"], {})
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref not in MIGRATIONS}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(sorted(verifier._validate_target_schema(
                plan, probe, current, "r0169-fixture", migration_already_started=False, trusted_tip=release,
            )), sorted(MIGRATIONS))
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            migrated = MigrationExecutor(connection).migrate(leaves).apps
            self.assertLessEqual(NEW_COLUMNS, columns())
            self.assertLessEqual(NEW_TYPE_COLUMNS, columns("weather_weatheralerttype"))
            config = migrated.get_model("weather", "WeatherConfig").objects.get(pk=1)     # existing station kept
            self.assertEqual((config.nws_alert_zone, config.voice_schedule, config.alert_sound_enabled,
                              config.observation_provider, config.conditions_product_enabled,
                              config.spoken_station_name, config.forecast_music_bed_enabled,
                              config.forecast_music_bed_path, config.forecast_music_bed_gain_db),
                             ("KSC143", [["day", 0, 23]], False, "gw3000", True, "Example Radio", True,
                              "WxObs/bed.flac", -15.0))
            # RadioText stays off and the existing split messages are untouched.
            self.assertEqual((config.rbds_weather_mode, config.rbds_amber_enabled), ("off", False))
            message = migrated.get_model("rbds", "RBDSMessage").objects.get(name="Temp")
            self.assertEqual((message.source_type, message.enabled), ("file", True))
            final = build_probe_payload(release_id="r0169", target_commit=release)
            self.assertEqual(final["plan"], [])
            self.assertEqual(final["applied"], sorted(probe["applied"] + list(MIGRATIONS)))
        finally:
            MigrationExecutor(connection).migrate(leaves)
