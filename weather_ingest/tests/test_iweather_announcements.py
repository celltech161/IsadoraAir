"""What is said: current conditions, the temperature product, forecasts and whose station it is."""
import json
import re
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from isadoraair import wx_observations as wx
from weather_ingest.tests.test_speech_paths import FAKE_CFG, current_temp, voices_fail, voices_ok, wx_forecast

import conditions  # noqa: E402  (weather_ingest/lib, on the path through test_speech_paths)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
NOW = datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc)
KOGR = {"spoken_station_name": "Oak Grove Radio", "spoken_frequency": "ninety-eight point five",
        "spoken_locality": "Minneapolis", "forecast_include_conditions": True}
OTHER = {"spoken_station_name": "Example Radio", "spoken_frequency": "", "spoken_locality": "Exampleville",
         "forecast_include_conditions": True}
KOGR_ONLY = re.compile(r"Oak Grove|ninety-eight|Minneapolis|Ottawa County|Topeka|Claira|Max Weatherly", re.I)
FULL = {"temperature_f": 43.0, "humidity_pct": 51.0, "wind_speed_mph": 7.1, "wind_gust_mph": 10.3,
        "wind_direction_deg": 355.0, "pressure_inhg": 30.121, "rain_today_in": 0.0, "rain_last_hour_in": 0.0}


def seen(provider="gw3000", at=NOW, **values):
    return wx.Observation(provider, "", "", at, at, {k: v for k, v in values.items() if v is not None})


def period(text, probability="absent", name="Tonight", start=NOW - timedelta(hours=1), hours=12):
    entry = {"name": name, "detailedForecast": text, "startTime": start.isoformat(),
             "endTime": (start + timedelta(hours=hours)).isoformat()}
    if probability != "absent":
        entry["probabilityOfPrecipitation"] = {"unitCode": "wmoUnit:percent", "value": probability}
    return entry


class ConditionsTests(unittest.TestCase):
    def say(self, sky="Sunny", trend="falling", locality="in Minneapolis", **changes):
        return conditions.describe(seen(**{**FULL, **changes}), sky, trend, locality)

    def test_complete_conditions_are_word_for_word_kogrs(self):
        self.assertEqual(self.say(),
                         "Currently in Minneapolis it's Sunny and 43 degrees but it feels like 39, with the humidity "
                         "at 51 percent. The wind is from the North at 7 gusting to 10, and the barometer is 30.12 "
                         "inches and falling.")

    def test_one_missing_value_leaves_out_only_its_own_phrase(self):
        for name, expected in (
                ("humidity_pct", "Currently in Minneapolis it's Sunny and 43 degrees but it feels like 39. The wind"),
                ("temperature_f", "Currently in Minneapolis it's Sunny, with the humidity at 51 percent. The wind"),
                ("wind_gust_mph", "The wind is from the North at 7, and the barometer is 30.12 inches"),
                ("wind_direction_deg", "The wind is variable at 7 gusting to 10, and the barometer"),
                ("wind_speed_mph", "51 percent. The barometer is 30.12 inches and falling."),
                ("pressure_inhg", "The wind is from the North at 7 gusting to 10.")):
            with self.subTest(missing=name):
                self.assertIn(expected, self.say(**{name: None}))
        self.assertNotIn("feels like", self.say(wind_speed_mph=None))

    def test_nothing_reported_says_nothing(self):
        self.assertEqual(conditions.describe(seen(), "", None, "in Minneapolis"), "")
        self.assertEqual(conditions.describe(seen(humidity_pct=60.0), "", None, ""),
                         "Currently the humidity is 60 percent.")

    def test_zero_is_spoken_and_calm_wind_has_no_direction(self):
        text = self.say(temperature_f=0.0, wind_speed_mph=0.0, wind_gust_mph=0.0, trend=None, sky="")
        self.assertIn("it's 0 degrees, with", text)
        self.assertIn("The wind is calm, and the barometer is 30.12 inches.", text)

    def test_weather_without_a_cloud_cover(self):
        self.assertIn("it's 43 degrees with light snow but it feels like 39", self.say(sky="with light snow"))
        self.assertTrue(self.say(sky="with freezing rain", temperature_f=None).startswith(
            "Currently in Minneapolis conditions include freezing rain, with the humidity at 51 percent."))

    def test_the_place_of_a_stand_in_is_never_the_stations_own(self):
        self.assertEqual(conditions.place(KOGR, False), "in Minneapolis")
        self.assertEqual(conditions.place(KOGR, True), "at a nearby weather station")
        self.assertEqual(conditions.place({**KOGR, "spoken_fallback_locality": "Salina"}, True), "in Salina")
        self.assertEqual(conditions.place({}, False), "")

    def test_rain(self):
        self.assertIn("We've had 25 hundredths of an inch of rainfall since midnight. Of that, 10 hundredths of an "
                      "inch fell in the past hour.", self.say(rain_today_in=0.25, rain_last_hour_in=0.10))
        self.assertIn("of rainfall in the past hour.", self.say(rain_today_in=None, rain_last_hour_in=0.10))

    def test_the_sky_must_be_recent_known_and_from_the_same_source(self):
        with tempfile.TemporaryDirectory() as holder:
            def sky(at=NOW, source="gw3000", words="partly cloudy"):
                (Path(holder) / "sky_condition.json").write_text(json.dumps(
                    {"time": at.isoformat(), "observations": source, "condition": words, "pressure_trend": "rising"}))
                return conditions.read_sky(holder, seen(), NOW)
            self.assertEqual(conditions.read_sky(holder, seen(), NOW), ("", None))
            self.assertEqual(sky(), ("Partly cloudy", "rising"))
            self.assertEqual(sky(words="Unknown sky"), ("", "rising"))
            self.assertEqual(sky(words="Unknown with light snow"), ("with light snow", "rising"))
            self.assertEqual(sky(source="nws"), ("", None))
            self.assertEqual(sky(at=NOW - timedelta(hours=2)), ("", None))


