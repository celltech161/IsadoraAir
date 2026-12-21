"""E3: the beep and the alert references in the temperature and forecast announcements end with the alert, also while
NWS is unreachable."""
import json
import os
import unittest
from datetime import timedelta
from unittest.mock import Mock, patch

from weather_ingest.tests.nws_support import (
    NOW, Clock, PollerHarness, feature, nws_alerts, update_local_wx_data,
)
from weather_ingest.tests.test_speech_paths import PROJECT_ROOT, current_temp, wx_forecast

import wxconfig  # noqa: E402  (on the path through test_speech_paths)

with patch.object(wxconfig, "resolve_weather_data_dir", return_value=PROJECT_ROOT / ".nonexistent-test-weather-data"):
    import wx_alert_beep  # noqa: E402


class ExpiryHarness(PollerHarness):
    def setUp(self):
        super().setUp()
        self.fired = []
        for target, name, value in (
            (current_temp, "DATA_DIR", self.tmp),
            (current_temp, "datetime", Clock), (wx_forecast, "datetime", Clock),
            (wx_forecast, "WATCHWARN_FILE", str(self.tmp / "active_watches_warnings.json")),
        ):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.at(NOW)

    def beeps(self):
        return nws_alerts.beep_due(self.tmp, Clock.at)

    def outputs(self):
        return self.beeps(), current_temp.get_alert_summary(), wx_forecast._build_alert_block()

    def outage(self):
        self.feed(status_code=503)
        update_local_wx_data.update_wx_alerts()


class ExpiryDuringOutageTests(ExpiryHarness):
    def test_everything_stops_at_the_end_of_the_alert_even_without_another_poll(self):
        self.cycle(feature(expires=NOW + timedelta(minutes=30)))
        beep, temperature, forecast = self.outputs()
        self.assertTrue(beep)
        self.assertIn("Tornado Warning", temperature)
        self.assertIn("A Tornado Warning is in effect for Saline County until", forecast)
        self.assertIn(". Tornado.", forecast)
        self.at(NOW + timedelta(minutes=29))
        self.assertTrue(all(self.outputs()))
        self.at(NOW + timedelta(minutes=30))
        self.assertEqual(self.outputs(), (False, "", ""))

    def test_failed_polls_also_clear_the_plain_files_at_the_end(self):
        self.cycle(feature(expires=NOW + timedelta(minutes=30)))
        self.at(NOW + timedelta(minutes=10))
        self.outage()
        self.assertTrue((self.tmp / "alert.txt").exists())
        self.assertIn("Tornado Warning", (self.tmp / "warn.txt").read_text())
        self.at(NOW + timedelta(minutes=31))
        self.outage()
        self.assertFalse((self.tmp / "alert.txt").exists())
        self.assertEqual((self.tmp / "warn.txt").read_text(), "")

    def test_one_of_two_alerts_ends(self):
        self.cycle(feature(etn="0001", expires=NOW + timedelta(minutes=30), what="First."),
                   feature("Flood Warning", phen="FL", etn="0002", expires=NOW + timedelta(hours=5), what="River."))
        self.at(NOW + timedelta(hours=1))
        beep, temperature, forecast = self.outputs()
        self.assertFalse(beep)                                      # a flood warning is no beep event
        self.assertIn("Flood Warning", temperature)
        self.assertNotIn("Tornado", temperature)
        self.assertNotIn("First.", forecast)
        self.assertIn("River.", forecast)

    def test_a_still_active_alert_keeps_beeping_through_an_outage(self):
        self.cycle(feature(expires=NOW + timedelta(hours=3)))
        for minutes in (5, 60, 170):
            self.at(NOW + timedelta(minutes=minutes))
            self.outage()
            self.assertTrue(self.beeps(), minutes)

    def test_the_full_description_ends_with_the_message_and_the_reminder_and_beep_with_the_event(self):
        """iWeather: the description is repeated only while its message is current; the short reminder and the beep
        continue until the event's end (never longer than 24 hours after the last evidence)."""
        self.cycle(feature(expires=NOW + timedelta(hours=1), ends=NOW + timedelta(hours=9)))
        entry, = self.snapshot()
        self.assertEqual(nws_alerts.wx_alert_state._entry_deadline("nws", entry), NOW + timedelta(hours=1))
        self.at(NOW + timedelta(hours=1))
        beep, temperature, forecast = self.outputs()
        self.assertEqual(beep, True)
        self.assertIn("Tornado Warning", temperature)
        # (B4) The forecast no longer repeats the description, but the type's reminder continues in the
        # stale-source wording, as the temperature announcement's does, until the event's end.
        self.assertNotIn("Take shelter", forecast)
        self.assertIn("According to the last update from the National Weather Service, a Tornado Warning remains in "
                      "effect", forecast)
        self.at(NOW + timedelta(hours=9))
        self.assertEqual(self.outputs(), (False, "", ""))


