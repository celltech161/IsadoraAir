"""iWeather Release B on the Django side: identity, bridge, gateway receiver, station lookup, Weather Health."""
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from isadoraair import wx_observations as wx
from isadoraair import wx_products
from isadoraair.tts.models import StationTTSVoice
from library.models import Playlist, PlaylistItem, Rotation, RotationSlot, StationInfo
from weather import identity, nws_discovery, services
from weather.diagnostics import get_weather_diagnostics
from weather.forms import WeatherConfigForm
from weather.models import WeatherConfig, WeatherVoicePersona

from .test_diagnostics import make_category, make_track, write_matching_provenance

SECRET = "S3CRETPASSKEY"


class StationCase(TestCase):
    """A private data directory, library and station-local file."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="isadoraair-iweather-b-")
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.data, self.library, self.local = self.root / "data", self.root / "library", self.root / "iweather.json"
        self.data.mkdir()
        self.library.mkdir()
        changed = override_settings(WEATHER_DATA_DIR=str(self.data), LIBRARY_ROOT=str(self.library),
                                    IWEATHER_STATION_CONFIG=str(self.local), SECURE_SSL_REDIRECT=False)
        changed.enable()
        self.addCleanup(changed.disable)
        for name, filename in (("DATA_DIR", ""), ("LATEST_WEATHER_FILE", "latest_weather.json"),
                               ("WIND_HISTORY_FILE", "wind_history.json"),
                               ("SMOOTHED_WIND_FILE", "smoothed_wind.json")):
            patcher = patch.object(services, name, self.data / filename)
            patcher.start()
            self.addCleanup(patcher.stop)

    def station(self, **settings):
        config = WeatherConfig.load()
        for name, value in settings.items():
            setattr(config, name, value)
        config.save()
        return config

    def write_local(self, content, mode=0o640):
        self.local.write_text(content if isinstance(content, str) else json.dumps(content))
        self.local.chmod(mode)

    def bridge(self):
        out = StringIO()
        call_command("dump_weather_config", stdout=out)
        return json.loads(out.getvalue())


class IdentityTests(StationCase):
    def upgraded(self, **place):
        """A row from before Release B: only the migration's defaults."""
        return WeatherConfig.objects.create(pk=1, voice_schedule=[["day", 6, 17], ["night", 18, 5]], **place)

    def station_info(self, letters="KOGR-LP"):
        StationInfo.objects.update_or_create(pk=1, defaults={"call_letters": letters, "legal_name": "Oak Grove Radio"})

    def test_kogr_keeps_its_words_without_a_visit_to_the_admin(self):
        self.station_info()
        self.upgraded()
        told = self.bridge()
        self.assertEqual({k: told["announcement"][k] for k in identity.STARTER_IDENTITY},
                         {"spoken_station_name": "Oak Grove Radio", "spoken_frequency": "ninety-eight point five",
                          "spoken_locality": "Minneapolis"})
        self.assertTrue(told["announcement"]["forecast_include_conditions"])
        self.assertEqual((told["audio_artist"], told["observation_provider"]), ("Oak Grove Radio", ""))
        self.assertEqual(set(told["products"].values()), {None})

    def test_the_place_alone_does_not_make_a_station_kogr(self):
        for letters in (None, "", "KXYZ", "KOGRX"):
            with self.subTest(letters=letters):
                StationInfo.objects.all().delete()
                if letters is not None:
                    self.station_info(letters)
                WeatherConfig.objects.all().delete()
                self.upgraded()
                self.assertEqual(self.bridge()["announcement"]["spoken_station_name"], "")
                self.assertTrue(WeatherConfig.load().identity_seeded)

    def test_the_call_letters_alone_do_not_either(self):
        self.station_info("kogr")
        self.upgraded(nws_alert_zone="MOC021", nws_forecast_office="EAX")
        self.assertEqual(self.bridge()["announcement"]["spoken_station_name"], "")

    def test_no_other_upgraded_station_and_no_new_one_gets_them(self):
        self.upgraded(nws_alert_zone="MOC021", nws_forecast_office="EAX")
        self.assertNotIn("Oak Grove", json.dumps(self.bridge()))
        WeatherConfig.objects.all().delete()
        told = self.bridge()                                        # a new installation
        self.assertNotIn("Oak Grove", json.dumps(told))
        self.assertEqual((told["observation_provider"], set(told["products"].values())), ("none", {False}))

    def test_an_operators_own_introduction_is_a_choice_too(self):
        self.station_info()
        self.upgraded(forecast_intro="Here is the weather.")
        told = self.bridge()["announcement"]
        self.assertEqual((told["forecast_intro"], told["spoken_station_name"]), ("Here is the weather.", ""))

    def test_an_operators_choice_is_never_seeded_over(self):
        self.station_info()
        self.upgraded(spoken_station_name="Our Own")
        self.assertTrue(identity.seed())
        self.assertFalse(identity.seed())
        config = WeatherConfig.load()
        self.assertEqual((config.spoken_station_name, config.spoken_locality), ("Our Own", ""))
        config.spoken_station_name = ""
        config.save()
        self.bridge()
        self.assertEqual(WeatherConfig.load().spoken_station_name, "")

    def test_the_artist_falls_back_to_the_central_station_info(self):
        self.station()
        self.assertEqual(identity.audio_artist(), "iWeather")
        StationInfo.objects.update_or_create(pk=1, defaults={"legal_name": "Example Community Radio"})
        self.assertIn(identity.audio_artist(), ("Example Community Radio", StationInfo.objects.get(pk=1).stream_name))

    def test_the_bridge_hands_on_the_contact_but_no_other_private_value(self):
        self.station(nws_contact_email="weather@example.org")
        self.write_local({"gw3000": {"passkey": SECRET}})
        told = self.bridge()
        self.assertEqual(told["nws_user_agent"], "IsadoraAir-iWeather/1.0 (weather@example.org)")
        self.assertNotIn(SECRET, json.dumps(told))
        self.station(nws_contact_email="")
        self.assertEqual(self.bridge()["nws_user_agent"], "IsadoraAir-iWeather/1.0")

    def test_settings_are_validated(self):
        config = self.station()
        for changes, field in (({"observation_provider": "nws"}, "nws_observation_station"),
                               ({"observation_provider": "nws", "nws_observation_station": "K/1"},
                                "nws_observation_station"),
                               ({"forecast_intro": "{{ settings }}"}, "forecast_intro"),
                               ({"forecast_signoff": "{station_name}"}, "forecast_signoff"),
                               ({"observation_provider": "gw3000", "observation_fallback_enabled": True},
                                "nws_observation_station"),
                               ({"observation_provider": "", "observation_fallback_enabled": True},
                                "observation_fallback_enabled"),
                               ({"nws_contact_email": "o'neil@example.org"}, "nws_contact_email"),
                               ({"spoken_fallback_locality": "{x}"}, "spoken_fallback_locality"),
                               ({"spoken_locality": "<b>"}, "spoken_locality")):
            with self.subTest(changes=changes), self.assertRaises(ValidationError) as caught:
                for name, value in changes.items():
                    setattr(config, name, value)
                config.clean()
            self.assertIn(field, caught.exception.message_dict)
            config = WeatherConfig.load()
        config.observation_provider, config.nws_observation_station = "nws", " kstj "
        config.clean()
        self.assertEqual(config.nws_observation_station, "KSTJ")


