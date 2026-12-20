"""iWeather Release C: one administration for the two alert sources."""
import json
import re
import shutil
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from isadoraair.tts.models import StationTTSVoice
from isadoraair import wx_products
from monitoring.models import SystemEvent
from weather import diagnostics
from weather.forms import WeatherConfigForm
from weather.models import AmberAlertConfig, WeatherConfig, WeatherVoicePersona


@override_settings(SECURE_SSL_REDIRECT=False)
class WeatherAdminCase(TestCase):
    def setUp(self):
        voice = StationTTSVoice.objects.create(name="release_c_voice", enabled=True, provider_voice="af_jessica",
                                               engine=StationTTSVoice.Engine.KOKORO)
        WeatherVoicePersona.objects.create(slot="default", tts_voice=voice)
        self.cfg = WeatherConfig.objects.create(pk=1, voice_schedule=[["default", 0, 23]], nws_alert_zone="KSC143",
                                                identity_seeded=True)
        self.user = User.objects.create_superuser("release-c", "c@example.invalid", "pw")
        self.client.force_login(self.user)
        self.change_url = reverse("admin:weather_weatherconfig_change", args=[1])

    def post(self, **changes):
        """The page saved as a browser would send it, with ``changes``; None removes a field."""
        response = self.client.get(self.change_url)
        form = response.context["adminform"].form
        data = {}
        for name in form.fields:
            value = form[name].value()
            if name == "voice_schedule":
                for hour in range(24):
                    data[f"voice_schedule_{hour}"] = "default"
            elif value is True:
                data[name] = "on"
            elif value not in (None, False):
                data[name] = getattr(value, "pk", value)
        data.update(changes)
        data = {name: value for name, value in data.items() if value is not None}
        with self.captureOnCommitCallbacks(execute=True):
            result = self.client.post(self.change_url, data)
        if result.status_code != 302:
            self.fail(result.context["adminform"].form.errors)
        self.cfg.refresh_from_db()
        return result

    def page(self):
        return self.client.get(self.change_url).content.decode()


class AlertSourceAdminTests(WeatherAdminCase):
    def amber(self):
        return AmberAlertConfig.objects.filter(pk=1).first()

    def test_both_switches_and_both_statuses_are_on_one_page(self):
        body = self.page()
        for text in ("Alert Sources", "NWS weather alerts", "AMBER-family alerts", "NWS status", "AMBER status",
                     "AMBER event codes, SAME area codes and wording", "does not replace it"):
            self.assertIn(text, body, text)

    def test_nws_off_is_saved_audited_and_passed_to_the_weather_jobs(self):
        self.assertTrue(self.cfg.alerts_enabled)
        self.post(nws_alerts_enabled="0")
        self.assertEqual((self.cfg.nws_alerts_enabled, self.cfg.alerts_enabled), (False, False))
        event = SystemEvent.objects.filter(title="Weather configuration updated").latest("id")
        self.assertEqual(event.detail["changed_fields"], ["nws_alerts_enabled"])
        self.assertIn("NWS alerts are turned off", self.page())
        out = StringIO()
        call_command("dump_weather_config", stdout=out)
        dumped = json.loads(out.getvalue())
        self.assertEqual((dumped["nws_alerts_enabled"], dumped["alerts_enabled"]), (False, False))
        self.post(nws_alerts_enabled="1")
        self.assertTrue(self.cfg.alerts_enabled)

    def test_the_amber_switch_is_stored_only_in_the_amber_configuration(self):
        AmberAlertConfig.objects.create(pk=1, enabled=False, event_codes="CAE", same_codes="020169")
        self.post(amber_alerts_enabled="1")
        self.assertTrue(self.amber().enabled)
        self.assertEqual((self.amber().event_codes, self.amber().same_codes), ("CAE", "020169"))
        event = SystemEvent.objects.filter(title="AMBER alert configuration updated").latest("id")
        self.assertEqual(event.detail["changed_fields"], ["enabled"])
        out = StringIO()
        call_command("dump_weather_config", stdout=out)
        self.assertTrue(json.loads(out.getvalue())["amber_enabled"])
        self.post(amber_alerts_enabled="0")
        self.assertFalse(self.amber().enabled)

    def test_a_page_posted_without_the_switches_changes_neither_source(self):
        AmberAlertConfig.objects.create(pk=1, enabled=True)
        self.post(nws_alerts_enabled=None, amber_alerts_enabled=None)
        self.assertEqual((self.cfg.nws_alerts_enabled, self.amber().enabled), (True, True))
        self.assertFalse(SystemEvent.objects.filter(title="AMBER alert configuration updated").exists())

    def test_a_user_who_may_not_change_amber_settings_cannot_switch_it(self):
        AmberAlertConfig.objects.create(pk=1, enabled=True)
        limited = User.objects.create_user("weather-only", password="pw", is_staff=True)
        limited.user_permissions.set(Permission.objects.filter(
            content_type__app_label="weather", codename__in=["change_weatherconfig", "view_weatherconfig"]))
        self.client.force_login(limited)
        with patch("weather.admin.WeatherConfigAdmin.has_change_permission", return_value=True), \
                patch("weather.admin.WeatherConfigAdmin.has_view_permission", return_value=True):
            self.post(amber_alerts_enabled="0")
        self.assertTrue(self.amber().enabled)

    def test_the_form_reads_on_and_off(self):
        for posted, expected in (("1", True), ("on", True), ("0", False)):
            form = WeatherConfigForm(data={"nws_alert_zone": "KSC143", "nws_alerts_enabled": posted},
                                     instance=WeatherConfig.objects.get(pk=1))
            form.is_valid()
            self.assertIs(form.cleaned_data["nws_alerts_enabled"], expected, posted)