class SwitchedOffDuringOutageTests(ExpiryHarness):
    """Switched off is not the same as unavailable: every output stops although NWS cannot be asked and the snapshot
    still holds the alert."""

    def switch_off(self):
        self.cfg = {"nws_alerts_enabled": False, "alerts_enabled": False}
        for target, name, value in ((update_local_wx_data, "ALERTS_ENABLED", False),
                                    (wx_forecast, "CFG", {**wx_forecast.CFG, **self.cfg})):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def beep_runs(self, **cfg):
        fire = Mock()
        with patch.object(wx_alert_beep, "DATA_DIR", self.tmp), patch.object(wx_alert_beep, "datetime", Clock), \
                patch.object(wx_alert_beep, "_load_state", return_value={"last_played_iso": None}), \
                patch.object(wx_alert_beep, "_save_state"), \
                patch.object(wx_alert_beep, "load_weather_config", return_value={
                    "alert_sound_enabled": True, "alert_sound_cart_id": 1, "alert_sound_interval_seconds": 600,
                    **cfg}), \
                patch.object(wx_alert_beep.subprocess, "run", fire):
            wx_alert_beep.main()
        return fire.call_count

    def test_beep_reminder_forecast_and_plain_files_stop_although_retrieval_fails(self):
        self.cycle(feature(expires=NOW + timedelta(hours=3)))
        self.assertEqual(self.beep_runs(), 1)
        self.assertIn("Weather alert:", current_temp.build_announcement(None)[0])
        self.switch_off()
        self.at(NOW + timedelta(minutes=5))
        self.assertEqual(self.beep_runs(**self.cfg), 0)                # at once, before any poll
        self.assertNotIn("alert", current_temp.build_announcement(None, alerts_enabled=False)[0].lower())
        self.assertEqual(current_temp.ALERT_LINES, [])
        self.assertEqual(wx_forecast._build_alert_block(), "")
        self.outage()
        self.assertFalse((self.tmp / "alert.txt").exists())
        self.assertEqual((self.tmp / "warn.txt").read_text(), "")
        self.assertTrue(self.snapshot()[0]["text"])                    # what was retrieved is not thrown away

    def test_the_beep_also_stops_for_areas_not_yet_confirmed(self):
        self.cycle(feature(expires=NOW + timedelta(hours=3)))
        self.assertEqual(self.beep_runs(alerts_enabled=False), 0)


class BeepProgramTests(ExpiryHarness):
    """The beep program itself; its interval and event selection are unchanged."""

    def run_beep(self):
        fire = Mock()
        with patch.object(wx_alert_beep, "DATA_DIR", self.tmp), \
                patch.object(wx_alert_beep, "datetime", Clock), \
                patch.object(wx_alert_beep, "_load_state", return_value={"last_played_iso": None}), \
                patch.object(wx_alert_beep, "_save_state") as save, \
                patch.object(wx_alert_beep, "load_weather_config", return_value={
                    "alert_sound_enabled": True, "alert_sound_cart_id": 1, "alert_sound_interval_seconds": 600}), \
                patch.object(wx_alert_beep.subprocess, "run", fire):
            wx_alert_beep.main()
        return fire.call_count, save.call_args

    def test_the_beep_plays_during_the_alert_and_not_after_it(self):
        self.cycle(feature(expires=NOW + timedelta(minutes=30)))
        self.assertEqual(self.run_beep()[0], 1)
        self.at(NOW + timedelta(minutes=31))
        self.assertTrue((self.tmp / "alert.txt").exists())          # no poll has run since
        fired, saved = self.run_beep()
        self.assertEqual((fired, saved.args), (0, ({"last_played_iso": None},)))


class UpgradeTests(ExpiryHarness):
    """Between the upgrade and the first poll there is r0165's snapshot and its plain files.  Neither carries the
    beep or a reminder: they need the alert types of the first poll (a few minutes at most)."""

    def legacy(self, age):
        (self.tmp / "active_watches_warnings.json").write_text(json.dumps(
            [{"event": "Tornado Warning", "text": "T", "text_core": "T", "key": "K",
              "expires": (NOW + timedelta(hours=1)).isoformat(), "ends": None}]))
        for name, text in (("alert.txt", "Alert Active\n"), ("warn.txt", "A Tornado Warning is in effect\n")):
            (self.tmp / name).write_text(text)
            stamp = (NOW - age).timestamp()
            os.utime(self.tmp / name, (stamp, stamp))

    def test_plain_files_are_never_trusted(self):
        self.legacy(timedelta(minutes=1))
        self.assertFalse(self.beeps())
        self.assertEqual(current_temp.get_alert_summary(), "")

    def test_the_first_poll_after_the_upgrade_restores_beep_and_wording(self):
        self.legacy(timedelta(minutes=1))
        self.cycle(feature(expires=NOW + timedelta(minutes=30)))
        self.assertTrue(self.beeps())
        self.assertIn("Tornado Warning", current_temp.get_alert_summary())

    def test_a_damaged_snapshot_is_not_an_error(self):
        self.legacy(timedelta(minutes=1))
        (self.tmp / "active_watches_warnings.json").write_text("{")
        self.assertFalse(self.beeps())
        self.assertEqual(current_temp.get_alert_summary(), "")
        self.outage()


class ForecastBlockTests(ExpiryHarness):
    def test_both_parts_of_one_event_and_the_absorbed_event_after_its_sibling_ends(self):
        body = dict(phen="XH", what="Heat index up to 110.", instruction="Drink water.")
        self.cycle(feature("Extreme Heat Warning", etn="0001", expires=NOW + timedelta(hours=1), **body),
                   feature("Extreme Heat Watch", etn="0002", sig="A", expires=NOW + timedelta(hours=9), **body))
        self.assertEqual(wx_forecast._build_alert_block().count("Heat index"), 1)
        self.at(NOW + timedelta(hours=2))
        self.assertEqual(wx_forecast._build_alert_block().count("Heat index"), 1)
        self.at(NOW + timedelta(hours=9))
        self.assertEqual(wx_forecast._build_alert_block(), "")

    def test_an_r0165_snapshot_without_expiry_is_not_mentioned(self):
        (self.tmp / "active_watches_warnings.json").write_text(json.dumps(
            [{"event": "Tornado Warning", "text": "T", "text_core": "T", "key": "K", "expires": None, "ends": None}]))
        self.assertEqual(wx_forecast._build_alert_block(), "")


if __name__ == "__main__":
    unittest.main()
