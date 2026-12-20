"""The weather jobs as their systemd units run them.

Each unit starts ``weather_ingest/venv/bin/python <script>`` with ``weather_ingest`` as the working directory: a
virtualenv without Django and no PYTHONPATH.  r0167 passed every in-process test and then failed on a station in all
five announcement units, because ``lib/conditions.py`` imported ``isadoraair`` before anything had put the
application root on the path; inside the test runner it was always there already.

So nothing here imports the jobs.  Every run is a new interpreter with an empty environment, from a copy of the
application somewhere else (no station path can stand in), in a virtualenv that holds only what the jobs require.
Django's commands and the speech command are stand-ins; everything between them is the real code.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import venv
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
INGEST = REPO / "weather_ingest"
SCRIPTS = sorted(p.name for p in INGEST.glob("*.py"))
LIBRARIES = sorted(f"lib/{p.name}" for p in (INGEST / "lib").glob("*.py"))
#: requirements.txt, with what it pulls in.
REQUIRED_PACKAGES = ("requests", "urllib3", "certifi", "charset_normalizer", "chardet", "idna")
HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

MANAGE_STUB = textwrap.dedent('''\
    import json, os, shutil, sys
    from pathlib import Path

    root = Path(os.environ["ISADORAAIR_DIR"]).parent
    command, args = sys.argv[2], sys.argv[3:]
    if command == "dump_weather_config":
        print((root / "weather_config.json").read_text())
    elif command == "dump_amber_alert_config":
        print(json.dumps({"enabled": False, "weather_data_dir": str(root / "data")}))
    elif command == "publish_weather_asset":
        destination = Path(os.environ["LIBRARY_ROOT"]) / args[1] / args[2]
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(args[0], destination)
    else:
        with open(root / "other_commands.log", "a") as log:
            log.write(command + " " + " ".join(args) + "\\n")
''')

SPEECH_STUB = textwrap.dedent('''\
    import sys, wave

    sys.stdin.read()
    with wave.open(sys.argv[sys.argv.index("--output-file") + 1], "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(24000)
        out.writeframes(b"\\x10\\x00" * 24000)
''')


class Station:
    """A copy of the application with its weather virtualenv, data directory and library."""

    def __init__(self, root):
        self.root = root
        self.app, self.data, self.music = root / "app", root / "data", root / "music"
        self.ingest = self.app / "weather_ingest"
        ignore = shutil.ignore_patterns("venv", "tests", "__pycache__")
        shutil.copytree(INGEST, self.ingest, ignore=ignore)
        shutil.copytree(REPO / "isadoraair", self.app / "isadoraair", ignore=ignore)
        for directory in (self.data, self.music, root / "tmp"):
            directory.mkdir()

        (root / "manage_stub.py").write_text(MANAGE_STUB)
        django_python = self.app / "venv" / "bin" / "python"
        django_python.parent.mkdir(parents=True)
        django_python.write_text(f'#!/bin/sh\nexec "{sys.executable}" -E "{root / "manage_stub.py"}" "$@"\n')
        django_python.chmod(0o755)
        speech = root / "isadoraair-tts"
        speech.write_text(f"#!{sys.executable}\n{SPEECH_STUB}")
        speech.chmod(0o755)
        # The two things a copy cannot use as they are: the installed speech command, and the jobs' fixed /tmp names.
        for path in self.ingest.rglob("*.py"):
            source = path.read_text()
            changed = source.replace('"/tmp/', f'"{root}/tmp/').replace(      # first: the new paths are under /tmp
                '"/usr/local/bin/isadoraair-tts"', f'"{speech}"')
            if changed != source:
                path.write_text(changed)

        self.environment = root / "weather-venv"
        venv.EnvBuilder(with_pip=False, symlinks=True).create(self.environment)
        self.python = self.environment / "bin" / "python"
        packages = next(self.environment.glob("lib/python*/site-packages"))
        for name in REQUIRED_PACKAGES:
            spec = importlib.util.find_spec(name)
            if spec is not None:
                (packages / name).symlink_to(Path(spec.origin).parent)

        (root / "weather_config.json").write_text(json.dumps({
            "weather_data_dir": str(self.data), "station_lat": 39.13, "station_lon": -97.70,
            "sun_alt_threshold_deg": 3.0, "station_timezone": "America/Chicago", "nws_alert_zone": "KSC143",
            "nws_forecast_office": "TOP", "nws_forecast_grid_x": 10, "nws_forecast_grid_y": 53,
            "nws_cloud_stations": ["KCNK"], "voice_schedule": [["day", 0, 23]],
            "voice_personas": {"day": {"logical_voice": "Standalone", "display_name": "Sam",
                                       "full_name": "Sam Sample", "signoff": "I'm Sam Sample."}},
            "products": {"temperature": True, "conditions": True, "forecast": True},
            "alert_sound_enabled": True, "alert_sound_cart_id": 1, "alert_sound_interval_seconds": 600,
        }))
        (self.data / "wx_forecast_cache.json").write_text(json.dumps([
            {"name": "Today", "detailedForecast": "Sunny, with a high near 41."},
            {"name": "Tonight", "detailedForecast": "Mostly clear, with a low around 22."},
        ]))

    def env(self):
        """What a unit gives its job and no more.  NWS and IPAWS are unreachable."""
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root),
                "ISADORAAIR_DIR": str(self.app), "LIBRARY_ROOT": str(self.music),
                "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9"}

    def run(self, *arguments):
        return subprocess.run([str(self.python), *arguments], cwd=str(self.ingest), env=self.env(),
                              capture_output=True, text=True, timeout=120)

    def job(self, script, *arguments):
        return self.run(str(self.ingest / script), *arguments)


class StandaloneHarness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix="isadoraair-standalone-")
        cls.addClassCleanup(temporary.cleanup)
        cls.station = Station(Path(temporary.name).resolve())

    def assertImported(self, done):
        self.assertNotRegex(done.stderr, "ModuleNotFoundError|ImportError", done.stderr[-2000:])


class ImportTests(StandaloneHarness):
    def test_the_environment_could_not_hide_the_failure(self):
        for module in ("django", "isadoraair"):
            done = self.station.run("-c", f"import {module}")
            self.assertIn("ModuleNotFoundError", done.stderr, module)

    def test_every_script_and_library_loads_first_and_alone(self):
        """``python script.py`` puts the script's directory at the head of the path; the probe does the same and
        stops short of main()."""
        probe = ("import runpy, sys; sys.path[0] = sys.argv[1]; "
                 "runpy.run_path(sys.argv[2], run_name='probe')")
        for name in SCRIPTS + LIBRARIES:
            with self.subTest(name):
                path = self.station.ingest / name
                done = self.station.run("-c", probe, str(path.parent), str(path))
                self.assertEqual(done.returncode, 0, done.stderr[-2000:])


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is not available")
class UnitInvocationTests(StandaloneHarness):
    """The command lines of the installed units, and the one the admin's Regenerate buttons start."""

    def published(self, category, filename):
        return self.station.music / category / filename

    def assertPublished(self, done, category, filename):
        self.assertImported(done)
        self.assertEqual(done.returncode, 0, (done.stdout + done.stderr)[-3000:])
        self.assertTrue(self.published(category, filename).is_file(), (done.stdout + done.stderr)[-3000:])

    def test_current_temperature(self):
        self.assertPublished(self.station.job("current_temp.py", "--voice", "auto"), "WxTemp", "current_temp.flac")

    def test_short_and_three_day_forecasts(self):
        for mode, category, filename in (("1day", "WxObs", "current_obs.flac"),
                                         ("3day", "WxForecast", "forecast.flac")):
            with self.subTest(mode):
                self.assertPublished(self.station.job("wx_forecast.py", "--mode", mode, "--voice", "auto"),
                                     category, filename)

    def test_manual_regeneration(self):
        for mode in ("1day", "3day"):
            with self.subTest(mode):
                done = self.station.job("wx_forecast.py", "--mode", mode, "--voice", "auto", "--manual", "job-1")
                self.assertImported(done)
                record = json.loads((self.station.data / "regeneration" / f"{mode}.json").read_text())
                self.assertEqual((record["job"], record["state"]), ("job-1", "done"), record)

    def test_the_pollers_and_the_beep(self):
        for script in ("update_local_wx_data.py", "amber_poll.py", "wx_alert_beep.py"):
            with self.subTest(script):
                done = self.station.job(script)
                self.assertImported(done)                  # their children's output is part of this one
                self.assertEqual(done.returncode, 0, (done.stdout + done.stderr)[-3000:])


if __name__ == "__main__":
    unittest.main()
