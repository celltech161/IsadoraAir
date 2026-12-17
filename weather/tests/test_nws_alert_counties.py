"""The multi-county NWS alert setting: model and bridge.  No network."""
import json
from io import StringIO

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase

from isadoraair import nws_counties
from weather.models import WeatherConfig

EIGHT = ["MOC087", "MOC003", "MOC021", "MOC165", "KSC043", "KSC005", "KSC103", "KSC209"]


def bridge():
    out = StringIO()
    call_command("dump_weather_config", stdout=out)
    return json.loads(out.getvalue())


class ModelTests(TestCase):
    def setUp(self):
        self.cfg = WeatherConfig.load()

    def test_null_keeps_the_single_code_exactly(self):
        self.assertIsNone(self.cfg.nws_alert_counties)
        WeatherConfig.objects.update(nws_alert_zone="KSZ034")
        self.cfg.refresh_from_db()
        self.cfg.save()
        self.cfg.refresh_from_db()
        self.assertEqual((self.cfg.nws_alert_zone, self.cfg.nws_alert_counties), ("KSZ034", None))
        self.assertEqual(self.cfg.alert_coverage(), (["KSZ034"], "legacy", []))

    def test_save_validates_and_normalizes_without_the_admin(self):
        self.cfg.nws_alert_counties = [" moc021", "KSC043", "MOC021"]
        self.cfg.save()
        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.nws_alert_counties, ["MOC021", "KSC043"])
        for bad in (["KSC998"], ["KSZ034"], [], "MOC021", [1], {"MOC021": 1},
                    sorted(nws_counties.catalogue()["counties"])[:51]):
            for update_fields in (None, ["nws_alert_counties"]):
                with self.subTest(bad=str(bad)[:30], update_fields=update_fields):
                    self.cfg.nws_alert_counties = bad
                    with self.assertRaises(ValidationError):
                        self.cfg.save(update_fields=update_fields)
        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.nws_alert_counties, ["MOC021", "KSC043"])

    def test_the_single_code_stays_inside_the_list_for_older_software(self):
        self.cfg.nws_alert_zone = "KSC143"
        self.cfg.nws_alert_counties = ["MOC021", "KSC043"]
        self.cfg.save(update_fields=["nws_alert_counties"])
        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.nws_alert_zone, "MOC021")
        self.cfg.nws_alert_zone = "KSC043"
        self.cfg.save()
        self.assertEqual(self.cfg.nws_alert_zone, "KSC043")

    def test_unrelated_saves_never_touch_the_setting(self):
        WeatherConfig.objects.update(nws_alert_counties=["KSC998"])       # e.g. written by hand in SQL
        self.cfg.refresh_from_db()
        self.cfg.alert_sound_enabled = False
        self.cfg.save(update_fields=["alert_sound_enabled"])
        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.nws_alert_counties, ["KSC998"])
        codes, source, problems = self.cfg.alert_coverage()
        self.assertEqual((codes, source, len(problems)), ([], "counties", 1))

    def test_the_bridge_exposes_the_effective_list_and_both_settings(self):
        WeatherConfig.objects.update(nws_alert_zone="KSC143")
        data = bridge()
        self.assertEqual((data["nws_alert_counties"], data["nws_alert_counties_configured"], data["nws_alert_zone"]),
                         (["KSC143"], None, "KSC143"))
        self.cfg.refresh_from_db()
        self.cfg.nws_alert_counties = EIGHT
        self.cfg.save()
        data = bridge()
        self.assertEqual((data["nws_alert_counties"], data["nws_alert_counties_configured"]), (EIGHT, EIGHT))
        WeatherConfig.objects.update(nws_alert_counties=["KSC998"])
        data = bridge()                                 # ingestion sees the bad value and reports it, never []
        self.assertEqual(data["nws_alert_counties_configured"], ["KSC998"])
        self.assertTrue(nws_counties.resolve_coverage(data["nws_alert_counties_configured"], "KSC143")[2])
