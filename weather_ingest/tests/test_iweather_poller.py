"""The five-minute poller with each observation source: alerts first, observations apart from them."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import requests

from weather_ingest.tests.nws_support import PollerHarness, feature, update_local_wx_data as poller
from weather_ingest.tests.test_observation_providers import Gw3000Tests, kstj


class Answer:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


class PollerObservationCase(PollerHarness):
    def setUp(self):
        super().setUp()
        self.now = datetime.now(timezone.utc)
        self.order, self.reply = [], None
        real = poller.update_wx_alerts

        def alerts():
            self.order.append("alerts")
            real()
        self.replace(DATA_FILE=str(self.tmp / "latest_weather.json"), SKY_FILE=str(self.tmp / "sky_condition.json"),
                     PROCESSED_FILE=str(self.tmp / "processed_weather.json"), update_wx_alerts=alerts,
                     RDS_FILE_1=str(self.tmp / "rds_temp.txt"), RDS_FILE_2=str(self.tmp / "rds_wind.txt"),
                     PRESSURE_HISTORY_FILE=str(self.tmp / "pressure_history.json"),
                     get_nws_cloud_cover=lambda force_refresh=False: ({}, 0.0, 10))

    def replace(self, **names):
        for name, value in names.items():
            p = patch.object(poller, name, value)
            p.start()
            self.addCleanup(p.stop)

    def station(self, provider, answer=None, **settings):
        self.replace(CFG={**poller.CFG, "observation_provider": provider, "nws_observation_station": "KSTJ",
                          "nws_user_agent": "IsadoraAir-iWeather/1.0", **settings})
        real_get = poller.session.get

        def get(url, *args, **kwargs):
            if "/observations" not in url:
                return real_get(url, *args, **kwargs)
            self.order.append("observations")
            reply = self.reply if self.reply is not None else answer
            if isinstance(reply, Exception):
                raise reply
            return Answer(reply)
        p = patch.object(poller.session, "get", get)
        p.start()
        self.addCleanup(p.stop)

    def gateway(self, minutes_old=0):
        at = self.now - timedelta(minutes=minutes_old)
        (self.tmp / "latest_weather.json").write_text(json.dumps(
            {**Gw3000Tests.REPORT, "PASSKEY": "S3CRET", "timestamp": at.isoformat()}))

    def run_poller(self):
        self.feed(feature())
        poller._main_body()

    def read(self, name):
        return json.loads((self.tmp / name).read_text())

    def rds(self):
        return [(self.tmp / name).read_text() if (self.tmp / name).exists() else None
                for name in ("rds_temp.txt", "rds_wind.txt")]


class PollerObservationTests(PollerObservationCase):
    def test_a_gateway_station(self):
        self.station("gw3000")
        self.gateway()
        self.run_poller()
        self.assertEqual(self.rds()[0].split(" | ")[0], "Temp: 43F")
        self.assertIn("Barometer: 30.12", self.rds()[1])
        self.assertNotIn("S3CRET", (self.tmp / "processed_weather.json").read_text())
        self.assertNotIn("S3CRET", (self.tmp / "observation_status.json").read_text())
        self.assertTrue(self.read("observation_status.json")["ok"])
        self.assertEqual(self.read("sky_condition.json")["observations"], "gw3000")

    def test_a_silent_gateway_is_an_outage_and_the_alerts_go_on(self):
        self.station("gw3000")
        self.gateway()
        self.run_poller()
        self.gateway(minutes_old=40)
        self.run_poller()
        self.assertEqual(len(self.snapshot()), 1)
        self.assertEqual(self.rds(), ["", ""])                  # old conditions are not broadcast as the present ones
        self.assertFalse(self.read("observation_status.json")["ok"])

    def test_an_nws_station_after_the_alerts(self):
        self.station("nws", kstj(timestamp=self.now.isoformat()))
        self.run_poller()
        self.assertEqual(self.order, ["alerts", "observations"])
        self.assertEqual(self.rds()[0].split(" | ")[0], "Temp: 35F")
        self.assertEqual(self.read("sky_condition.json")["source_used"], "OBSERVATION")
        self.assertFalse((self.tmp / "processed_weather.json").exists())

    def test_an_nws_outage_does_not_fail_the_run_or_the_alerts(self):
        self.station("nws", requests.exceptions.ReadTimeout())
        self.run_poller()
        self.assertEqual(len(self.snapshot()), 1)
        status = self.read("observation_status.json")
        self.assertEqual((status["ok"], status["stage"]), (False, "retrieval"))
        self.assertEqual(self.rds(), [None, None])

    def test_no_provider_is_complete_and_makes_no_observation_request(self):
        self.station("none")
        self.run_poller()
        self.assertEqual((self.order, len(self.snapshot())), (["alerts"], 1))
        self.assertFalse((self.tmp / "observation_status.json").exists())
        self.assertEqual(self.rds(), [None, None])

    def test_failed_alerts_do_not_stop_the_observations(self):
        self.station("gw3000")
        self.gateway()
        self.replace(update_wx_alerts=lambda: (_ for _ in ()).throw(RuntimeError("alerts")))
        with self.assertRaisesRegex(RuntimeError, "alerts"):
            poller._main_body()
        self.assertTrue(self.read("observation_status.json")["ok"])

    def test_the_pressure_trend_needs_three_hours_of_the_same_source(self):
        self.station("gw3000")
        self.gateway()
        self.run_poller()
        self.assertIsNone(self.read("sky_condition.json")["pressure_trend"])


class FallbackTests(PollerObservationCase):
    """The NWS station that stands in for a silent gateway."""

    def with_fallback(self, answer=None, **settings):
        self.station("gw3000", answer if answer is not None else kstj(timestamp=self.now.isoformat()),
                     observation_fallback_enabled=True, **settings)

    def announced(self):
        """What every announcer would use now."""
        return poller.observation_providers.current_observation(poller.CFG, self.tmp, datetime.now(timezone.utc))

    def test_a_reporting_gateway_is_used_and_the_nws_is_not_asked(self):
        self.with_fallback()
        self.gateway()
        self.run_poller()
        self.assertEqual((self.order, self.announced().provider), (["alerts"], "gw3000"))
        status = self.read("observation_status.json")
        self.assertEqual((status["active"], status["outage"]), ("gw3000", None))

    def test_failover_and_recovery(self):
        self.with_fallback()
        self.gateway(minutes_old=40)
        self.run_poller()
        self.assertEqual(self.order, ["alerts", "observations"])
        self.assertEqual(self.announced().station_id, "KSTJ")
        # RadioText and the sky come from the same report as the announcements, and say whose it is.
        self.assertEqual(self.rds()[0].split(" | ")[0], "KSTJ: 35F")
        self.assertTrue(self.rds()[1].startswith("KSTJ "), self.rds())
        self.assertEqual(self.read("sky_condition.json")["observations"], "nws")
        self.assertFalse((self.tmp / "processed_weather.json").exists())
        status = self.read("observation_status.json")
        self.assertEqual((status["provider"], status["active"], status["ok"], status["outage"]["fallback_used"]),
                         ("gw3000", "nws", False, True))
        self.gateway()
        self.run_poller()
        self.assertEqual((self.announced().provider, self.rds()[0].split(" | ")[0]), ("gw3000", "Temp: 43F"))
        self.assertEqual(self.read("sky_condition.json")["observations"], "gw3000")
        status = self.read("observation_status.json")
        self.assertEqual((status["active"], status["ok"], status["outage"]), ("gw3000", True, None))
        self.assertTrue(status["last_outage"]["fallback_used"])

    def test_a_late_gateway_is_still_used_while_the_stand_in_is_made_ready(self):
        self.with_fallback()
        self.gateway(minutes_old=10)
        self.run_poller()
        self.assertEqual((self.order, self.announced().provider), (["alerts", "observations"], "gw3000"))
        self.assertTrue((self.tmp / poller.wx_observations.NWS_OBSERVATION_FILENAME).exists())

    def test_a_gateway_without_a_temperature_gives_way_as_a_whole(self):
        self.with_fallback()
        (self.tmp / "latest_weather.json").write_text(json.dumps(
            {"timestamp": self.now.isoformat(), "humidity": "99", "windspeedmph": "77"}))
        self.run_poller()
        seen = self.announced()
        self.assertEqual(seen.provider, "nws")
        self.assertNotEqual((seen.get("humidity_pct"), seen.get("wind_speed_mph")), (99.0, 77.0))

    def test_a_stale_nws_report_is_not_used(self):
        self.with_fallback(kstj(timestamp=(self.now - timedelta(hours=3)).isoformat()))
        self.gateway()
        self.run_poller()
        self.gateway(minutes_old=40)
        self.run_poller()
        self.assertIsNone(self.announced())
        self.assertEqual(self.rds(), ["", ""])
        self.assertEqual(self.read("observation_status.json")["active"], "")

    def test_both_sources_unavailable_leaves_the_alerts_alone(self):
        self.with_fallback(requests.exceptions.ReadTimeout())
        self.gateway(minutes_old=40)
        self.run_poller()
        self.assertIsNone(self.announced())
        self.assertEqual(len(self.snapshot()), 1)
        status = self.read("observation_status.json")
        self.assertEqual((status["active"], status["fallback"]["stage"], status["outage"]["fallback_used"]),
                         ("", "retrieval", False))

    def test_a_stored_nws_report_bridges_a_failed_request(self):
        self.with_fallback()
        self.gateway(minutes_old=40)
        self.run_poller()
        stored = self.read(poller.wx_observations.NWS_OBSERVATION_FILENAME)
        stored["observed_at"] = (self.now - timedelta(minutes=50)).isoformat()
        stored["received_at"] = stored["observed_at"]
        (self.tmp / poller.wx_observations.NWS_OBSERVATION_FILENAME).write_text(json.dumps(stored))
        self.reply = requests.exceptions.ReadTimeout()
        self.run_poller()
        self.assertEqual(self.announced().station_id, "KSTJ")

    def test_off_by_default_and_only_for_a_selected_gateway(self):
        self.station("gw3000", kstj(timestamp=self.now.isoformat()))
        self.gateway(minutes_old=40)
        self.run_poller()
        self.assertEqual((self.order, self.announced()), (["alerts"], None))
        self.station("", kstj(timestamp=self.now.isoformat()), observation_fallback_enabled=True)
        self.run_poller()
        self.assertNotIn("observations", self.order)

    def test_the_pressure_history_of_both_sources_is_kept_apart(self):
        self.with_fallback()
        self.gateway()
        self.run_poller()
        self.gateway(minutes_old=40)
        self.run_poller()
        kept = [entry["source"] for entry in self.read("pressure_history.json")]
        self.assertEqual(kept, ["gw3000", "nws:KSTJ"])


class SkyWordingTests(unittest.TestCase):
    def test_each_kind_of_wintry_weather_keeps_its_name(self):
        for reported, words in (("Light Snow", "light snow"), ("Heavy Snow", "heavy snow"), ("Snow", "snow"),
                                ("Light Freezing Rain", "light freezing rain"),
                                ("Freezing Drizzle", "freezing drizzle"), ("Light Ice Pellets", "light sleet"),
                                ("Heavy Sleet", "heavy sleet"), ("Light Rain and Snow", "light rain and snow"),
                                ("Freezing Rain and Sleet", "freezing rain and sleet"),
                                ("Heavy Snow and Blowing Snow", "heavy snow and blowing snow")):
            with self.subTest(reported=reported):
                self.assertEqual(poller.sky_words(1.0, False, reported, 0), f"Cloudy with {words}")
                self.assertEqual(poller.sky_words(None, False, reported, 0), f"Unknown with {words}")

    def test_the_established_wording_is_unchanged(self):
        for reported, rate, words in (("Light Rain", 0, "with light rain showers"), ("Rain", 0.4, "with steady rain"),
                                      ("Thunderstorm", 0, "with storms in the area"), ("Fog/Mist", 0, "with fog/mist"),
                                      ("Cloudy", 0, ""), ("Drizzle", 0, "with drizzle")):
            with self.subTest(reported=reported):
                self.assertEqual(poller.sky_words(1.0, False, reported, rate), f"Cloudy {words}".strip())

    def test_without_cloud_layers_only_what_was_reported_is_said(self):
        self.assertEqual(poller.sky_words(None, False, "Mostly Cloudy", 0), "Mostly cloudy")
        for nothing in ("Unknown", "", None, "Error", "HTTP 500"):
            self.assertEqual(poller.sky_words(None, False, nothing, 0), "Unknown")
        self.assertEqual(poller.sky_words(None, False, "Unknown", 0.1), "Unknown with rain showers")


class AlertTriggerTests(unittest.TestCase):
    def test_an_enabled_temperature_announcement_is_refreshed_whatever_its_source(self):
        for provider, choice, started in (("none", True, True), ("none", None, False), ("none", False, False),
                                          ("gw3000", None, True), ("nws", True, True), ("gw3000", False, False)):
            with self.subTest(provider=provider, choice=choice), \
                    patch.object(poller, "CFG", {"observation_provider": provider,
                                                 "products": {"temperature": choice}}), \
                    patch.object(poller.subprocess, "Popen") as popen:
                poller._trigger_current_temp()
                self.assertEqual(popen.called, started)
