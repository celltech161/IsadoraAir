"""iWeather: the updater's own classifier proves both new migrations additive (unattended install path), and each
stays on its app's single linear chain."""
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase

from updatecenter.management.commands import updatecenter_probe

MIGRATIONS = ("library.0110_category_analysis_backend", "weather.0010_weatherconfig_iweather_alerts")


class IWeatherMigrationTests(SimpleTestCase):
    def test_the_updater_classifies_every_operation_additive(self):
        loader = MigrationLoader(None, ignore_no_migrations=True)
        for ref in MIGRATIONS:
            with self.subTest(ref):
                plan, = updatecenter_probe._serialize_exact_plan(loader, [ref])
                self.assertTrue(plan["operations"])
                self.assertEqual(updatecenter_probe.extract_manual_operations([plan]), [], plan["operations"])
                app, name = ref.split(".")
                (leaf,) = loader.graph.leaf_nodes(app)
                self.assertIn((app, name), loader.graph.forwards_plan(leaf))
