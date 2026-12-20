"""iWeather Release C: the admin's "Regenerate" buttons -- the launch, the progress shown, and who may use them."""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock

from django.contrib.auth.models import Permission, User
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from isadoraair import wx_products
from library.models import Artist, Category, CategoryKind, Track
from weather import forecast_regeneration
from weather.models import WeatherConfig


@override_settings(SECURE_SSL_REDIRECT=False)
class RegenerationTests(TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="isadoraair-regenerate-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        overrides = override_settings(WEATHER_DATA_DIR=str(self.tmp), LIBRARY_ROOT=str(self.tmp / "music"),
                                      WEATHER_INGEST_PYTHON=sys.executable)
        overrides.enable()
        self.addCleanup(overrides.disable)
        WeatherConfig.objects.create(pk=1, identity_seeded=True)
        self.client.force_login(User.objects.create_superuser("regen", "r@example.invalid", "pw"))
        self.popen = MagicMock()

    def url(self, mode="1day"):
        return reverse("admin:weather_weatherconfig_regenerate", args=[mode])

    def record(self, **fields):
        wx_products.write_regeneration(self.tmp, "1day", {"job": "j", "requested_at": time.time(), **fields})

    def test_a_launch_runs_the_producer_detached_at_low_priority(self):
        result = forecast_regeneration.launch("3day", username="regen", popen=self.popen)
        self.assertEqual((result["state"], result["active"]), ("queued", True))
        (command,), options = self.popen.call_args
        self.assertEqual(command[:6], ["/usr/bin/nice", "-n", "10", "/usr/bin/ionice", "-c", "3"])
        self.assertEqual(command[6:9], ["/usr/bin/gnutimeout", "--signal=KILL", "10m"])
        self.assertEqual(command[9], sys.executable)
        self.assertTrue(command[10].endswith("weather_ingest/wx_forecast.py"))
        self.assertEqual(command[11:], ["--mode", "3day", "--voice", "auto", "--manual", result["job"]])
        self.assertTrue(options["start_new_session"])
        self.assertEqual(options["env"]["ISADORAAIR_ROUTINE_REFRESH_MONITORED"], "1")

    def test_the_command_chain_really_starts(self):
        fake = self.tmp / "python"
        fake.write_text(f'#!/bin/sh\necho "$@" > "{self.tmp}/argv.tmp" && mv "{self.tmp}/argv.tmp" "{self.tmp}/argv"\n')
        fake.chmod(0o755)
        with override_settings(WEATHER_INGEST_PYTHON=str(fake)):
            job = forecast_regeneration.launch("1day")["job"]
        deadline = time.monotonic() + 15
        while not (self.tmp / "argv").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIn(f"--mode 1day --voice auto --manual {job}", (self.tmp / "argv").read_text())

    def test_a_second_request_and_a_timer_s_render_are_refused(self):
        forecast_regeneration.launch("1day", popen=self.popen)
        with self.assertRaisesRegex(forecast_regeneration.Refused, "already being rendered"):
            forecast_regeneration.launch("1day", popen=self.popen)
        forecast_regeneration.launch("3day", popen=self.popen)                  # the other forecast is free
        wx_products.write_regeneration(self.tmp, "1day", {"job": "old", "state": "done"})
        with wx_products.render_lock(self.tmp, "1day", 0) as held:               # its timer is running
            self.assertTrue(held)
            with self.assertRaisesRegex(forecast_regeneration.Refused, "already being rendered"):
                forecast_regeneration.launch("1day", popen=self.popen)
        self.assertEqual(self.popen.call_count, 2)

    def test_a_product_turned_off_or_a_missing_environment_starts_nothing(self):
        WeatherConfig.objects.update(forecast_product_enabled=False)
        with self.assertRaisesRegex(forecast_regeneration.Refused, "turned off under Audio Products"):
            forecast_regeneration.launch("3day", popen=self.popen)
        with override_settings(WEATHER_INGEST_PYTHON=str(self.tmp / "absent")):
            with self.assertRaisesRegex(forecast_regeneration.Refused, "not installed"):
                forecast_regeneration.launch("1day", popen=self.popen)
        self.popen.assert_not_called()

    def test_a_process_that_cannot_start_is_reported(self):
        with self.assertRaisesRegex(forecast_regeneration.Refused, "could not be started"):
            forecast_regeneration.launch("1day", popen=MagicMock(side_effect=OSError("no")))
        self.assertEqual(forecast_regeneration.status("1day")["state"], "failed")

    def test_progress_follows_the_producer_and_an_abandoned_run_is_said_to_have_stopped(self):
        self.assertEqual(forecast_regeneration.status("1day")["state"], "none")
        self.record(state="queued")
        self.assertEqual(forecast_regeneration.status("1day")["state"], "queued")
        later = time.time() + forecast_regeneration.STARTING_SECONDS + 1
        self.assertEqual(forecast_regeneration.status("1day", now=later)["state"], "failed")
        self.record(state="rendering", message="Speaking.")
        with wx_products.render_lock(self.tmp, "1day", 0):
            self.assertEqual(forecast_regeneration.status("1day")["state"], "rendering")
        stopped = forecast_regeneration.status("1day")
        self.assertEqual(stopped["state"], "failed")
        self.assertIn("stopped before reporting", stopped["message"])

    def test_the_result_links_to_the_track(self):
        category = Category.objects.create(code="WxObs", name="WxObs", kind=CategoryKind.objects.get_or_create(
            name="Spoken")[0])
        track = Track.objects.create(filepath=str(self.tmp / "music" / "WxObs" / "current_obs.flac"), category=category,
                                     title="Current", artist=Artist.objects.create(name="Weather"))
        self.record(state="done", message="Published.")
        self.assertEqual(forecast_regeneration.status("1day")["track_url"],
                         reverse("library:track-detail", args=[track.pk]))
        self.assertIsNone(forecast_regeneration.status("3day")["track_url"])

    def test_the_page_has_both_buttons(self):
        body = self.client.get(reverse("admin:weather_weatherconfig_change", args=[1])).content.decode()
        for text in ("Regenerate Short Forecast", "Regenerate Three-Day Forecast", f'data-url="{self.url("1day")}"',
                     f'data-url="{self.url("3day")}"', "does not put anything on air"):
            self.assertIn(text, body, text)

    def test_the_endpoint_needs_change_permission_and_a_csrf_token(self):
        self.assertEqual(self.client.get(self.url()).json()["state"], "none")
        self.assertEqual(self.client.get(self.url("weekly")).status_code, 404)
        self.assertEqual(self.client.delete(self.url()).status_code, 405)
        viewer = User.objects.create_user("viewer", password="pw", is_staff=True)
        viewer.user_permissions.set(Permission.objects.filter(codename="view_weatherconfig"))
        self.client.force_login(viewer)
        self.assertEqual(self.client.post(self.url()).status_code, 403)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(User.objects.get(username="regen"))
        self.assertEqual(strict.post(self.url()).status_code, 403)
        self.assertFalse(os.path.exists(self.tmp / "regeneration" / "1day.json"))
