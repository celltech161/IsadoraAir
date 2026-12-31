"""Immutable r0167 release contract: iWeather Release B (observations, identity, products), from r0166."""

import hashlib
import json
import re
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

from . import test_r0166_release as previous
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations
from protected_bootstrap.policy import parse_policy_dict

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
R0166 = "90c2a9bfa8ec35cefa49e17b12e9c9f73dff6ede"
R0166_TREE = "5355f1aee4a01bdf28304dc8a5a64e0c17cf09cf"
# The independently accepted engineering candidate (architecture accepted at b885926, corrections reviewed at 2a00a4f).
IMPLEMENTATION = "2a00a4fef3244ec4d46992453fbae23e8ce7d1ed"
IMPLEMENTATION_TREE = "c71fcbc366dcf03840d3dc595cbfb4b0ae5b6c33"
ENGINEERING = (
    "2a00a4fef3244ec4d46992453fbae23e8ce7d1ed", "c46b63adfee430356e5683351252e4a5f75428ea",
    "b885926aaef7950c096c079b3a46f01f3e7cc5a6", "cdf497fe47a6d4f60b9d811780f1818caab7ca70",
    "d84139917497521969cc7802c8e844ab79087a0b", "4a95e8409bc30c21d78d397d425e545b43196e12",
    "adce9d496d23e51911561a72c5618bba0ea96e27", "b6f35f35f81cbf3505a86814051b43e2dcdb6ea6",
    "5c1df5697e0395ef9942ded156bb0967c6e13a62", "ba9070640b1016cd0a08fd49d98ee2263f0c4437",
)
ACCEPTED_BLOBS = {
    "weather/migrations/0011_iweather_observations_identity.py": "a92c3787992eb4a1d7face9360a9cb2c6e345017",
    "weather/models.py": "2f558374bd5788d8455e1ff800a29bef422bf585",
    "weather/services.py": "4c5318ee6554473f03c9ee4c2f7103750dc96b84",
    "weather/diagnostics.py": "48711f94ac8212455f507519277bfd65df8a8bb0",
    "weather/forms.py": "6fe31f003d07bfd42173659970d9274315380a86",
    "weather/admin.py": "4cbcd84f80955b6b72627574743c30f647fbd5fd",
    "weather/views.py": "258ac2b85a102990e2e8a7ad5794a0feb9876590",
    "weather/identity.py": "ef0e787fac4b796cf5c52f0ebbeb345533db4566",
    "isadoraair/wx_observations.py": "ec9e42817a663746aa11a621050ade0056f931cd",
    "isadoraair/wx_station_config.py": "291d782e09e79903b1ff87c6adea1385eb34f983",
    "isadoraair/wx_announcement.py": "bbfc764c5175954ca7b29a7805c6c18a9cf06bc5",
    "isadoraair/wx_products.py": "af94ba273e65cc1770d808ecc8dddd00c609449a",
    "deploy/provision_iweather.py": "4f86e11608dca51ad53e89600c8e69b933bb1873",
    "weather_ingest/lib/observation_providers.py": "64ee84b507acd92dc3cd6e5a2fa9e87007bbe021",
}
# Release preparation: the five wx-*.service templates go back to their r0166 bytes (see the commit message).
CORRECTION = "4aa24a494fe9d53c46cbf093abcd4c51b1029154"
# Test-only: the provisioning test no longer requires the reworded unit descriptions.
TEST_FIX = "02a849a8576409c9e94fc8b35a262a281f84dd4c"
TEST_FIX_FILES = {"isadoraair/tests/test_iweather_provisioning.py"}
ACCEPTED_TEMPLATE = "weather/templates/admin/weather/nws_stations.html"
# The five Weather timer services' templates. The candidate reworded one Description line in each; the release keeps
# them at r0166's bytes, because the updater's unit-intent check would fail on an undeclared change and
# wx-current-temp.service is not a managed unit, so declaring it is a manual blocker (UNKNOWN_MANAGED_UNIT).
WX_SERVICE_TEMPLATES = {f"deploy/wx-{name}.service" for name in (
    "current-temp", "forecast-1day-day", "forecast-1day-night", "forecast-3day-day", "forecast-3day-night")}
