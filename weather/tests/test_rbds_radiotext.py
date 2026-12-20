"""Weather RadioText in the RBDS engine: the settings bridge (weather/rbds_source.py) and the rotation slots.

No network and no live station files: observations and snapshots are written to a private directory, and the engine's
runtime files are redirected (rbds.tests.PrivateRuntimeStateMixin)."""
import json
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from django.test import TestCase, override_settings

from isadoraair import wx_observations as wx
from library.models import StationTimeConfig
from rbds.models import RBDSConfig, RBDSMessage
from rbds.services.rbds_manager import RBDSManager
from rbds.services.rotation import RTRotation
from rbds.tests import PrivateRuntimeStateMixin
from weather import rbds_source
from weather.models import AmberAlertConfig, WeatherAlertType, WeatherConfig

NOW = datetime(2026, 12, 20, 19, 0, tzinfo=timezone.utc)          # 1 PM Central


def iso(moment):
    return moment.astimezone(timezone.utc).isoformat()


class WeatherDataMixin:
    def setUp(self):
        super().setUp()
        self.data = Path(tempfile.mkdtemp(prefix="isadoraair-rbds-wx-"))
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        override = override_settings(WEATHER_DATA_DIR=self.data)
        override.enable()
        self.addCleanup(override.disable)
        rbds_source.reset_cache()
        self.addCleanup(rbds_source.reset_cache)
        StationTimeConfig.objects.update_or_create(pk=1, defaults={"timezone": "America/Chicago"})
        self.cfg = WeatherConfig.load()
        # A configured station, not a new one still waiting to confirm its alert areas.
        self.configure(rbds_weather_mode="combined", observation_provider="gw3000", spoken_locality="Salina",
                       alert_confirmation_required=False)

    def configure(self, **changes):
        WeatherConfig.objects.filter(pk=self.cfg.pk).update(**changes)
        rbds_source.reset_cache()

    def gateway(self, at=NOW, **fields):
        report = {"timestamp": iso(at), "model": "GW3000", "tempf": 61.2, "humidity": 40, "winddir": 315,
                  "windspeedmph": 10, "windgustmph": 10}
        report.update(fields)
        (self.data / "latest_weather.json").write_text(json.dumps(report))

    def nws_observation(self, at=NOW, station="KSLN", **values):
        observation = wx.Observation(wx.NWS, station, "Salina", at, at, values or {"temperature_f": 43.0})
        (self.data / wx.NWS_OBSERVATION_FILENAME).write_text(json.dumps(observation.to_dict()))

    def alerts(self, *entries, source="active_watches_warnings.json"):
        (self.data / source).write_text(json.dumps(list(entries)))

    def tornado(self, end, **changes):
        entry = {"key": "KTOP.TO.W.0001", "event": "Tornado Warning", "areas": [self.cfg.nws_alert_zone or "KSC143"],
                 "ugc": [self.cfg.nws_alert_zone or "KSC143"], "home": True, "critical": True, "rank": 0,
                 "ends": iso(end), "expires": iso(end), "valid_until": iso(end), "detail_until": iso(end)}
        entry.update(changes)
        return entry