class AnnouncerCase(unittest.TestCase):
    """Both announcers on a private directory, with a chosen observation and forecast."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.dir = Path(holder.name)
        self.published, self.spoken, self.emails = self.dir / "published", [], []
        self.observation, self.synthesis = seen(**FULL), voices_ok()
        self.cfg = {**FAKE_CFG, "announcement": KOGR, "audio_artist": "Oak Grove Radio", "products": {},
                    "observation_provider": "gw3000"}
        self.cache = self.dir / "wx_forecast_cache.json"
        for module in (current_temp, wx_forecast):
            self.replace(module, DATA_DIR=self.dir, LIBRARY_ROOT=self.published, deliver=self.deliver,
                         notify=lambda subject, body="": self.emails.append(subject), generate_wav_with_piper=self.speak,
                         convert_to_flac=lambda *a, **k: True)
        self.replace(current_temp, load_weather_config=lambda: self.cfg, get_alert_summary=lambda: "",
                     LOCK_FILE=str(self.dir / "temp.lock"), TMP_DIR=str(self.dir / "tmp-temp"))
        self.replace(wx_forecast, CFG=self.cfg, IDENTITY=self.cfg["announcement"],
                     FORECAST_CACHE_FILE=str(self.cache), _build_alert_block=lambda: "",
                     _build_amber_block=lambda: "")
        patcher = patch.object(current_temp.observation_providers, "current_observation",
                               lambda *a, **k: self.observation)
        patcher.start()
        self.addCleanup(patcher.stop)

    def replace(self, module, **names):
        for name, value in names.items():
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def identity(self, identity):
        self.cfg["announcement"] = identity
        self.replace(wx_forecast, IDENTITY=identity)

    def speak(self, text, *_args):
        self.spoken.append(text)
        return self.synthesis

    def deliver(self, _path, category, filename, **provenance):
        self.provenance = provenance
        final = self.published / category / filename
        final.parent.mkdir(parents=True, exist_ok=True)
        final.write_bytes(f"{time.monotonic_ns()}".encode())
        return final

    def run_temp(self):
        with patch.object(sys, "argv", ["current_temp.py", "--voice", "day"]):
            return current_temp.main()

    def run_forecast(self, mode="3day", periods=None):
        result = patch.object(wx_forecast, "get_periods", return_value=(periods, "live_nws", 0.0, False)) \
            if periods is not None else patch.object(
                wx_forecast, "get_periods", side_effect=wx_forecast.ForecastUnavailableError("none"))
        with result, patch.object(sys, "argv", ["wx_forecast.py", "--mode", mode, "--voice", "day"]):
            return wx_forecast.main()

    def store_forecast(self, *periods, hours_old=0):
        import os
        self.cache.write_text(json.dumps(list(periods)))
        at = time.time() - hours_old * 3600
        os.utime(self.cache, (at, at))


class TemperatureProductTests(AnnouncerCase):
    def test_a_current_temperature(self):
        self.assertTrue(self.run_temp())
        self.assertEqual(self.spoken, ["It's 43 degrees, but it feels like 39."])
        self.assertEqual(self.provenance["source_kind"], "derived_local")

    def test_missing_humidity_and_wind_do_not_suppress_the_temperature(self):
        self.cfg["observation_provider"] = "nws"
        self.observation = seen("nws", temperature_f=43.0)
        self.assertTrue(self.run_temp())
        self.assertEqual((self.spoken, self.provenance["source_kind"]), (["It's 43 degrees."], "nws_observation"))

    def test_without_a_temperature_the_present_part_of_the_forecast_is_given(self):
        now = datetime.now(timezone.utc)
        self.observation = None
        self.store_forecast(period("Sunny.", name="Today", start=now - timedelta(hours=13)),
                            period("Mostly clear, with a low around 30.", start=now - timedelta(hours=1)))
        self.assertTrue(self.run_temp())
        self.assertIn("Mostly clear, with a low around 30.", self.spoken[0])
        self.assertNotIn("Sunny", self.spoken[0])
        self.assertNotIn("It's", self.spoken[0])

    def no_forecast(self):
        self.replace(wx_forecast, get_periods=lambda: (_ for _ in ()).throw(
            wx_forecast.ForecastUnavailableError("none")))

    def test_with_neither_source_it_says_so_with_the_alerts_and_replaces_the_old_temperature(self):
        self.no_forecast()
        self.assertTrue(self.run_temp())                        # a temperature is on the air
        self.observation = None
        self.store_forecast(period("Clear.", start=datetime.now(timezone.utc) - timedelta(hours=1)), hours_old=7)
        self.assertTrue(self.run_temp())
        self.assertEqual(self.spoken[1:], ["Current weather information is not available right now."])
        self.assertEqual((self.provenance["source_kind"], self.provenance["used_fallback"]), ("unavailable", True))
        self.assertIsNone(self.provenance["source_age_seconds"])
        self.replace(current_temp, get_alert_summary=lambda: "A Winter Storm Warning is in effect.")
        self.assertTrue(self.run_temp())
        self.assertEqual(self.spoken[-1], "Current weather information is not available right now. Weather alert: "
                                          "A Winter Storm Warning is in effect.")
        self.assertEqual(self.emails, [])
        self.observation = seen(**FULL)                         # ...and the temperature returns by itself
        self.replace(current_temp, get_alert_summary=lambda: "")
        self.assertTrue(self.run_temp())
        self.assertEqual(self.spoken[-1], "It's 43 degrees, but it feels like 39.")

    def test_a_failure_to_make_the_notice_keeps_the_published_audio_and_is_tried_again(self):
        self.no_forecast()
        self.run_temp()
        published = self.published / "WxTemp" / "current_temp.flac"
        before = published.read_bytes()
        self.observation, self.synthesis = None, voices_fail()
        self.assertFalse(self.run_temp())
        self.synthesis = voices_ok()
        self.replace(current_temp, deliver=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("guard")))
        self.assertFalse(self.run_temp())
        self.assertEqual((published.read_bytes(), self.emails), (before, ["current_temp FAILED"] * 2))
        self.replace(current_temp, deliver=self.deliver)
        self.assertTrue(self.run_temp())
        self.assertNotEqual(published.read_bytes(), before)

    def test_a_station_that_never_had_the_announcement_does_not_get_one(self):
        self.no_forecast()
        self.observation, self.cfg["observation_provider"] = None, ""
        self.assertTrue(self.run_temp())
        self.assertEqual(self.spoken, [])
        self.cfg.update(observation_provider="none", products={"temperature": True})     # chosen: it is made
        self.assertTrue(self.run_temp())
        self.assertEqual(len(self.spoken), 1)

    def test_a_station_without_a_stored_forecast_asks_for_one(self):
        self.observation = None
        fresh = [period("Mostly clear, with a low around 30.", start=datetime.now(timezone.utc) - timedelta(hours=1))]
        self.replace(wx_forecast, get_periods=lambda: (fresh, "live_nws", 0.0, False))
        self.assertTrue(self.run_temp())
        self.assertIn("low around 30", self.spoken[0])
        self.assertEqual(self.provenance["source_kind"], "forecast_fallback")

    def test_a_stand_in_names_its_place(self):
        self.cfg.update(observation_fallback_enabled=True, nws_observation_station="KSLN")
        self.observation = seen("nws", temperature_f=43.0)
        self.assertTrue(self.run_temp())
        self.identity({**KOGR, "spoken_fallback_locality": "Salina"})
        self.assertTrue(self.run_temp())
        self.assertEqual(self.spoken, ["At a nearby weather station, it's 43 degrees.", "In Salina, it's 43 degrees."])
        self.assertTrue(self.provenance["used_fallback"])

    def test_unchanged_words_are_not_synthesized_again(self):
        self.assertTrue(self.run_temp() and self.run_temp())
        self.assertEqual(len(self.spoken), 1)
        self.observation = seen(**{**FULL, "temperature_f": 44.0})
        self.run_temp()
        self.assertEqual(len(self.spoken), 2)

    def test_a_failed_synthesis_is_not_remembered_as_published(self):
        self.synthesis = voices_fail()
        self.assertFalse(self.run_temp())
        self.synthesis = voices_ok()
        self.assertTrue(self.run_temp())
        self.assertEqual(len(self.spoken), 2)

    def test_switched_off_makes_nothing(self):
        self.cfg["products"] = {"temperature": False, "conditions": False, "forecast": False}
        self.assertTrue(self.run_temp() and self.run_forecast("1day", []) and self.run_forecast("3day", []))
        self.assertEqual(self.spoken, [])


class ForecastProductTests(AnnouncerCase):
    PERIODS = [period("Mostly clear, with a low around 30.", 5), period("Sunny, with a high near 50.", 0, "Saturday")]

    def test_kogrs_three_day_forecast_opens_and_closes_as_before(self):
        self.assertTrue(self.run_forecast(periods=self.PERIODS))
        text, = self.spoken
        self.assertTrue(text.startswith("Currently in Minneapolis it's 43 degrees but it feels like 39, with"), text)
        self.assertIn("Looking ahead over the next three days:", text)
        self.assertTrue(text.endswith("For Oak Grove Radio ninety-eight point five, I'm Claira Sky."), text)

    def test_another_station_never_says_kogrs_words(self):
        self.cfg["voice_personas"] = {**FAKE_CFG["voice_personas"], "day": {
            "logical_voice": "Dave", "display_name": "Dave", "full_name": "Dave", "signoff": "I'm Dave."}}
        self.identity(OTHER)
        self.assertTrue(self.run_forecast(periods=self.PERIODS))
        self.assertTrue(self.spoken[0].startswith("Currently in Exampleville"), self.spoken[0])
        self.assertTrue(self.spoken[0].endswith("For Example Radio, I'm Dave."), self.spoken[0])
        self.assertIsNone(KOGR_ONLY.search(self.spoken[0]))

    def test_without_observations_the_forecast_is_complete_and_omits_the_conditions(self):
        self.observation = None
        for mode in ("1day", "3day"):
            self.assertTrue(self.run_forecast(mode, self.PERIODS))
        for text in self.spoken:
            self.assertIn("low around 30", text)
            self.assertNotRegex(text, "(?i)currently|unavailable|incomplete|invalid|unknown|none")

    def test_conditions_can_be_left_out_of_the_three_day_forecast_only(self):
        self.identity({**KOGR, "forecast_include_conditions": False})
        self.run_forecast("3day", self.PERIODS)
        self.run_forecast("1day", self.PERIODS)
        self.assertNotIn("Currently", self.spoken[0])
        self.assertIn("Currently", self.spoken[1])

    def test_a_missing_forecast_keeps_the_last_one_but_does_not_stop_the_conditions(self):
        self.assertFalse(self.run_forecast("3day"))
        self.assertEqual(self.spoken, [])
        self.assertTrue(self.run_forecast("1day"))
        self.assertIn("Currently in Minneapolis it's", self.spoken[0])
        self.assertNotIn("Looking ahead", self.spoken[0])
        self.observation = None
        self.assertFalse(self.run_forecast("1day"))


class PrecipitationWordingTests(unittest.TestCase):
    """2026-12-18, 6 PM: the NWS sent "A chance of rain after noon." at the start of eight consecutive periods."""

    def setUp(self):
        patcher = patch.object(wx_forecast, "log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_recorded_forecast_mentions_rain_only_where_rain_is_forecast(self):
        recorded = json.loads((FIXTURES / "nws_forecast_repeated_rain_20261218.json").read_text())
        stray = [p for p in recorded if p["detailedForecast"].startswith("A chance of rain after noon.")]
        self.assertGreaterEqual(len(stray), 6)                  # the defect is in what the NWS sent
        for entry in recorded:
            with self.subTest(period=entry["name"]):
                kept = wx_forecast.drop_contradicted_precip(entry)
                probability = entry["probabilityOfPrecipitation"]["value"] or 0
                if probability < 15:
                    self.assertNotIn("rain", kept.lower())
                    self.assertTrue(entry["detailedForecast"].endswith(kept))
                else:
                    self.assertEqual(kept, entry["detailedForecast"])
        self.assertNotIn("chance of rain after noon", wx_forecast.speak_forecast(recorded[:6]).lower())

    def test_only_a_contradicted_leading_chance_sentence_is_dropped(self):
        rest = "Mostly clear, with a low around 30."
        for text, probability, kept in (
                ("A chance of rain after noon. " + rest, 1, rest),
                ("A slight chance of snow. " + rest, 0, rest),
                ("A chance of rain after noon. " + rest, 15, None),
                ("A chance of rain after noon. " + rest, None, None),
                ("A chance of rain after noon. " + rest, "absent", None),
                ("A chance of freezing rain. " + rest, 0, None),
                ("A chance of showers and thunderstorms. " + rest, 0, None),
                ("Rain likely. " + rest, 0, None),
                (rest + " A chance of rain after noon.", 0, None),
                ("A chance of rain. " + rest + " Chance of precipitation is 20%.", 0, None),
                ("A chance of rain after noon.", 0, None),
                ("A chance of rain and snow showers before 9am. " + rest, 3, rest),
                ("A chance of rain between 6am and noon. " + rest, 3, rest),
                ("A chance of rain, mainly after 4pm. " + rest, 3, rest),
                ("A chance of drizzle and patchy fog. " + rest, 0, None),
                ("A chance of rain with gusts to 50 mph. " + rest, 0, None),
                ("A 10 percent chance of rain. " + rest, 10, None),
                ("A chance of rain. " + rest + " Rain chance near 10 percent.", 10, None),
                ("A chance of rain. Patchy fog. " + rest, 1, "Patchy fog. " + rest),
                ("A chance of rain. Snow after midnight. " + rest, 1, None)):
            with self.subTest(text=text[:45], probability=probability):
                self.assertEqual(wx_forecast.drop_contradicted_precip(period(text, probability)), kept or text)


if __name__ == "__main__":
    unittest.main()