class MusicBedAdminTests(WeatherAdminCase):
    def setUp(self):
        super().setUp()
        base = Path(tempfile.mkdtemp(prefix="isadoraair-musicbed-admin-"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        self.media, self.outside, self.data_dir = base / "media", base / "outside", base / "data"
        for folder in (self.media, self.outside, self.data_dir):
            folder.mkdir()
        (self.media / "bed.wav").write_bytes(b"RIFF bed")
        (self.outside / "secret.wav").write_bytes(b"RIFF no")
        roots = override_settings(FX_CART_BROWSE_ROOTS=[("library", "Music Library", str(self.media))])
        roots.enable()
        self.addCleanup(roots.disable)
        self.browse_url = reverse("admin:weather_weatherconfig_music_bed_browse")

    def form(self, **data):
        form = WeatherConfigForm(data={"nws_alert_zone": "KSC143", **data},
                                 instance=WeatherConfig.objects.get(pk=1))
        form.is_valid()
        return form

    def errors(self, form, field):
        return " ".join(form.errors.get(field, []))

    def test_the_section_follows_audio_products_with_the_server_picker(self):
        body = self.page()
        headings = re.findall(r"<h2[^>]*fieldset-heading[^>]*>\s*([^<]+?)\s*</h2>", body)
        at = headings.index("Forecast Music Bed")
        self.assertEqual(headings[at - 1:at + 2], ["Audio Products", "Forecast Music Bed", "Notifications"])
        self.assertIn("(WxObs)", body)
        self.assertIn("(WxForecast)", body)
        self.assertIn(f'data-browse-url="{self.browse_url}"', body)
        self.assertIn('data-input="id_forecast_music_bed_path"', body)

    def test_defaults_are_off_and_minus_thirteen(self):
        self.assertEqual((self.cfg.forecast_music_bed_enabled, self.cfg.forecast_music_bed_gain_db), (False, -13.0))

    def test_a_chosen_file_is_saved_audited_and_kept_when_the_bed_is_turned_off(self):
        self.post(forecast_music_bed_enabled="on", forecast_music_bed_path=str(self.media / "bed.wav"),
                  forecast_music_bed_gain_db="-9")
        event = SystemEvent.objects.filter(title="Weather configuration updated").latest("id")
        self.assertIn("forecast_music_bed_path", event.detail["changed_fields"])
        out = StringIO()
        call_command("dump_weather_config", stdout=out)
        self.assertEqual(json.loads(out.getvalue())["forecast_music_bed"],
                         {"enabled": True, "path": str(self.media / "bed.wav"), "gain_db": -9.0})
        self.post(forecast_music_bed_enabled=None)
        self.assertEqual(
            (self.cfg.forecast_music_bed_enabled, self.cfg.forecast_music_bed_path, self.cfg.forecast_music_bed_gain_db),
            (False, str(self.media / "bed.wav"), -9.0))

    def test_the_path_keeps_to_the_permitted_media_folders_and_the_gain_to_its_range(self):
        for path, message in ((str(self.outside / "secret.wav"), "permitted media folder"),
                              (str(self.media / "../outside/secret.wav"), "permitted media folder"),
                              ("bed.wav", "absolute path"),
                              (str(self.media / "absent.wav"), "No audio file exists")):
            with self.subTest(path=path):
                self.assertIn(message, self.errors(self.form(forecast_music_bed_path=path), "forecast_music_bed_path"))
        self.assertIn("Choose the music file",
                      self.errors(self.form(forecast_music_bed_enabled="on", forecast_music_bed_path=""),
                                  "forecast_music_bed_path"))
        for gain in ("-41", "7"):
            self.assertTrue(self.errors(self.form(forecast_music_bed_gain_db=gain), "forecast_music_bed_gain_db"), gain)
        self.assertEqual(self.errors(self.form(forecast_music_bed_gain_db="0"), "forecast_music_bed_gain_db"), "")

    def test_browsing_needs_permission_to_change_the_weather_settings(self):
        listing = self.client.get(self.browse_url, {"root": "library", "path": ""})
        self.assertEqual(listing.status_code, 200)
        self.assertEqual([f["name"] for f in listing.json()["files"]], ["bed.wav"])
        self.assertEqual(self.client.get(self.browse_url, {"root": "library", "path": "../outside"}).status_code, 400)
        self.assertEqual(self.client.post(self.browse_url).status_code, 405)
        viewer = User.objects.create_user("viewer", password="pw", is_staff=True)
        viewer.user_permissions.set(Permission.objects.filter(codename="view_weatherconfig"))
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(self.browse_url, {"root": "library"}).status_code, 403)

    def test_weather_health_says_what_the_bed_is_doing(self):
        def fact():
            return diagnostics._check_forecast_music_bed(WeatherConfig.objects.get(pk=1), self.data_dir, "1day")

        self.assertEqual(fact().state, "optional_disabled")
        bed = str(self.media / "bed.wav")
        WeatherConfig.objects.update(forecast_music_bed_enabled=True, forecast_music_bed_path=bed)
        self.assertEqual(fact().state, "ready")
        wx_products.record_music_bed_status(self.data_dir, "1day", bed, "Mixing failed: bad stream")
        self.assertEqual(fact().state, "degraded")
        self.assertIn("Mixing failed: bad stream", fact().summary)
        wx_products.record_music_bed_status(self.data_dir, "1day", bed)
        self.assertEqual(fact().state, "ready")
        WeatherConfig.objects.update(forecast_music_bed_path=str(self.media / "gone.wav"))
        self.assertEqual(fact().state, "degraded")
        self.assertIn("voice only", fact().summary)

    def test_one_forecast_s_bed_failure_is_not_hidden_by_the_other_s_success(self):
        def facts():
            cfg = WeatherConfig.objects.get(pk=1)
            return [diagnostics._check_forecast_music_bed(cfg, self.data_dir, m).state for m in ("1day", "3day")]

        bed = str(self.media / "bed.wav")
        WeatherConfig.objects.update(forecast_music_bed_enabled=True, forecast_music_bed_path=bed)
        wx_products.record_music_bed_status(self.data_dir, "1day", bed, "Mixing failed")
        wx_products.record_music_bed_status(self.data_dir, "3day", bed)
        self.assertEqual(facts(), ["degraded", "ready"])
        WeatherConfig.objects.update(conditions_product_enabled=False)
        self.assertEqual(facts(), ["optional_disabled", "ready"])
