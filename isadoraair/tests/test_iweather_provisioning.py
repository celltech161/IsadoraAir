"""deploy/provision_iweather.py on a made-up host: every path is private and no command reaches systemd or pip."""
import contextlib
import getpass
import importlib.util
import io
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("provision_iweather", ROOT / "deploy" / "provision_iweather.py")
tool = importlib.util.module_from_spec(spec)
import sys  # noqa: E402

sys.modules[spec.name] = tool           # dataclasses look their module up
spec.loader.exec_module(tool)


class FakeHost(tool.Host):
    """Runs nothing: records each command and answers the questions the tool asks."""
    products = {"temperature": True, "conditions": True, "forecast": False}

    def run(self, argv, as_user=False, capture=False):
        argv = [str(a) for a in argv]
        self.commands.append(argv)
        out = ""
        if "check" in argv:
            out = str(self.data) + "\n"
        elif "establish" in argv:
            self.data.mkdir()
        elif "dump_weather_config" in argv:
            out = json.dumps({"products": self.products})
        elif "is-enabled" in argv:
            out = "disabled\n"
        return subprocess.CompletedProcess(argv, 0, out, "")


class ProvisioningBase(SimpleTestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="isadoraair-provision-")
        self.addCleanup(holder.cleanup)
        tmp = Path(holder.name)
        root = tmp / "app"
        (root / "weather_ingest").mkdir(parents=True)
        (root / "manage.py").touch()
        (root / "deploy").symlink_to(ROOT / "deploy")
        (tmp / "units").mkdir()
        import grp
        self.host = FakeHost(root, getpass.getuser(), grp.getgrgid(os.getgid()).gr_name, tmp / "units",
                             tmp / "etc" / "iweather.json", (tmp / "station.json",), tmp / "isadoraair-tts")
        self.host.data = tmp / "data"
        self.units = tmp / "units"

    def ready(self):
        self.host.data.mkdir()
        self.host.tts_launcher.touch()
        for python in (self.host.venv_python, self.host.root / "venv/bin/python"):
            python.parent.mkdir(parents=True)
            python.touch()

    def main(self, *argv, root=True):
        out = io.StringIO()
        with patch.object(tool.os, "geteuid", return_value=0 if root else 1000), patch.object(tool.os, "fchown"), \
                contextlib.redirect_stdout(out):
            code = tool.main(list(argv), host=self.host)
        return code, out.getvalue()

    def changed(self):
        return [c for c in self.host.commands if not {"check", "is-enabled", "dump_weather_config", "-c"} & set(c)]