MANIFEST = "deploy/releases/r0167.json"
RELEASE_FILES = {
    MANIFEST, "docs/releases/r0167.md", "docs/releases/r0167_installation.md",
    "updatecenter/tests/test_r0167_release.py",
}
MIGRATIONS = ("weather.0011_iweather_observations_identity",)
OPERATIONS = (["AddField"] * 16,)
BASELINE_MIGRATIONS = (("weather", "0010_weatherconfig_iweather_alerts"), ("rbds", "0016_rename_dynamic_ps_mode_4"))
# Migrations introduced by later releases. They are not part of r0167's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("weather", "0012_weatherconfig_nws_alerts_enabled"),
                    ("weather", "0013_weatherconfig_forecast_music_bed"),
                    ("weather", "0014_weatherconfig_rbds_weather_radiotext"),
                    ("rbds", "0017_alter_rbdsmessage_source_type"),
                    ("library", "0121_integrity_census"))
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)
RESTARTS = ("isadoraair-gunicorn", "isadoraair-monitoring")
NOT_RESTARTED = (
    "isadoraair-engine", "isadoraair-manual-aircheck", "isadoraair-encoders", "isadoraair-rbds",
    "isadoraair-spoken-render-worker", "isadoraair-active-message-worker",
)
# Code outside the Weather apps, the Weather timers and the deploy tree that imports a changed Weather module.
# Everything here runs in Gunicorn, in Monitoring, or as a short-lived timer-driven program, except the engine's own
# read of the voice schedule (isadoraair/runtime_requirements.py), which is an .only("voice_schedule") query.
OUTSIDE_IMPORTERS = {
    "isadoraair/runtime_requirements.py", "monitoring/services/probes.py", "road_conditions/voice.py",
}
RUNTIME_POLICY = previous.RUNTIME_POLICY


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


def active_policy():
    return parse_policy_dict(json.loads(git("show", f"{R0166}:{RUNTIME_POLICY}")), label="generation 16")


