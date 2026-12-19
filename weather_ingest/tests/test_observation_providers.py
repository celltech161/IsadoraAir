"""Observation drivers, the common form and what is calculated from it.  Recorded KSTJ answers; no network."""
import json
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from isadoraair import wx_observations as wx
from weather_ingest.lib import observation_providers as providers

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "observations"
NOW = datetime(2026, 12, 19, 2, 5, tzinfo=timezone.utc)
LATEST = json.loads((FIXTURES / "kstj_latest_20261218.json").read_text())
RECENT = json.loads((FIXTURES / "kstj_recent_20261218.json").read_text())


def kstj(**changes):
    """The recorded report with ``property=value`` (a number keeps its unit) or ``property=None`` for "null"."""
    answer = deepcopy(LATEST)
    for name, value in changes.items():
        if isinstance(answer["properties"].get(name), dict):
            answer["properties"][name]["value"] = value
        else:
            answer["properties"][name] = value
    return answer


class Answer:
    def __init__(self, body, status=200):
        self.status_code, self._body = status, body

    def json(self):
        if isinstance(self._body, str):
            return json.loads(self._body)
        return self._body


class Nws:
    """Answers in order, or raises; remembers what was asked."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def __call__(self, url, headers, timeout):
        self.asked.append((url, headers, timeout))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, Answer) else Answer(answer)


class DriverCase(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="isadoraair-observations-")
        self.addCleanup(holder.cleanup)
        self.dir = Path(holder.name)

    def driver(self, *answers, station="KSTJ"):
        self.nws = Nws(*answers)
        return providers.NwsStationDriver(self.dir, station, "IsadoraAir-iWeather/1.0", self.nws)

    def gateway(self, report, at=NOW, wind=None):
        (self.dir / "latest_weather.json").write_text(json.dumps({"timestamp": at.isoformat(), **report}))
        if wind is not None:
            (self.dir / "smoothed_wind.json").write_text(json.dumps({"time": at.isoformat(), **wind}))
        return providers.Gw3000Driver(self.dir)


class NwsParsingTests(DriverCase):
    def parse(self, **changes):
        return providers.parse_nws(kstj(**changes)["properties"], "KSTJ", NOW)

    def test_the_recorded_report_in_the_common_units(self):
        seen = self.parse()
        self.assertEqual((seen.provider, seen.station_id, seen.station_name),
                         ("nws", "KSTJ", "St. Joseph, Rosecrans Memorial Airport"))
        self.assertEqual(seen.observed_at, datetime(2026, 12, 19, 1, 53, tzinfo=timezone.utc))
        self.assertAlmostEqual(seen.get("temperature_f"), 35.06)
        self.assertAlmostEqual(seen.get("dew_point_f"), 26.06)
        self.assertAlmostEqual(seen.get("humidity_pct"), 69.417, places=2)
        self.assertAlmostEqual(seen.get("wind_speed_mph"), 3.355, places=2)        # METAR 03KT
        self.assertAlmostEqual(seen.get("pressure_inhg"), 30.09, places=2)         # METAR A3009
        self.assertEqual((seen.get("wind_direction_deg"), seen.get("cloud_fraction"), seen.get("weather_text")),
                         (210, 0.0, "Clear"))

    def test_what_was_not_reported_is_absent_and_never_zero(self):
        seen = self.parse()
        self.assertNotIn("wind_gust_mph", seen.values)
        self.assertNotIn("rain_last_hour_in", seen.values)
        empty = self.parse(temperature=None, dewpoint=None, windDirection=None, windSpeed=None,
                           barometricPressure=None, relativeHumidity=None, cloudLayers=[], textDescription="")
        self.assertEqual((empty.values, empty.dropped, empty.derived()), ({}, (), {}))

    def test_zero_is_a_reading(self):
        seen = self.parse(temperature=0, windSpeed=0, precipitationLastHour=0)
        self.assertEqual((seen.get("temperature_f"), seen.get("wind_speed_mph"), seen.get("rain_last_hour_in")),
                         (32.0, 0.0, 0.0))

    def test_unknown_units_failed_quality_and_impossible_values_are_dropped_and_named(self):
        raw = kstj(relativeHumidity=900)["properties"]
        raw["temperature"]["unitCode"] = "wmoUnit:K"
        raw["dewpoint"]["qualityControl"] = "X"
        raw["windSpeed"]["value"] = "fast"
        seen = providers.parse_nws(raw, "KSTJ", NOW)
        self.assertEqual(set(seen.dropped), {"temperature_f", "dew_point_f", "wind_speed_mph", "humidity_pct"})
        self.assertAlmostEqual(seen.get("pressure_inhg"), 30.09, places=2)

    def test_calm_variable_and_directed_wind(self):
        for speed, gust, direction, expected in (
                (0, None, 0, ("calm", None)), (3.3, None, 90, ("light", None)), (9, None, None, ("light", None)),
                (24, None, None, ("variable", None)), (24, None, 0, ("from", "North")),
                (3.5, 4.6, 90, ("from", "East")), (0.9, None, 90, ("light", None)),
                (24, 40, 225, ("from", "Southwest")), (None, None, 90, (None, None))):
            with self.subTest(speed=speed, gust=gust, direction=direction):
                seen = self.parse(windSpeed=speed, windGust=gust, windDirection=direction)
                self.assertEqual(wx.wind_words(seen)[:2], expected)

    def test_a_report_without_a_usable_time_is_refused(self):
        for stamp in (None, "", "yesterday", "2026-12-19T01:53:00"):
            with self.subTest(stamp=stamp), self.assertRaises(providers.ObservationError) as caught:
                self.parse(timestamp=stamp)
            self.assertEqual(caught.exception.stage, "parsing")


class NwsRetrievalTests(DriverCase):
    def test_one_bounded_identified_request_and_the_report_is_kept(self):
        seen = self.driver(LATEST).refresh(NOW)
        (url, headers, timeout), = self.nws.asked
        self.assertEqual(url, "https://api.weather.gov/stations/KSTJ/observations/latest")
        self.assertEqual((headers["User-Agent"], timeout), ("IsadoraAir-iWeather/1.0", (5, 10)))
        self.assertEqual(self.driver().read(NOW), seen)

    def test_a_recent_report_is_not_asked_for_again_every_poll(self):
        self.driver(LATEST).refresh(NOW)
        for minutes, requests_made in ((5, 0), (7, 0), (10, 1)):
            with self.subTest(minutes=minutes):
                self.driver(LATEST).refresh(NOW + timedelta(minutes=minutes))
                self.assertEqual(len(self.nws.asked), requests_made)

    def test_every_failure_keeps_the_stored_report_and_names_its_stage(self):
        self.driver(LATEST).refresh(NOW)
        later = NOW + timedelta(minutes=40)
        for answer, stage in (
                (requests.exceptions.ReadTimeout("secret-url"), "retrieval"),
                (requests.exceptions.ConnectionError("secret-url"), "retrieval"),
                (Answer({}, 503), "retrieval"), (Answer({}, 404), "retrieval"),
                (Answer("<html>"), "parsing"), (Answer([]), "parsing"), (Answer({}), "parsing")):
            with self.subTest(answer=str(answer)[:40], stage=stage):
                with self.assertRaises(providers.ObservationError) as caught:
                    self.driver(answer).refresh(later)
                self.assertEqual(caught.exception.stage, stage)
                self.assertNotIn("secret", str(caught.exception))
                self.assertTrue(self.driver().read(later).is_current(later))

    def test_an_outage_ends_by_age_and_recovers_by_itself(self):
        self.driver(LATEST).refresh(NOW)
        config = {"observation_provider": "nws", "nws_observation_station": "KSTJ"}
        later = NOW + timedelta(hours=3)
        self.assertIsNotNone(providers.current_observation(config, self.dir, NOW))
        self.assertIsNone(providers.current_observation(config, self.dir, later))
        newer = kstj(timestamp=(later - timedelta(minutes=8)).isoformat(), temperature=10)
        self.driver(newer).refresh(later)
        self.assertEqual(providers.current_observation(config, self.dir, later).get("temperature_f"), 50)

    def test_a_latest_report_without_a_temperature_is_completed_from_a_recent_one(self):
        seen = self.driver(kstj(temperature=None), RECENT).refresh(NOW)
        self.assertAlmostEqual(seen.get("temperature_f"), 35.06)
        self.assertEqual(self.nws.asked[1][0], "https://api.weather.gov/stations/KSTJ/observations?limit=12")

    def test_old_reports_never_complete_a_new_one(self):
        later = NOW + timedelta(hours=5)
        partial = kstj(temperature=None, timestamp=later.isoformat())
        seen = self.driver(partial, RECENT).refresh(later)
        self.assertIsNone(seen.get("temperature_f"))
        self.assertIsNotNone(seen.get("wind_speed_mph"))

    def test_a_missing_temperature_does_not_hide_a_current_one(self):
        self.driver(LATEST).refresh(NOW)
        later = NOW + timedelta(minutes=30)
        partial = kstj(temperature=None, timestamp=later.isoformat())
        self.assertAlmostEqual(self.driver(partial, {"features": []}).refresh(later).get("temperature_f"), 35.06)

    def test_the_station_is_a_setting_and_is_checked_without_a_request(self):
        for station in ("", "K STJ", "../alerts", None):
            with self.subTest(station=station), self.assertRaises(providers.ObservationError) as caught:
                self.driver(station=station).refresh(NOW)
            self.assertEqual((caught.exception.stage, self.nws.asked), ("configuration", []))
        self.driver(LATEST).refresh(NOW)
        self.assertIsNone(self.driver(station="KMCI").read(NOW))        # another station's report is not this one's

    def test_a_damaged_store_is_replaced(self):
        (self.dir / wx.NWS_OBSERVATION_FILENAME).write_text("{")
        self.driver(LATEST).refresh(NOW)
        self.assertIsNotNone(self.driver().read(NOW))


class Gw3000Tests(DriverCase):
    REPORT = {"model": "GW3000B", "tempf": "43.0", "humidity": "51", "winddir": "10", "windspeedmph": "2.2",
              "windgustmph": "4.5", "baromrelin": "30.121", "dailyrainin": "0.000", "hourlyrainin": "0.000",
              "rainratein": "0.000"}

    def test_the_gateways_fields_and_its_smoothed_wind(self):
        seen = self.gateway(self.REPORT, wind={"speed": 7.1, "gust": 10.3, "dir": 355.0}).read(NOW)
        self.assertEqual({k: seen.get(k) for k in ("temperature_f", "humidity_pct", "wind_speed_mph", "wind_gust_mph",
                                                   "wind_direction_deg", "pressure_inhg", "rain_today_in")},
                         {"temperature_f": 43.0, "humidity_pct": 51.0, "wind_speed_mph": 7.1, "wind_gust_mph": 10.3,
                          "wind_direction_deg": 355.0, "pressure_inhg": 30.121, "rain_today_in": 0.0})
        self.assertEqual(round(seen.derived()["feels_like_f"]), 39)

    def test_old_smoothed_wind_gives_way_to_the_report(self):
        self.gateway(self.REPORT, at=NOW - timedelta(hours=1), wind={"speed": 30, "gust": 40, "dir": 90})
        self.assertEqual(self.gateway(self.REPORT).read(NOW).get("wind_speed_mph"), 2.2)

    def test_a_silent_gateway_stops_being_current(self):
        config = {"observation_provider": "gw3000"}
        self.gateway(self.REPORT, at=NOW - timedelta(minutes=14))
        self.assertIsNotNone(providers.current_observation(config, self.dir, NOW))
        self.gateway(self.REPORT, at=NOW - timedelta(minutes=16))
        self.assertIsNone(providers.current_observation(config, self.dir, NOW))

    def test_missing_fields_stay_missing(self):
        seen = self.gateway({"tempf": "-5", "humidity": "", "winddir": None}).read(NOW)
        self.assertEqual(seen.values, {"temperature_f": -5.0})
        self.assertIn("humidity_pct", seen.dropped)


class SelectionAndStatusTests(DriverCase):
    def test_an_upgraded_station_keeps_its_gateway_and_others_have_no_observations(self):
        self.assertIsNone(providers.driver_for({}, self.dir))
        self.gateway(Gw3000Tests.REPORT)
        self.assertEqual(providers.driver_for({}, self.dir).key, "gw3000")
        self.assertIsNone(providers.driver_for({"observation_provider": "none"}, self.dir))
        driver = providers.driver_for({"observation_provider": "nws", "nws_observation_station": "kstj"}, self.dir)
        self.assertEqual((driver.key, driver.station_id), ("nws", "KSTJ"))

    def test_the_status_records_an_outage_from_its_start_to_its_end(self):
        driver = self.driver(LATEST)
        seen = driver.refresh(NOW)
        first = providers.update_status(self.dir, driver, NOW, seen)
        self.assertTrue(first["ok"])
        failure = providers.ObservationError("retrieval", "The NWS did not answer in time.")
        later = NOW + timedelta(hours=2)
        second = providers.update_status(self.dir, driver, later, seen, failure)
        third = providers.update_status(self.dir, driver, later + timedelta(minutes=5), seen, failure)
        self.assertEqual((second["ok"], second["stage"], third["failing_since"], third["last_success_at"]),
                         (False, "retrieval", later.isoformat(), NOW.isoformat()))
        self.assertIsNone(providers.update_status(self.dir, driver, NOW, seen)["failing_since"])
        other = providers.update_status(self.dir, self.driver(station="KMCI"), NOW, None, failure)
        self.assertIsNone(other["last_success_at"])


if __name__ == "__main__":
    unittest.main()
