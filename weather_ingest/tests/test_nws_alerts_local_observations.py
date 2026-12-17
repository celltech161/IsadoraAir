"""E1: NWS alerts never wait for the local weather station."""
import unittest
from unittest.mock import patch

from weather_ingest.tests.nws_support import PollerHarness, feature, update_local_wx_data

REAL_TRIGGER = update_local_wx_data._trigger_current_temp       # the harness replaces it


class LocalObservationTests(PollerHarness):
    """E1, through the poller's real main body."""

    def setUp(self):
        super().setUp()
        self.observations = self.tmp / "latest_weather.json"
        p = patch.object(update_local_wx_data, "DATA_FILE", str(self.observations))
        p.start()
        self.addCleanup(p.stop)

    def main_body(self, *features):
        self.feed(*features)
        update_local_wx_data._main_body()

    def test_alerts_are_processed_without_any_local_observation_file(self):
        self.main_body(feature())
        self.assertEqual(len(self.snapshot()), 1)
        self.assertTrue((self.tmp / "alert.txt").exists())
        self.assertEqual(self.coordinator_runs, 1)
        self.main_body()
        self.assertEqual(self.snapshot(), [])

    def test_damaged_observations_still_fail_the_run_but_after_the_alerts(self):
        for content in ("", "{", "[]"):
            with self.subTest(content=content):
                (self.tmp / "active_watches_warnings.json").unlink(missing_ok=True)
                self.observations.write_text(content)
                with self.assertRaises(Exception):
                    self.main_body(feature())
                self.assertEqual(len(self.snapshot()), 1)

    def test_a_changed_headline_without_observations_does_not_start_the_temperature_announcement(self):
        for present, calls in ((False, 0), (True, 1)):
            if present:
                self.observations.write_text("{}")
            with patch.object(update_local_wx_data.subprocess, "Popen") as popen:
                REAL_TRIGGER()
            self.assertEqual(popen.call_count, calls)


if __name__ == "__main__":
    unittest.main()