class R0167ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_and_preserves_the_accepted_candidate(self):
        chain = (self.release, TEST_FIX, CORRECTION, *ENGINEERING)
        for child, parent in zip(chain, chain[1:]):
            self.assertEqual(git("rev-list", "-1", "--parents", child).split(), [child, parent], child)
        self.assertEqual(git("rev-list", "-1", "--parents", ENGINEERING[-1]).split(), [ENGINEERING[-1], R0166])
        for commit, tree in ((R0166, R0166_TREE), (IMPLEMENTATION, IMPLEMENTATION_TREE)):
            self.assertEqual(git("rev-parse", f"{commit}^{{tree}}"), tree, commit)
        for ancestor in (R0166, IMPLEMENTATION):
            git("merge-base", "--is-ancestor", ancestor, self.release)
        self.assertEqual(git("rev-list", "--merges", f"{R0166}..{self.release}"), "")      # GitHub rule on main
        self.assertEqual(git("rev-list", "--count", f"{R0166}..{IMPLEMENTATION}"), "10")
        self.assertEqual(git("rev-list", "--count", f"{R0166}..{self.release}"), "13")
        self.assertEqual(set(git("diff", "--name-only", CORRECTION, TEST_FIX).splitlines()), TEST_FIX_FILES)
        self.assertEqual(git("diff", "-U0", CORRECTION, TEST_FIX).count("\n-            self.assertNotIn(\"Piper\", text)"), 1)
        self.assertEqual(set(git("diff", "--name-only", IMPLEMENTATION, CORRECTION).splitlines()), WX_SERVICE_TEMPLATES)
        for path in WX_SERVICE_TEMPLATES:
            self.assertEqual(git("rev-parse", f"{CORRECTION}:{path}"), git("rev-parse", f"{R0166}:{path}"), path)
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", TEST_FIX, self.release).splitlines()),
                         {f"A\t{path}" for path in RELEASE_FILES})

    def test_product_change_is_exactly_the_accepted_candidate(self):
        product = set(git("diff", "--name-only", R0166, IMPLEMENTATION).splitlines())
        self.assertEqual(len(product), 54)
        self.assertEqual(product & RELEASE_FILES, set())
        self.assertEqual(set(git("diff", "--name-only", R0166, self.release).splitlines()),
                         (product - WX_SERVICE_TEMPLATES) | RELEASE_FILES)
        self.assertEqual(set(git("diff", "--name-only", IMPLEMENTATION, self.release).splitlines()),
                         WX_SERVICE_TEMPLATES | TEST_FIX_FILES | RELEASE_FILES)
        for path, blob in ACCEPTED_BLOBS.items():
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), blob, path)
        # Nothing the engine or the media publisher owns is part of this release.
        self.assertEqual(git("diff", "--name-only", R0166, self.release, "--", "library", "production", "encoders",
                             "rbds", "aircheck", "spoken", "active_messages", "hardware", "weather/publication.py",
                             "weather/provenance.py", "isadoraair/wx_alert_state.py"), "")

    def test_chain_identifies_r0167_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 168)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0166", R0166), ("r0167", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0167")
        self.assertEqual(installed_release_id(R0166), "r0166")
        for commit in (TEST_FIX, CORRECTION, *ENGINEERING):
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations", "docs/releases")
        before = git("ls-tree", "-r", R0166, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] not in RELEASE_FILES], before)

    def test_manifest_declares_the_actual_migration_restarts_and_no_other_change(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0167", "r0166", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0166")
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
        self.assertEqual(set(git("diff", "--name-status", R0166, self.release, "--",
                                 ":(glob)**/migrations/**").splitlines()),
                         {f"A\t{app}/migrations/{name}.py" for app, name in (ref.split(".", 1) for ref in MIGRATIONS)})
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0166,
        )), [])

    def test_trusted_plan_restarts_no_engine_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0166, "r0167", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0166", R0166, self.release, ("r0167",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))                  # no engine restart, so no restart-safety gate
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), (MIGRATIONS, "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_static_dependency_managed_unit_nginx_or_protected_runtime_change(self):
        self.assertEqual(git("diff", "--name-only", R0166, self.release, "--", ":(glob)**/static/**", "static",
                             ":(glob)**/requirements*.txt", "isadoraair/runtime_requirements.py",
                             "deploy/updater_runtime", "deploy/updater_bootstrap", "deploy/updater_attestations",
                             "deploy/*.timer", "deploy/*.socket", "deploy/isadoraair.nginx",
                             "deploy/isadoraair-locations.conf", "isadoraair/static_storage.py",
                             "isadoraair/static_generations.py", "isadoraair/wsgi.py", ":(glob)updatecenter/*.py",
                             "isadoraair_updater", "protected_bootstrap"), "")
        # No systemd unit template differs from r0166 (the five Weather timer services are byte-identical), so the
        # manifest declares no unit change and the updater's unit-intent check holds.
        self.assertEqual(git("diff", "--name-only", R0166, self.release, "--", "deploy/*.service"), "")
        for path in sorted(WX_SERVICE_TEMPLATES):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0166}:{path}"), path)
        # The only settings change is the optional private-file location (default outside the repository).
        added = [line for line in git("diff", "-U0", R0166, self.release, "--", "isadoraair/settings.py").splitlines()
                 if line.startswith("+") and not line.startswith("+++")]
        self.assertEqual(sum("IWEATHER_STATION_CONFIG = config(" in line for line in added), 1)
        self.assertEqual(sum(not line.startswith("+#") for line in added), 1)
        self.assertEqual(self.release_blob("isadoraair/settings.py").count("TRACK_ANALYSIS_BACKEND = config("), 1)
        # The only template change is the new admin lookup page, served by Gunicorn (no static collection).
        self.assertEqual(git("diff", "--name-status", R0166, self.release, "--", ":(glob)**/templates/**",
                             "templates"), f"A\t{ACCEPTED_TEMPLATE}")
        descriptor = json.loads(git("show", f"{self.release}:deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        self.assertEqual(git("rev-parse", f"{self.release}:deploy/updater_runtime"),
                         git("rev-parse", f"{R0166}:deploy/updater_runtime"))
        policy = self.policy.as_mapping()
        self.assertEqual(policy[previous.RECORDER], "INSTALL_ONLY")
        self.assertEqual([policy[f"{unit}.service"] for unit in RESTARTS], ["ENABLE_NOW"] * 2)
        for unit in NOT_RESTARTED:
            self.assertNotIn(unit, self.manifest["services_requiring_restart"], unit)

    def release_blob(self, path):
        return git("show", f"{self.release}:{path}")

    def test_the_engine_never_runs_changed_weather_code_beyond_the_voice_schedule_query(self):
        changed = []
        for path in git("diff", "--name-only", R0166, self.release).splitlines():
            package, _, name = path.rpartition("/")
            if (path.endswith(".py") and package in ("weather", "isadoraair") and name != "settings.py"
                    and not name.startswith("test_")):
                changed.append((package, name[:-3]))
        self.assertGreaterEqual(len(changed), 14)
        files = [path for path in git("ls-tree", "-r", "--name-only", self.release).splitlines()
                 if path.endswith(".py") and not path.startswith(("weather/", "weather_ingest/", "deploy/", "docs/"))
                 and "/tests/" not in path and not path.rpartition("/")[2].startswith("test_")
                 and "/migrations/" not in path and not path.startswith("isadoraair/wx_")]
        importers = set()
        for path in files:
            text = git("show", f"{self.release}:{path}")
            for package, module in changed:
                dotted = package.replace("/", ".")
                if re.search(rf"^\s*(from\s+{re.escape(dotted)}\s+import\s+[^\n#]*\b{module}\b"
                             rf"|from\s+{re.escape(dotted)}\.{module}\s+import|import\s+{re.escape(dotted)}\.{module}\b)",
                             text, re.MULTILINE):
                    importers.add(path)
        self.assertEqual(importers, OUTSIDE_IMPORTERS)
        voice = git("show", f"{self.release}:isadoraair/runtime_requirements.py")
        self.assertIn('WeatherConfig.objects.filter(pk=1).only("voice_schedule")', voice)

    def test_global_analysis_default_and_encoder_format_are_unchanged(self):
        for commit in (R0166, self.release):
            settings = git("show", f"{commit}:isadoraair/settings.py").splitlines()
            self.assertIn('TRACK_ANALYSIS_BACKEND = config("TRACK_ANALYSIS_BACKEND", default="legacy")', settings)
            self.assertIn("ENCODER_CONFIG_FORMAT_VERSION = 8",
                          git("show", f"{commit}:encoders/services/lkg.py").splitlines(), commit)

    def test_release_documents_carry_the_passkey_prerequisite_and_station_plans(self):
        notes = git("show", f"{self.release}:docs/releases/r0167.md")
        runbook = git("show", f"{self.release}:docs/releases/r0167_installation.md")
        for text in (notes, runbook):
            self.assertIn("weather.0011_iweather_observations_identity", text)
            self.assertIn("isadoraair-monitoring", text)
            self.assertIn("passkey", text)
        self.assertIn("Preserve KOGR's GW3000 passkey (mandatory; the installation is not started without it)", runbook)
        self.assertIn("/etc/isadoraair/iweather.json", runbook)
        flat = " ".join(runbook.replace("**", "").split())
        self.assertIn("the audio engine is not restarted and playout is not interrupted", flat)
        self.assertIn("if the plan lists the engine, stop and do not submit it", flat)
        for unit in ("wx-alert-beep.timer", "isadoraair-analyze.timer", "wx-update-local-data.timer",
                     "amber-alert-poll.timer"):
            self.assertIn(unit, runbook)
        self.assertIn("Update Center only advances releases", runbook)
        for step in ("K0", "K1", "K2", "K3", "K4", "K5", "K6", "K7", "K8",
                     *(f"W{number}" for number in range(1, 11))):
            self.assertIn(f"| {step} |", runbook, step)
        for text in ("Track 51519", "Weather/wrje_weather_report.mp3", "KSTJ", "alert pipeline",
                     "Native forecasts are a later phase", "separate authorization", "natural"):
            self.assertIn(text, runbook, text)
        for track in ("37635", "37636", "37637"):
            self.assertIn(track, runbook)
        self.assertIn("Do not create artificial alerts", flat)

    def test_passkey_command_in_the_runbook_matches_the_operator_documentation(self):
        documented = git("show", f"{self.release}:docs/IWEATHER_OBSERVATIONS.md")
        runbook = git("show", f"{self.release}:docs/releases/r0167_installation.md")

        def block(text):
            return re.search(r"sudo python3 - <<'EOF'\n(.*?)\nEOF\n", text, re.DOTALL).group(1)

        self.assertEqual(block(runbook), block(documented))


class R0167MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_preserves_the_r0166_state(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0166, "r0167", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        target_nodes = {tuple(ref.split(".", 1)) for ref in MIGRATIONS}
        baseline = sorted(set(leaves).difference(target_nodes, LATER_MIGRATIONS).union(BASELINE_MIGRATIONS))
        table = "weather_weatherconfig"
        try:
            executor.migrate(baseline)
            columns = {c.name for c in connection.introspection.get_table_description(connection.cursor(), table)}
            self.assertNotIn("observation_provider", columns)
            apps = executor.loader.project_state(baseline).apps
            apps.get_model("weather", "WeatherConfig").objects.update_or_create(pk=1, defaults={
                "nws_alert_zone": "KSC143", "voice_schedule": [["day", 0, 23]],
                "alert_sound_enabled": False, "alert_sound_trigger_events": [],
            })
            raw = build_probe_payload(release_id="r0167", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0167 (as in r0166's test).
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted(MIGRATIONS + LATER_REFS))
            self.assertEqual({operation["classification"] for entry in probe["plan"]
                              for operation in entry["operations"]}, {"additive"})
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
                plan, probe, current, "r0167-fixture", migration_already_started=False, trusted_tip=release,
            ), MIGRATIONS)
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            migrated = MigrationExecutor(connection).migrate(leaves).apps
            columns = {c.name for c in connection.introspection.get_table_description(connection.cursor(), table)}
            self.assertLessEqual({"observation_provider", "nws_observation_station", "observation_fallback_enabled",
                                  "nws_contact_email", "identity_seeded"}, columns)
            config = migrated.get_model("weather", "WeatherConfig").objects.get(pk=1)     # existing station kept
            self.assertEqual((config.nws_alert_zone, config.voice_schedule, config.alert_sound_enabled,
                              config.alert_sound_trigger_events), ("KSC143", [["day", 0, 23]], False, []))
            # An upgraded station has chosen nothing: the unset values mean "as before".
            self.assertEqual((config.observation_provider, config.nws_observation_station,
                              config.observation_fallback_enabled, config.nws_contact_email,
                              config.spoken_station_name, config.spoken_frequency, config.spoken_locality,
                              config.spoken_fallback_locality, config.time_of_day_greeting, config.forecast_intro,
                              config.forecast_signoff, config.forecast_include_conditions, config.identity_seeded),
                             ("", "", False, "", "", "", "", "", False, "", "", True, False))
            self.assertEqual((config.temperature_product_enabled, config.conditions_product_enabled,
                              config.forecast_product_enabled), (None, None, None))
            final = build_probe_payload(release_id="r0167", target_commit=release)
            self.assertEqual(final["plan"], [])
            self.assertEqual(final["applied"], sorted(probe["applied"] + list(MIGRATIONS) + list(LATER_REFS)))
        finally:
            MigrationExecutor(connection).migrate(leaves)