class ProvisioningTests(ProvisioningBase):
    def test_without_apply_nothing_changes_whatever_is_asked(self):
        code, said = self.main("--data-dir", "--venv", "--units", "--limits", "--enable", "forecast")
        self.assertEqual((code, self.changed(), list(self.units.iterdir())), (0, [], []))
        self.assertIn("Nothing was changed", said)
        for subject in ("data directory", "Python environment", "speech", "wx-update-local-data.service"):
            self.assertIn(f"[missing] {subject}", said)

    def test_apply_needs_root_and_a_named_step(self):
        self.assertEqual(self.main("--apply")[0], 2)
        self.assertEqual(self.main("--apply", "--units", root=False)[0], 2)
        self.assertEqual(self.changed(), [])

    def test_units_are_installed_for_this_station_and_never_enabled(self):
        code, _said = self.main("--apply", "--units")
        self.assertEqual((code, len(list(self.units.iterdir()))), (0, 14))
        for path in self.units.glob("*.service"):
            text = path.read_text()
            self.assertNotIn("@@", text)
            self.assertIn(f"{self.host.root}/weather_ingest/venv/bin/python", text)
        self.assertEqual(self.changed(), [["systemctl", "daemon-reload"]])

    def test_an_installed_unit_is_kept_until_replacement_is_asked_for(self):
        own = self.units / "wx-current-temp.service"
        own.write_text("[Service]\nExecStart=/home/operator/weather-ingest/run\n")
        _code, said = self.main("--apply", "--units")
        self.assertIn("/home/operator", own.read_text())
        self.assertIn("[different] wx-current-temp.service: does not run", said)
        self.main("--apply", "--replace-units")
        self.assertNotIn("/home/operator", own.read_text())
        self.assertIn("/home/operator", (self.units / "wx-current-temp.service.before-iweather").read_text())

    def test_the_data_directory_and_the_station_file(self):
        self.assertEqual(self.main("--apply", "--data-dir", "--station-file")[0], 0)
        self.assertTrue(self.host.data.is_dir())
        self.assertEqual(self.host.station_file.read_text(), "{}\n")
        self.assertEqual(self.host.station_file.stat().st_mode & 0o777, 0o640)
        self.host.station_file.write_text('{"nws": {"contact": "weather@example.org"}}')
        _code, said = self.main("--apply", "--station-file")
        self.assertIn("example.org", self.host.station_file.read_text())
        self.assertNotIn("example.org", said)

    def test_limits_are_this_stations_and_only_for_routine_speech(self):
        self.assertEqual(self.main("--apply", "--limits")[0], 1)
        self.assertEqual(self.main("--apply", "--limits", "--cpu-quota", "150", "--nice", "10")[0], 0)
        limited = sorted(p.parent.name for p in self.units.rglob("*.conf"))
        self.assertEqual(limited, sorted(f"{name}.service.d" for name in tool.SPEECH))
        text = (self.units / "wx-forecast-3day-day.service.d" / tool.LIMITS_DROP_IN).read_text()
        self.assertIn("CPUQuota=150%\nNice=10\n", text)

    def test_a_timer_starts_only_when_everything_it_needs_is_there(self):
        self.assertIn("Not ready", self.main("--apply", "--enable", "alerts")[1])
        self.ready()
        self.assertIn("is not installed (--units)", self.main("--apply", "--enable", "alerts")[1])
        self.main("--apply", "--units")
        code, said = self.main("--apply", "--enable", "alerts,forecast")
        self.assertEqual(code, 1)
        self.assertIn("forecast is not On under Audio Products", said)
        self.assertFalse([c for c in self.changed() if "enable" in c])
        self.assertEqual(self.main("--apply", "--enable", "alerts,temperature")[0], 0)
        self.assertEqual([c for c in self.changed() if "enable" in c],
                         [["systemctl", "enable", "--now", "wx-update-local-data.timer", "wx-current-temp.timer"]])

    def test_an_updater_pointing_elsewhere_is_reported_not_edited(self):
        path, = self.host.updater_files
        path.write_text(json.dumps({"render_values": {"weather_root": "/home/operator/weather-ingest"},
                                    "database": {"name": "S3CRET"}}))
        before = path.read_text()
        _code, said = self.main("--apply", "--units")
        self.assertIn("[different] updater", said)
        self.assertNotIn("S3CRET", said)
        self.assertEqual(path.read_text(), before)

    def test_the_service_account_comes_from_the_installed_application(self):
        self.assertIsNone(tool.service_account(self.units))
        (self.units / "isadoraair-gunicorn.service").write_text("[Service]\nUser=station\n")
        self.assertEqual(tool.service_account(self.units), "station")


WRJE_HOURLY = "[Timer]\nOnCalendar=\nOnCalendar=*-*-* *:00:00\nRandomizedDelaySec=0\nAccuracySec=1s\n"