class FormCase(StationCase):
    def data_for(self, config, **changes):
        voice = StationTTSVoice.objects.get_or_create(name="example_voice", defaults={
            "enabled": True, "engine": StationTTSVoice.Engine.KOKORO, "provider_voice": "example", "language": "en-us"})[0]
        WeatherVoicePersona.objects.update_or_create(slot="default", defaults={"display_name": "Dave",
                                                                              "tts_voice": voice})
        data = {"station_lat": 39, "station_lon": -97, "sun_alt_threshold_deg": 3, "nws_alert_zone": "KSC143",
                "nws_forecast_office": "TOP", "nws_forecast_grid_x": 10, "nws_forecast_grid_y": 53,
                "nws_cloud_stations": "[]", "alert_sound_interval_minutes": 10}
        data.update({f"voice_schedule_{hour}": "default" for hour in range(24)})
        return {**data, **changes}


class FormTests(FormCase):
    def test_products_are_on_or_off_and_as_before_only_while_unchosen(self):
        config = WeatherConfig.objects.create(pk=1, voice_schedule=[["default", 0, 23]])
        labels = [value for value, _label in WeatherConfigForm(instance=config).fields["forecast_product_enabled"].choices]
        self.assertEqual(labels, ["on", "off", ""])
        form = WeatherConfigForm(self.data_for(config, forecast_product_enabled="on", temperature_product_enabled="off"),
                                 instance=config)
        self.assertTrue(form.is_valid(), form.errors)
        config = form.save()
        self.assertEqual((config.forecast_product_enabled, config.temperature_product_enabled,
                          config.conditions_product_enabled), (True, False, None))
        form = WeatherConfigForm(self.data_for(config, forecast_product_enabled=""), instance=config)
        self.assertFalse(form.is_valid())

    def test_an_older_post_keeps_the_settings_it_does_not_know(self):
        config = self.station(observation_provider="nws", nws_observation_station="KSTJ",
                              spoken_station_name="Example Radio", forecast_product_enabled=True)
        form = WeatherConfigForm(self.data_for(config), instance=config)
        self.assertTrue(form.is_valid(), form.errors)
        config = form.save()
        self.assertEqual((config.observation_provider, config.nws_observation_station, config.spoken_station_name,
                          config.forecast_product_enabled), ("nws", "KSTJ", "Example Radio", True))