class BridgeTests(WeatherDataMixin, TestCase):
    def test_only_combined_mode_sends_anything(self):
        self.gateway()
        for mode in ("off", "split"):
            self.configure(rbds_weather_mode=mode)
            self.assertEqual(rbds_source.current(NOW).lines, (), mode)
        self.configure(rbds_weather_mode="combined")
        self.assertEqual(rbds_source.current(NOW).lines, ("Salina: 61F | Wind NW 10 mph | Humidity 40%",))

    def test_conditions_use_the_selected_observation_and_never_an_old_one(self):
        self.gateway()
        self.assertTrue(rbds_source.current(NOW).conditions)
        old = NOW - timedelta(seconds=wx.MAX_AGE_SECONDS[wx.GW3000] + 60)
        self.gateway(at=old)
        self.assertEqual(rbds_source.current(NOW, force=True).lines, ())          # not shown, not kept
        self.configure(observation_provider="none")
        self.gateway()
        self.assertEqual(rbds_source.current(NOW, force=True).lines, ())          # no observations: nothing to say

    def test_the_gateway_falls_back_to_the_nws_station_and_returns(self):
        self.configure(observation_fallback_enabled=True, nws_observation_station="KSLN",
                       spoken_fallback_locality="Salina Airport")
        self.gateway(at=NOW - timedelta(hours=1))                                  # the gateway has been silent
        self.nws_observation(at=NOW - timedelta(minutes=10), temperature_f=43.0, humidity_pct=70)
        stand_in = rbds_source.current(NOW, force=True)
        self.assertEqual(stand_in.lines, ("KSLN: 43F | Humidity 70%",))             # a long locality gives way to the id
        self.configure(spoken_fallback_locality="Salina")
        self.assertTrue(rbds_source.current(NOW, force=True).lines[0].startswith("Salina: 43F"))
        self.gateway()                                                              # the gateway is back
        self.assertEqual(rbds_source.current(NOW, force=True).lines, ("Salina: 61F | Wind NW 10 mph | Humidity 40%",))

    def test_an_nws_station_is_the_selected_source(self):
        self.configure(observation_provider="nws", nws_observation_station="KSTJ", spoken_locality="St Joseph")
        self.nws_observation(station="KSTJ", temperature_f=38.0, humidity_pct=65)
        self.assertEqual(rbds_source.current(NOW, force=True).lines, ("St Joseph: 38F | Humidity 65%",))

    def test_an_alert_takes_over_and_gives_way_when_it_ends(self):
        self.gateway()
        end = NOW + timedelta(minutes=30)
        self.alerts(self.tornado(end))
        self.configure(nws_alert_zone="KSC143")
        shown = rbds_source.current(NOW, force=True)
        self.assertEqual(len(shown.lines), 1)
        self.assertTrue(shown.lines[0].startswith("Tornado Warning: Ottawa KS until "), shown.lines)
        self.gateway(at=NOW + timedelta(minutes=31))
        later = rbds_source.current(NOW + timedelta(minutes=31), force=True)
        self.assertTrue(later.conditions)

    def test_the_nws_switch_and_the_unconfirmed_coverage_gate_are_honored(self):
        self.gateway()
        self.configure(nws_alert_zone="KSC143")
        self.alerts(self.tornado(NOW + timedelta(hours=1)))
        self.assertEqual(rbds_source.current(NOW, force=True).alerts, 1)
        self.configure(nws_alerts_enabled=False)
        self.assertEqual((rbds_source.current(NOW, force=True).alerts, rbds_source.current(NOW).conditions), (0, True))
        self.configure(nws_alerts_enabled=True, alert_confirmation_required=True)
        self.assertEqual(rbds_source.current(NOW, force=True).alerts, 0)          # the coverage is not confirmed
        self.configure(alert_confirmation_required=True, alerts_confirmed_at=NOW)
        self.assertEqual(rbds_source.current(NOW, force=True).alerts, 1)

    def test_the_stations_own_type_choices_decide(self):
        self.gateway()
        self.configure(nws_alert_zone="KSC143")
        self.alerts(self.tornado(NOW + timedelta(hours=1)))
        WeatherAlertType.objects.create(name="Tornado Warning", announce=True, reminder=True, radiotext=False)
        self.assertEqual(rbds_source.current(NOW, force=True).alerts, 0)
        WeatherAlertType.objects.filter(name="Tornado Warning").update(radiotext=None)
        self.assertEqual(rbds_source.current(NOW, force=True).alerts, 1)
        WeatherAlertType.objects.filter(name="Tornado Warning").update(announce=False, reminder=False)
        self.assertEqual(rbds_source.current(NOW, force=True).alerts, 0)          # off for announcing and reminding

    def test_amber_needs_its_own_radiotext_switch_and_the_amber_master_switch(self):
        self.gateway()
        amber = {"identifier": "A", "event_code": "CAE", "event": "Child Abduction Emergency", "sender_name": "KBI",
                 "expires": iso(NOW + timedelta(hours=2)), "areas": ["020143"]}
        self.alerts(amber, source="active_amber_alerts.json")
        self.assertEqual(rbds_source.current(NOW, force=True).alerts, 0)
        self.configure(rbds_amber_enabled=True)
        self.assertEqual(rbds_source.current(NOW, force=True).alerts, 0)          # the AMBER master switch is off
        AmberAlertConfig.objects.update_or_create(pk=1, defaults={"enabled": True})
        shown = rbds_source.current(NOW, force=True)
        self.assertTrue(shown.lines[0].startswith("AMBER Alert (KBI) until "))
        AmberAlertConfig.objects.filter(pk=1).update(enabled=False)
        self.assertEqual(rbds_source.current(NOW, force=True).alerts, 0)

    def test_an_answer_is_kept_for_seconds_but_never_past_its_alert(self):
        self.gateway()
        self.configure(nws_alert_zone="KSC143")
        end = NOW + timedelta(seconds=30)
        self.alerts(self.tornado(end))
        with mock.patch.object(rbds_source, "_compute", wraps=rbds_source._compute) as compute:
            rbds_source.current(NOW, force=True)
            rbds_source.current(NOW + timedelta(seconds=1))
            self.assertEqual(compute.call_count, 1)                                # cached
            expired = rbds_source.current(NOW + timedelta(seconds=31))
            self.assertEqual(compute.call_count, 2)                                # recomputed at the alert's end
        self.assertEqual(expired.alerts, 0)

    def test_a_failure_is_no_text_and_never_the_last_text(self):
        self.gateway()
        self.assertTrue(rbds_source.current(NOW, force=True).lines)
        with mock.patch.object(rbds_source, "_compute", side_effect=RuntimeError("boom")):
            failed = rbds_source.current(NOW, force=True)
        self.assertEqual(failed.lines, ())
        self.assertTrue(failed.problems)

    def test_the_preview_reports_the_mode_and_what_limits_it(self):
        preview = rbds_source.preview(NOW)
        self.assertEqual(preview["mode"], "combined")
        self.assertEqual(preview["sources"]["nws"], "missing")                      # no snapshot yet: unknown, not clear


