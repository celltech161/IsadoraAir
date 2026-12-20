"""The two Release D migrations are additive to the protected updater, and an existing station keeps its data."""
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from updatecenter.management.commands.updatecenter_probe import build_probe_payload

BASELINE = (("weather", "0013_weatherconfig_forecast_music_bed"), ("rbds", "0016_rename_dynamic_ps_mode_4"))
TARGETS = ("weather.0014_weatherconfig_rbds_weather_radiotext", "rbds.0017_alter_rbdsmessage_source_type")


class ReleaseDMigrationTests(TransactionTestCase):
    def test_the_updater_classifies_both_as_additive_and_existing_rows_are_unchanged(self):
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        targets = {tuple(ref.split(".", 1)) for ref in TARGETS}
        baseline = sorted(set(leaves).difference(targets).union(BASELINE))
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            apps.get_model("weather", "WeatherConfig").objects.update_or_create(pk=1, defaults={
                "nws_alert_zone": "MOC021", "voice_schedule": [["day", 0, 23]], "observation_provider": "nws",
                "spoken_locality": "St Joseph"})
            apps.get_model("weather", "WeatherAlertType").objects.create(
                name="Tornado Warning", announce=True, reminder=True, beep=True, critical=True)
            apps.get_model("rbds", "RBDSMessage").objects.create(
                name="Temp", source_type="file", file_path="/var/lib/isadoraair/weather/rds_temp.txt", enabled=True)

            probe = build_probe_payload()
            self.assertEqual({entry["ref"] for entry in probe["plan"]}, set(TARGETS))
            operations = {entry["ref"]: [(op["operation"], op["classification"]) for op in entry["operations"]]
                          for entry in probe["plan"]}
            self.assertEqual(operations["weather.0014_weatherconfig_rbds_weather_radiotext"],
                             [("AddField", "additive")] * 3)
            self.assertEqual(operations["rbds.0017_alter_rbdsmessage_source_type"], [("AlterField", "additive")])
            self.assertEqual(probe["manual_operations"], [])

            migrated = MigrationExecutor(connection).migrate(leaves).apps
            config = migrated.get_model("weather", "WeatherConfig").objects.get(pk=1)
            self.assertEqual((config.nws_alert_zone, config.voice_schedule, config.observation_provider,
                              config.spoken_locality), ("MOC021", [["day", 0, 23]], "nws", "St Joseph"))
            # Nothing is switched on, and no type's choice is made for the station.
            self.assertEqual((config.rbds_weather_mode, config.rbds_amber_enabled), ("off", False))
            row = migrated.get_model("weather", "WeatherAlertType").objects.get(name="Tornado Warning")
            self.assertEqual((row.announce, row.reminder, row.beep, row.critical, row.radiotext),
                             (True, True, True, True, None))
            message = migrated.get_model("rbds", "RBDSMessage").objects.get(name="Temp")
            self.assertEqual((message.source_type, message.enabled), ("file", True))
            self.assertEqual(build_probe_payload()["plan"], [])
        finally:
            MigrationExecutor(connection).migrate(leaves)
