"""iWeather Release C: one administration for the two alert sources."""
import json
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from isadoraair.tts.models import StationTTSVoice
from monitoring.models import SystemEvent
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