@mock.patch("rbds.services.rbds_manager.close_old_connections", new=lambda: None)
class EngineSlotTests(WeatherDataMixin, PrivateRuntimeStateMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.manager = RBDSManager()
        self.message = RBDSMessage.objects.create(name="Weather", source_type="wx", display_seconds=8, sort_order=2)
        self.promo = RBDSMessage.objects.create(name="Promo", source_type="static", text="Listen live", display_seconds=6,
                                                sort_order=3)

    def slots(self, lines):
        with mock.patch.object(rbds_source, "current", return_value=mock.Mock(lines=tuple(lines))):
            return self.manager._rotation_slots(list(RBDSMessage.objects.order_by("sort_order")))

    def test_each_line_is_a_slot_shown_for_the_messages_display_seconds(self):
        promos, by_name, texts = self.slots(["Tornado Warning: Salina KS until 2 PM", "AMBER Alert until 3 PM"])
        self.assertEqual([seconds for _name, seconds in promos], [8, 8, 6])
        self.assertEqual(len(texts), 2)
        self.assertEqual(promos[2][0], "Promo")
        self.assertEqual([by_name[name].name for name, _s in promos], ["Weather", "Weather", "Promo"])

    def test_with_nothing_to_say_there_is_no_slot_and_the_rest_of_the_rotation_is_unchanged(self):
        promos, _by, texts = self.slots([])
        self.assertEqual((promos, texts), ([("Promo", 6)], {}))

    def test_the_line_is_sent_whole_with_the_generic_rt_plus_tag_never_split_or_cut(self):
        line = "Tornado Warning: Buchanan, Andrew MO until 8:30 PM - now"
        promos, by_name, texts = self.slots([line])
        slot = promos[0][0]
        config = mock.Mock(use_rt_plus=True, now_playing_format="{artist} - {title}")
        text, artist, title = self.manager._resolve_rt_content(config, {}, "promo", slot, by_name, texts)
        self.assertEqual((text, artist, title), (line, None, None))
        self.assertLessEqual(len(text), 64)

    def test_the_rotation_shows_each_alert_then_returns_to_now_playing_and_drops_an_ended_alert(self):
        clock = [0.0]
        rotation = RTRotation(clock=lambda: clock[0], nowplaying_min_seconds=20)
        seen = []

        def run(lines, seconds, step=1.0):
            promos, _by, _texts = self.slots(lines)
            for _ in range(int(seconds / step)):
                clock[0] += step
                source, name = rotation.advance(promos)
                seen.append((source, name.split("\x00")[-1] if name and "\x00" in name else name))

        run(["A", "B"], 70)
        sources = [source for source, _n in seen]
        self.assertEqual(sources[:20], ["nowplaying"] * 20)                         # the floor before a message interrupts
        self.assertEqual([n for s, n in seen if s == "promo"][:16], ["0"] * 8 + ["1"] * 8)
        run([], 30)
        # The alert ended: no weather slot is left, only the ordinary promo and now-playing.
        self.assertLessEqual({name for _source, name in seen[-25:]}, {None, "Promo"})

    def test_a_tick_in_the_engine_sends_the_line_through_the_whole_pipeline(self):
        self.manager._rt_rotation = RTRotation(clock=lambda: 1000.0, nowplaying_min_seconds=0)
        RBDSConfig.objects.update_or_create(pk=1, defaults={"nowplaying_min_seconds": 0})
        with mock.patch.object(rbds_source, "current",
                               return_value=mock.Mock(lines=("Salina: 61F | Wind NW 10 mph",))), \
                mock.patch.object(self.manager, "_send") as send, \
                mock.patch.object(self.manager, "_read_now_playing", return_value={"title": "Song", "artist": "Band"}):
            RBDSMessage.objects.filter(name="Promo").delete()
            self.manager._tick()
            self.manager._rt_rotation.advance([])           # no-op: keeps the rotation inspectable
        self.assertTrue(send.called)
        sent_rt = send.call_args.args[2] if len(send.call_args.args) > 2 else send.call_args.kwargs.get("rt")
        self.assertEqual(sent_rt, "Salina: 61F | Wind NW 10 mph")


# ---------------- settings, the form, diagnostics and the admin pages ----------------

from django.contrib.auth.models import User                     # noqa: E402
from django.urls import reverse                                  # noqa: E402

from weather.diagnostics import get_weather_diagnostics        # noqa: E402
from weather.forms import WeatherConfigForm                     # noqa: E402


class SettingsFormTests(TestCase):
    def post(self, config, **changes):
        data = {"station_lat": 39.13, "station_lon": -97.70, "sun_alt_threshold_deg": 3.0, "nws_alert_zone": "KSC143",
                "nws_forecast_office": "TOP", "nws_forecast_grid_x": 10, "nws_forecast_grid_y": 53,
                "nws_cloud_stations": "KCNK", "notify_email": "", "alert_sound_interval_minutes": "10",
                "alert_sound_trigger_events_text": ""}
        data.update({f"voice_schedule_{hour}": "default" for hour in range(24)})
        data.update(changes)
        form = WeatherConfigForm(data=data, instance=config)
        self.assertTrue(form.is_valid(), form.errors)
        return form.save()

    def setUp(self):
        from isadoraair.tts.models import StationTTSVoice
        from weather.models import WeatherVoicePersona
        voice = StationTTSVoice.objects.create(name="claira_sky", enabled=True, engine=StationTTSVoice.Engine.KOKORO,
                                               provider_voice="af_jessica")
        WeatherVoicePersona.objects.update_or_create(slot="default", defaults={"tts_voice": voice})
        self.config = WeatherConfig.load()
        WeatherConfig.objects.filter(pk=1).update(rbds_weather_mode="combined", rbds_amber_enabled=True,
                                                  voice_schedule=[["default", 0, 23]])
        self.config.refresh_from_db()

    def test_a_form_posted_without_the_settings_keeps_them(self):
        saved = self.post(self.config)
        self.assertEqual((saved.rbds_weather_mode, saved.rbds_amber_enabled), ("combined", True))

    def test_the_settings_are_changed_when_posted(self):
        saved = self.post(self.config, rbds_weather_mode="split", rbds_amber_enabled="0")
        self.assertEqual((saved.rbds_weather_mode, saved.rbds_amber_enabled), ("split", False))
        saved = self.post(saved, rbds_weather_mode="off", rbds_amber_enabled="1")
        self.assertEqual((saved.rbds_weather_mode, saved.rbds_amber_enabled), ("off", True))

    def test_an_unknown_mode_is_refused(self):
        form = WeatherConfigForm(data={"rbds_weather_mode": "everything"}, instance=self.config)
        self.assertFalse(form.is_valid())
        self.assertIn("rbds_weather_mode", form.errors)

    def test_nothing_is_switched_on_by_an_upgrade_or_a_new_station(self):
        WeatherConfig.objects.all().delete()
        fresh = WeatherConfig.load()
        self.assertEqual((fresh.rbds_weather_mode, fresh.rbds_amber_enabled), ("off", False))
        self.assertEqual(WeatherAlertType.objects.filter(radiotext__isnull=False).count(), 0)


class RadioTextDiagnosticsTests(TestCase):
    def fact(self):
        return get_weather_diagnostics().get("rbds_weather_radiotext")

    def setUp(self):
        self.config = WeatherConfig.load()

    def mode(self, mode):
        WeatherConfig.objects.filter(pk=1).update(rbds_weather_mode=mode)

    def test_a_station_that_uses_neither_arrangement_is_not_affected(self):
        self.assertEqual(self.fact().state, "not_applicable")

    def test_the_existing_split_arrangement_is_ready_and_untouched(self):
        RBDSMessage.objects.create(name="Temp", source_type="file", file_path="/var/lib/isadoraair/weather/rds_temp.txt")
        RBDSMessage.objects.create(name="Wind", source_type="file", file_path="/var/lib/isadoraair/weather/rds_wind.txt")
        self.assertEqual(self.fact().state, "ready")
        self.mode("split")
        self.assertEqual(self.fact().state, "ready")

    def test_combined_with_its_message_is_ready(self):
        self.mode("combined")
        RBDSMessage.objects.create(name="Weather", source_type="wx")
        self.assertEqual(self.fact().state, "ready")

    def test_a_conflict_or_an_ineffective_arrangement_is_a_warning_never_a_critical_alarm(self):
        self.mode("combined")
        self.assertEqual(self.fact().state, "degraded")                          # nothing carries it
        RBDSMessage.objects.create(name="Weather", source_type="wx")
        RBDSMessage.objects.create(name="Weather 2", source_type="wx")
        RBDSMessage.objects.create(name="Temp", source_type="file", file_path="/x/rds_temp.txt")
        summary = self.fact().summary
        self.assertIn("2 enabled RBDS messages", summary)
        self.assertIn("twice", summary)
        RBDSMessage.objects.all().delete()
        self.mode("off")
        RBDSMessage.objects.create(name="Weather", source_type="wx")
        self.assertEqual(self.fact().state, "degraded")                          # a message that sends nothing
        RBDSMessage.objects.all().update(enabled=False)
        self.assertEqual(self.fact().state, "not_applicable")                    # disabled messages do not count
        self.mode("split")
        self.assertEqual(self.fact().state, "degraded")                          # chosen, but nothing reads the files

    def test_health_never_turns_a_radiotext_arrangement_into_a_critical_state(self):
        self.mode("combined")
        from monitoring.services.probes import probe_weather
        status, detail = probe_weather(None)
        self.assertNotIn("rbds_weather_radiotext", detail.get("needs_attention_keys", []))


class AdminPageTests(WeatherDataMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.staff = User.objects.create_superuser("rt-admin", "rt@example.invalid", "pw")
        self.client.force_login(self.staff)

    def test_the_page_shows_the_arrangement_and_a_preview_with_character_counts(self):
        self.gateway(at=datetime.now(timezone.utc))                              # the preview uses the real clock
        self.configure(rbds_weather_mode="split")
        response = self.client.get(reverse("admin:weather_weatherconfig_change", args=[self.cfg.pk]), secure=True)
        self.assertEqual(response.status_code, 200)
        page = response.content.decode()
        self.assertIn("Weather RadioText (RBDS)", page)
        self.assertIn("The existing separate temperature and wind messages", page)
        self.assertIn("Salina: 61F | Wind NW 10 mph | Humidity 40%", page)       # what Combined would send now
        self.assertIn("it is not selected", page)

    def test_the_alert_type_list_has_a_radiotext_column_that_defaults_to_blank(self):
        WeatherAlertType.objects.create(name="Tornado Warning", announce=True, reminder=True)
        response = self.client.get(reverse("admin:weather_weatheralerttype_changelist"), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("radiotext", response.content.decode())
        self.assertIsNone(WeatherAlertType.objects.get(name="Tornado Warning").radiotext)

    def test_the_rbds_message_form_offers_the_iweather_source(self):
        response = self.client.get(reverse("admin:rbds_rbdsmessage_add"), secure=True)
        self.assertContains(response, "iWeather (conditions and public alerts)")