class GatewayReceiverTests(StationCase):
    REPORT = {"PASSKEY": SECRET, "model": "GW3000B", "tempf": "43.0", "humidity": "51", "winddir": "10",
              "windspeedmph": "7.1", "windgustmph": "10.3", "baromrelin": "30.12"}

    def post(self, report=None, address="192.0.2.7", peer="127.0.0.1", **extra):
        return self.client.post("/wx/gw3000", self.REPORT if report is None else report, REMOTE_ADDR=peer,
                                HTTP_X_REAL_IP=address, **extra)

    def stored(self, name="latest_weather.json"):
        path = self.data / name
        return json.loads(path.read_text()) if path.exists() else None

    def test_a_report_is_stored_without_its_passkey(self):
        self.station(observation_provider="gw3000")
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual((self.stored()["tempf"], self.stored("smoothed_wind.json")["speed"]), ("43.0", 7.1))
        self.assertFalse([p for p in self.data.rglob("*") if p.is_file() and SECRET in p.read_text()])

    def test_an_upgraded_station_still_receives(self):
        WeatherConfig.objects.create(pk=1, voice_schedule=[["default", 0, 23]])
        self.assertEqual(self.post().status_code, 200)

    def test_stations_without_a_gateway_refuse_reports(self):
        for provider in ("none", "nws"):
            self.station(observation_provider=provider, nws_observation_station="KSTJ")
            self.assertEqual(self.post().status_code, 403)
        self.assertIsNone(self.stored())

    def test_the_station_local_restrictions(self):
        self.station(observation_provider="gw3000")
        self.write_local({"gw3000": {"passkey": SECRET, "allowed_networks": ["192.0.2.0/24"]}})
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.post({**self.REPORT, "PASSKEY": "wrong"}).status_code, 403)
        self.assertEqual(self.post({k: v for k, v in self.REPORT.items() if k != "PASSKEY"}).status_code, 403)
        self.assertEqual(self.post(address="203.0.113.5").status_code, 403)
        # A header is only believed from nginx on this computer.
        self.assertEqual(self.post(address="192.0.2.7", peer="203.0.113.5").status_code, 403)

    def test_an_unusable_file_refuses_instead_of_opening_the_door(self):
        self.station(observation_provider="gw3000")
        self.write_local("{")
        self.assertEqual(self.post().status_code, 403)

    def test_refusals_are_noted_once_a_minute_without_anything_from_the_request(self):
        self.station(observation_provider="gw3000")
        self.write_local({"gw3000": {"passkey": "other"}})
        self.post()
        path = self.data / wx.GATEWAY_REFUSED_FILENAME
        first = path.read_text()
        self.assertNotIn(SECRET, first)
        self.assertEqual(json.loads(first)["reason"], "the passkey does not match")
        self.post()
        self.assertEqual(path.read_text(), first)

    def test_oversized_and_shapeless_reports(self):
        self.station(observation_provider="gw3000")
        self.assertEqual(self.post({"a": "x" * services.MAX_REPORT_BYTES}).status_code, 413)
        self.assertEqual(self.post({f"f{n}": "1" for n in range(services.MAX_REPORT_FIELDS + 1)}).status_code, 400)
        self.assertEqual(self.client.post("/wx/gw3000", "[1]", content_type="application/json").status_code, 400)
        self.assertEqual(self.client.post("/wx/gw3000", "{", content_type="application/json").status_code, 400)
        self.client.post("/wx/gw3000", json.dumps({"tempf": 1, "deep": {"a": 1}}), content_type="application/json")
        self.assertNotIn("deep", self.stored())

    def test_missing_wind_does_not_become_a_calm(self):
        self.station(observation_provider="gw3000")
        self.post()
        self.post({"tempf": "43.0"})
        self.assertEqual(len(self.stored("wind_history.json")), 1)
        self.post({"windspeedmph": "9"})
        smoothed = self.stored("smoothed_wind.json")
        self.assertEqual((smoothed["speed"], smoothed["gust"], round(smoothed["dir"])), (9.0, 10.3, 10))