class StationLocalChoiceTests(ProvisioningBase):
    """Release D: a station's own schedules, limits and overrides are told apart from a unit that runs the wrong thing."""

    def setUp(self):
        super().setUp()
        self.host.music_bed_dir = self.units.parent / "srv" / "carts" / "weather-beds"

    def install(self):
        self.assertEqual(self.main("--apply", "--units")[0], 0)

    def test_a_local_schedule_is_reported_as_a_choice_and_never_replaced(self):
        self.install()
        timer = self.units / "wx-forecast-1day-day.timer"
        timer.write_text(timer.read_text().replace("04,05,07,08,16,17,19,20:00:00", "*:00:00"))
        mine = timer.read_text()
        code, said = self.main("--apply", "--replace-units")
        self.assertEqual(code, 0)
        self.assertEqual(timer.read_text(), mine)
        self.assertFalse((self.units / "wx-forecast-1day-day.timer.before-iweather").exists())
        self.assertIn("[note] wx-forecast-1day-day.timer: a local choice (OnCalendar)", said)
        self.assertIn("Kept as the station's own", said)
        self.assertNotIn("[different]", said)

    def test_local_limits_in_a_unit_are_a_choice_too(self):
        self.install()
        service = self.units / "wx-current-temp.service"
        service.write_text(service.read_text() + "CPUQuota=150%\nNice=10\n")
        _code, said = self.main("--apply", "--replace-units")
        self.assertIn("CPUQuota=150%", service.read_text())
        self.assertIn("a local choice (CPUQuota, Nice)", said)

    def test_a_stale_description_is_cosmetic_and_is_refreshed_on_request(self):
        self.install()
        service = self.units / "wx-current-temp.service"
        service.write_text(service.read_text().replace("Current temperature announcer", "Temperature announcer (2025)"))
        _code, said = self.main()
        self.assertIn("[note] wx-current-temp.service: as shipped except its description", said)
        self.assertNotIn("[different]", said)
        self.main("--apply", "--replace-units")
        self.assertIn("Current temperature announcer", service.read_text())
        self.assertIn("(2025)", (self.units / "wx-current-temp.service.before-iweather").read_text())

    def test_a_wrong_path_is_still_wrong_and_still_replaced_on_request(self):
        self.install()
        service = self.units / "wx-forecast-3day-day.service"
        service.write_text(service.read_text().replace(str(self.host.weather_root), "/home/dustin/weather-ingest"))
        _code, said = self.main()
        self.assertIn(f"[different] wx-forecast-3day-day.service: does not run {self.host.weather_root}", said)
        self.main("--apply", "--replace-units")
        self.assertIn(str(self.host.weather_root), service.read_text())

    def test_an_override_file_is_reported_and_never_touched_but_a_wrong_exec_in_one_is_wrong(self):
        self.install()
        drop = self.units / "wx-forecast-1day-day.timer.d"
        drop.mkdir()
        (drop / "10-hourly.conf").write_text(WRJE_HOURLY)
        service_drop = self.units / "wx-forecast-1day-day.service.d"
        service_drop.mkdir()
        (service_drop / "90-old.conf").write_text("[Service]\nExecStart=\nExecStart=/home/dustin/weather-ingest/run\n")
        before = (drop / "10-hourly.conf").read_text()
        _code, said = self.main("--apply", "--units", "--replace-units")
        self.assertEqual((drop / "10-hourly.conf").read_text(), before)
        self.assertIn("[note] wx-forecast-1day-day.timer overrides: local settings in 10-hourly.conf (", said)
        self.assertIn("OnCalendar=*-*-* *:00:00", said)
        self.assertIn("[different] wx-forecast-1day-day.service overrides", said)
        self.assertIn("runs something outside", said)
        self.assertTrue((service_drop / "90-old.conf").exists())                # reported, never edited

    def test_wrje_hourly_arrangement_one_day_named_timer_per_forecast_is_enabled_alone(self):
        self.ready()
        self.install()
        self.host.products = {"temperature": True, "conditions": True, "forecast": True}
        code, said = self.main("--apply", "--enable", "alerts,conditions-day,forecast-day")
        self.assertEqual(code, 0, said)
        self.assertEqual([c for c in self.changed() if "enable" in c],
                         [["systemctl", "enable", "--now", "wx-update-local-data.timer",
                           "wx-forecast-1day-day.timer", "wx-forecast-3day-day.timer"]])
        self.assertFalse(any("night" in " ".join(c) for c in self.changed()))
        self.assertIn("--voice auto", (self.units / "wx-forecast-1day-day.service").read_text())

    def test_music_bed_folder_is_optional_created_on_request_inside_the_cart_folder_and_left_alone_after(self):
        _code, said = self.main()
        self.assertIn("[note] music bed folder:", said)
        code, said = self.main("--apply", "--music-bed-dir")
        self.assertEqual(code, 1)
        self.assertIn("does not exist", said)                                   # the cart folder is not made here
        self.host.music_bed_dir.parent.mkdir(parents=True)
        (self.host.music_bed_dir.parent).rename(self.host.music_bed_dir.parent.parent / "carts")
        self.host.music_bed_dir = self.host.music_bed_dir.parent.parent / "carts" / "weather-beds"
        self.assertEqual(self.main("--apply", "--music-bed-dir")[0], 0)
        self.assertTrue(self.host.music_bed_dir.is_dir())
        self.assertIn("[ok] music bed folder", self.main()[1])
        (self.host.music_bed_dir / "bed.flac").write_text("x")
        self.assertIn("already there", self.main("--apply", "--music-bed-dir")[1])
        self.assertTrue((self.host.music_bed_dir / "bed.flac").exists())

    def test_a_station_without_a_weather_gateway_needs_nothing_it_does_not_have(self):
        self.ready()
        self.install()
        code, said = self.main("--apply", "--enable", "alerts,conditions-day")
        self.assertEqual(code, 0, said)
        self.assertNotIn("gateway", said.lower())