class StationLookupTests(StationCase):
    """The only place that asks the NWS about stations, and only when the operator presses a button."""

    def setUp(self):
        super().setUp()
        self.config = self.station(observation_provider="nws", nws_observation_station="KSTJ")
        self.user = get_user_model().objects.create_superuser("operator", "o@example.org", "x")
        self.client.force_login(self.user)
        self.url = reverse("admin:weather_weatherconfig_nws_stations")

    def refuse_network(self):
        patcher = patch.object(nws_discovery.requests.Session, "get", side_effect=AssertionError("network"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_viewing_the_pages_and_saving_asks_nothing(self):
        self.refuse_network()
        self.assertContains(self.client.get(self.url), "KSTJ")
        page = self.client.get(reverse("admin:weather_weatherconfig_change", args=[self.config.pk]))
        for heading in ("Station and On-Air Identity", "Observation Source", "NWS Alerts", "Announcer Voices",
                        "Audio Products", "Find or check an NWS station"):
            self.assertContains(page, heading)

    def test_finding_lists_but_changes_nothing(self):
        found = [{"id": "KMCI", "name": "Kansas City"}, {"id": "KSTJ", "name": "St. Joseph"}]
        with patch("weather.admin.fetch_nearby_stations", return_value=found):
            page = self.client.post(self.url, {"action": "find"})
        self.assertContains(page, "Kansas City")
        self.assertEqual(WeatherConfig.load().nws_observation_station, "KSTJ")

    def test_using_a_station_saves_only_the_station(self):
        self.refuse_network()
        self.client.post(self.url, {"action": "use", "station": "kmci"})
        config = WeatherConfig.load()
        self.assertEqual((config.nws_observation_station, config.observation_provider), ("KMCI", "nws"))
        self.assertEqual(self.client.post(self.url, {"action": "use", "station": "K/1"}).status_code, 200)
        self.assertEqual(WeatherConfig.load().nws_observation_station, "KMCI")

    def test_a_failed_lookup_is_explained(self):
        error = nws_discovery.NWSDiscoveryError("Could not connect to api.weather.gov.")
        with patch("weather.admin.fetch_station", side_effect=error):
            self.assertContains(self.client.post(self.url, {"action": "check", "station": "KSTJ"}), "Could not connect")

    def test_a_viewer_cannot_look_up_or_change(self):
        user = get_user_model().objects.create_user("viewer", password="x", is_staff=True)
        self.client.force_login(user)
        self.assertEqual(self.client.post(self.url, {"action": "find"}).status_code, 403)

    def test_answers_from_the_nws(self):
        class Session:
            def __init__(self, status, body):
                self.answer = type("A", (), {"ok": status < 400, "status_code": status, "json": lambda _s: body})()

            def get(self, url, timeout):
                self.url = url
                return self.answer
        known = {"properties": {"stationIdentifier": "KSTJ", "name": "St. Joseph"}}
        self.assertEqual(nws_discovery.fetch_station("kstj", Session(200, known)), {"id": "KSTJ", "name": "St. Joseph"})
        near = nws_discovery.fetch_nearby_stations("EAX", 1, 2, Session(200, {"features": [known, {"properties": {}},
                                                                                           "x"]}))
        self.assertEqual(near, [{"id": "KSTJ", "name": "St. Joseph"}])
        for session in (Session(404, {}), Session(200, {}), Session(200, [])):
            with self.assertRaises(nws_discovery.NWSDiscoveryError):
                nws_discovery.fetch_station("KSTJ", session)


class ObservationHealthTests(StationCase):
    NOW = datetime(2026, 12, 19, 3, 0, tzinfo=timezone.utc)

    def fact(self, key="observation_source"):
        self.snapshot = get_weather_diagnostics(now=self.NOW, data_dir=self.data, library_root=self.library)
        return self.snapshot.get(key)

    def status(self, provider, station="", **values):
        (self.data / wx.STATUS_FILENAME).write_text(json.dumps(
            {"schema": 1, "provider": provider, "station_id": station, **values}))

    def nws_report(self, age_hours=0.0, **values):
        at = self.NOW - timedelta(hours=age_hours)
        report = wx.Observation("nws", "KSTJ", "St. Joseph", at, at, {"temperature_f": 35.0, **values})
        (self.data / wx.NWS_OBSERVATION_FILENAME).write_text(json.dumps(report.to_dict()))

    def gateway_report(self, age_hours=0.0, **values):
        at = self.NOW - timedelta(hours=age_hours)
        (self.data / "latest_weather.json").write_text(json.dumps({"tempf": "43", "timestamp": at.isoformat(),
                                                                   **values}))

    def test_a_station_without_observations_or_products_is_not_unhealthy(self):
        self.station()
        self.assertEqual(self.fact().state, "optional_disabled")
        for key in ("weather_data_file:latest_weather.json", "weather_data_file:wind_history.json",
                    "weather_data_file:sky_condition.json", "weather_data_file:processed_weather.json",
                    "forecast_cache", "generated_artifact:wx_temp", "generated_artifact:wx_obs",
                    "generated_artifact:wx_forecast", "station_file"):
            self.assertEqual(self.snapshot.get(key).state, "optional_disabled", key)

    def test_not_chosen_is_told_apart_from_chosen_none(self):
        config = WeatherConfig.objects.create(pk=1, voice_schedule=[["default", 0, 23]])
        self.assertIn("No observation source has been chosen", self.fact().summary)
        self.gateway_report()
        fact = self.fact()
        self.assertEqual(fact.state, "ready")
        self.assertIn("confirm it under Observation Source", fact.summary)
        config.observation_provider = "none"
        config.save()
        self.assertIn("as selected", self.fact().summary)

    def test_an_nws_station_through_its_life(self):
        self.station(observation_provider="nws", nws_observation_station="")
        self.assertEqual(self.fact().state, "needs_attention")
        self.station(nws_observation_station="KSTJ")
        self.assertEqual(self.fact().state, "degraded")                         # nothing received yet
        self.nws_report(age_hours=0.5)
        self.assertEqual(self.fact().state, "ready")
        self.assertIn("St. Joseph", self.fact().summary)
        self.status("nws", "KSTJ", ok=False, stage="retrieval", error="The NWS did not answer in time.",
                    failing_since=self.NOW.isoformat())
        fact = self.fact()
        self.assertEqual((fact.state, fact.evidence["stage"]), ("ready", "retrieval"))      # temporary
        self.nws_report(age_hours=2)
        self.assertEqual(self.fact().state, "degraded")
        self.nws_report(age_hours=7)
        self.assertEqual(self.fact().state, "needs_attention")
        self.assertIn("did not answer in time", self.fact().summary)

    def test_another_stations_report_is_not_this_ones(self):
        self.station(observation_provider="nws", nws_observation_station="KMCI")
        self.nws_report()
        self.assertEqual(self.fact().state, "degraded")

    def test_the_nws_fallback_through_an_outage(self):
        self.station(observation_provider="gw3000", nws_observation_station="KSTJ", observation_fallback_enabled=True)
        self.gateway_report()
        fact = self.fact()                                                      # the gateway reports
        self.assertEqual((fact.state, fact.evidence["active"]), ("ready", "gw3000"))
        self.assertIn("KSTJ stands by", fact.summary)
        self.gateway_report(age_hours=8)
        self.nws_report(age_hours=0.5)
        fact = self.fact()                                                      # the stand-in is in use
        self.assertEqual((fact.state, fact.evidence["active"]), ("degraded", "nws"))
        self.assertIn("instead of the gateway", fact.summary)
        self.assertNotIn("left out", fact.summary)
        self.nws_report(age_hours=2)
        self.status("gw3000", fallback={"station_id": "KSTJ", "error": "The NWS did not answer in time."})
        fact = self.fact()                                                      # neither
        self.assertEqual((fact.state, fact.evidence["active"]), ("needs_attention", ""))
        self.assertIn("No observations from either source", fact.summary)
        self.assertIn("did not answer in time", fact.summary)
        self.gateway_report(age_hours=1)
        self.assertEqual(self.fact().state, "degraded")
        self.gateway_report()
        self.status("gw3000", last_outage={"since": (self.NOW - timedelta(hours=8)).isoformat(),
                                           "until": (self.NOW - timedelta(minutes=30)).isoformat(),
                                           "fallback_used": True})
        fact = self.fact()                                                      # recovered
        self.assertEqual(fact.state, "ready")
        self.assertIn("recovered 30 min ago after 7 h on the NWS fallback station", fact.summary)

    def test_a_fallback_that_is_off_is_not_mentioned(self):
        self.station(observation_provider="gw3000", nws_observation_station="KSTJ")
        self.gateway_report(age_hours=1)
        self.nws_report()
        fact = self.fact()
        self.assertEqual(fact.state, "degraded")
        self.assertNotIn("KSTJ", fact.summary)

    def test_a_gateway_outage_shows_the_refusal_but_no_secret(self):
        self.station(observation_provider="gw3000")
        self.write_local({"gw3000": {"passkey": SECRET}})
        self.gateway_report(age_hours=8)
        (self.data / wx.GATEWAY_REFUSED_FILENAME).write_text(json.dumps(
            {"refused_at": self.NOW.isoformat(), "reason": "the passkey does not match"}))
        fact = self.fact()
        self.assertEqual(fact.state, "needs_attention")
        self.assertIn("the passkey does not match", fact.summary)
        everything = " ".join(repr(f) for f in self.snapshot.facts)
        self.assertNotIn(SECRET, everything)

    def test_the_station_local_file(self):
        self.station()
        self.write_local({"gw3000": {"passkey": SECRET}}, mode=0o644)
        fact = self.fact("station_file")
        self.assertEqual(fact.state, "degraded")
        self.assertNotIn(SECRET, repr(fact))
        self.local.chmod(0o640)
        self.assertEqual(self.fact("station_file").state, "ready")
        self.write_local("{")
        self.assertEqual(self.fact("station_file").state, "needs_attention")

    def test_reused_audio_is_as_fresh_as_its_last_confirmation(self):
        self.station(forecast_product_enabled=True)
        path = self.library / "WxForecast" / "forecast.flac"
        path.parent.mkdir()
        path.write_bytes(b"audio")
        old = self.NOW.timestamp() - 30 * 3600
        os.utime(path, (old, old))
        make_track(path, make_category("WxForecast"), ready2air=True)
        write_matching_provenance(self.data, "WxForecast", path)
        self.assertEqual(self.fact("generated_artifact:wx_forecast").state, "needs_attention")    # 30 hours old
        wx_products.record_published(self.data, wx_products.FORECAST, path, "Sunny.", "v", "t",
                                     now=self.NOW.timestamp() - 600)
        self.assertEqual(self.fact("generated_artifact:wx_forecast").state, "ready")

    def test_a_product_turned_off_with_audio_left_behind_says_so(self):
        self.station(forecast_product_enabled=False)
        (self.library / "WxForecast").mkdir()
        (self.library / "WxForecast" / "forecast.flac").write_bytes(b"audio")
        fact = self.fact("generated_artifact:wx_forecast")
        self.assertEqual(fact.state, "optional_disabled")
        self.assertIn("keep WxForecast out of the rotations", fact.summary)

    def test_an_announcement_without_weather_is_shown_for_what_it_is(self):
        self.station(temperature_product_enabled=True)
        path = self.library / "WxTemp" / "current_temp.flac"
        path.parent.mkdir()
        path.write_bytes(b"audio")
        os.utime(path, (self.NOW.timestamp(),) * 2)
        make_track(path, make_category("WxTemp"), ready2air=True)
        write_matching_provenance(self.data, "WxTemp", path)
        sidecar = next(p for p in self.data.rglob("*.json") if "source_kind" in p.read_text())
        recorded = json.loads(sidecar.read_text())
        for kind, state, words in (("derived_local", "ready", "present"), ("unavailable", "degraded", "not available"),
                                   ("forecast_fallback", "ready", "gives the forecast")):
            sidecar.write_text(json.dumps({**recorded, "source_kind": kind}))
            with self.subTest(kind=kind):
                fact = self.fact("generated_artifact:wx_temp")
                self.assertEqual(fact.state, state)
                self.assertIn(words, fact.summary)


class RotationReminderTests(FormCase):
    """Turning a product off does not take its last recording off the air; the operator is told where it still is."""

    def setUp(self):
        super().setUp()
        self.client.force_login(get_user_model().objects.create_superuser("operator", "o@example.org", "x"))
        self.category = make_category("WxTemp")
        self.slot = RotationSlot.objects.create(rotation=Rotation.objects.create(name="Mornings"), position=1,
                                                category=self.category)
        self.path = self.library / "WxTemp" / "current_temp.flac"
        self.path.parent.mkdir()
        self.path.write_bytes(b"audio")

    def fact(self):
        return get_weather_diagnostics(data_dir=self.data, library_root=self.library).get("generated_artifact:wx_temp")

    def test_saving_a_product_off_names_the_rotations(self):
        config = self.station(observation_provider="none")
        page = self.client.post(reverse("admin:weather_weatherconfig_change", args=[config.pk]),
                                self.data_for(config, temperature_product_enabled="off"), follow=True)
        self.assertContains(page, "WxTemp is still in rotation Mornings")
        self.assertContains(page, "keeps airing")

    def test_weather_health_repeats_it_until_it_is_done(self):
        self.station(temperature_product_enabled=False)
        self.assertEqual(self.fact().state, "degraded")
        self.assertIn("rotation Mornings", self.fact().summary)
        self.slot.delete()
        self.assertEqual(self.fact().state, "optional_disabled")
        track = make_track(self.path, self.category, ready2air=True)
        PlaylistItem.objects.create(playlist=Playlist.objects.create(name="Sunday"), track=track, position=1)
        self.assertIn("playlist Sunday", self.fact().summary)


class ContactTests(FormCase):
    def test_the_contact_is_set_in_the_admin_and_kept_by_an_older_post(self):
        config = self.station()
        form = WeatherConfigForm(self.data_for(config, nws_contact_email="weather@example.org"), instance=config)
        self.assertTrue(form.is_valid(), form.errors)
        config = form.save()
        form = WeatherConfigForm(self.data_for(config), instance=config)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().nws_contact_email, "weather@example.org")
        self.assertFalse(WeatherConfigForm(self.data_for(config, nws_contact_email="not an address"),
                                           instance=config).is_valid())
