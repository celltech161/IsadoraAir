"""docs/iweather_release_d/WRJE_UPDATER_WEATHER_ROOT.md, checked against the repository's Phase D architecture.

The procedure is never run against a station.  Its three scripts are taken out of the document itself and run here
against disposable files with a stand-in ``systemctl`` and a stand-in ``updaterctl``; its claims about the supervisor,
the slots, the state file, PING and the worker's own configuration loader are compared with the shipped source."""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs/iweather_release_d/WRJE_UPDATER_WEATHER_ROOT.md"
OLD, NEW = "/home/dustin/weather-ingest", "/opt/isadoraair/weather_ingest"


def script(name):
    """The heredoc body that follows ``<!-- script: name -->`` in the document."""
    text = DOC.read_text()
    block = text.split(f"<!-- script: {name} -->", 1)[1].split("```", 2)[1]
    return re.search(r"<<'PY'\n(.*?)\nPY\n", block, re.S).group(1)


class DocumentFactsTests(TestCase):
    def test_it_uses_the_phase_d_supervisor_not_the_legacy_updater(self):
        text = DOC.read_text()
        self.assertIn("systemctl restart updater-bootstrapd.service", text)
        self.assertNotIn("systemctl restart isadoraair-updater.service", text)
        self.assertNotIn('sys.path.insert(0, "/usr/local/libexec/isadoraair-updater")', text)
        self.assertNotIn("from isadoraair_updater.config import load_config\nconfig = load_config(Path(\"/etc", text)
        unit = (ROOT / "deploy/updater-bootstrapd.service").read_text()
        for flag in ("--config", "--worker-config", "--application-root"):
            self.assertIn(flag, unit)
        self.assertIn("masked", text)

    def test_the_slot_state_and_ping_facts_it_relies_on_exist_in_the_shipped_runtime(self):
        bootstrap = (ROOT / "deploy/updater_bootstrap/isadoraair_updater_bootstrap/config.py").read_text()
        self.assertTrue(all(f'"{field}"' in bootstrap for field in ("slots_root", "runtime_state_path")))
        slots = (ROOT / "deploy/updater_bootstrap/isadoraair_updater_bootstrap/slots.py").read_text()
        self.assertIn('A = "A"', slots)
        self.assertIn('B = "B"', slots)
        state = (ROOT / "deploy/updater_bootstrap/isadoraair_updater_bootstrap/state.py").read_text()
        for key in ("active_slot", "active_generation", "active_descriptor_sha256", "activation"):
            self.assertIn(f'"{key}"', state)
        daemon = (ROOT / "deploy/updater_runtime/isadoraair_updater/daemon.py").read_text()
        for key in ("protected_runtime_valid", "config_valid", "trusted_repository_ready", "update_execution_enabled",
                    "maintenance_busy", "runtime_version"):
            self.assertIn(f'"{key}"', daemon)
        jobs = (ROOT / "deploy/updater_runtime/isadoraair_updater/jobs.py").read_text()
        self.assertIn('TERMINAL_STATES = frozenset({"succeeded", "failed", "manual_intervention_required"})', jobs)
        self.assertTrue((ROOT / "deploy/updater_runtime/updaterctl.py").is_file())
        supervisor = (ROOT / "deploy/updater_bootstrap/isadoraair_updater_bootstrap/supervisor_daemon.py").read_text()
        self.assertIn("config_path=self.worker_config_path", supervisor)             # the worker is started with the file
        self.assertIn("launched active worker", supervisor)

    def test_every_script_in_the_document_compiles_and_the_validator_uses_the_active_slots_loader(self):
        for name in ("inspect", "edit", "validate"):
            compile(script(name), name, "exec")
        validator = script("validate")
        self.assertIn('sys.path.insert(0, before["slot_path"])', validator)
        self.assertIn("from isadoraair_updater.config import load_config", validator)
        self.assertNotIn("/usr/local/libexec", validator)

    def test_the_documents_stated_generation_is_the_shipped_one(self):
        descriptor = json.loads((ROOT / "deploy/updater_runtime/protected-runtime-descriptor.json").read_text())
        self.assertIn(f"generation {descriptor['generation']}", DOC.read_text())

    def test_the_edited_station_file_is_accepted_by_the_runtimes_own_loader(self):
        sys.path.insert(0, str(ROOT / "deploy/updater_runtime"))
        try:
            from isadoraair_updater.config import load_config
            data = json.loads((ROOT / "deploy/updater-station.example.json").read_text())
            data["render_values"]["weather_root"] = NEW
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp, "station.json")
                path.write_text(json.dumps(data))
                config = load_config(path, enforce_protection=False)
            self.assertEqual(str(config.render_values["weather_root"]), NEW)
        finally:
            sys.path.remove(str(ROOT / "deploy/updater_runtime"))
            for name in [n for n in sys.modules if n == "isadoraair_updater" or n.startswith("isadoraair_updater.")]:
                del sys.modules[name]


class EditScriptTests(TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wx-root-edit-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "station.json"

    def write(self, text, mode=0o600):
        self.path.write_text(text)
        os.chmod(self.path, mode)

    def run_edit(self, new=NEW):
        return subprocess.run([sys.executable, "-I", "-B", "-", str(self.path), new], input=script("edit"),
                              text=True, capture_output=True)

    def test_only_the_one_value_changes_and_the_bytes_formatting_and_mode_stay(self):
        original = ('{\n  "schema_version": 1,\n  "render_values": {"isa_user": "isadoraair",\n'
                    f'      "weather_root": "{OLD}", "isa_root": "/opt/isadoraair"}},\n'
                    '  "database": {"name": "x", "pgpass_file": "/home/x/.pgpass"}\n}\n')
        self.write(original, 0o600)
        done = self.run_edit()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.path.read_text(), original.replace(OLD, NEW))
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertNotIn("pgpass", done.stdout)
        self.assertEqual(done.stdout.strip(), f"weather_root: {OLD} -> {NEW}")
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["station.json"])          # no temporary left behind

    def test_it_does_nothing_when_already_correct_or_when_the_key_is_not_unambiguous(self):
        self.write(f'{{"render_values": {{"weather_root": "{NEW}"}}}}\n')
        before = self.path.read_text()
        self.assertIn("already correct", self.run_edit().stderr)
        self.assertEqual(self.path.read_text(), before)
        self.write(f'{{"render_values": {{"weather_root": "{OLD}", "other": {{"weather_root": "{OLD}"}}}}}}\n')
        before = self.path.read_text()
        done = self.run_edit()
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.path.read_text(), before)

    def test_the_example_station_file_round_trips(self):
        text = (ROOT / "deploy/updater-station.example.json").read_text().replace(NEW, OLD)
        self.write(text)
        self.assertEqual(self.run_edit().returncode, 0)
        self.assertEqual(self.path.read_text(), text.replace(OLD, NEW))


class InspectorTests(TestCase):
    """The inspector with a stand-in ``systemctl`` and a stand-in ``updaterctl``."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wx-root-inspect-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        t = self.tmp
        (t / "slots/B").mkdir(parents=True)
        (t / "jobs").mkdir()
        station = json.loads((ROOT / "deploy/updater-station.example.json").read_text())
        station["render_values"]["weather_root"] = OLD
        station["jobs_root"] = str(t / "jobs")
        (t / "station.json").write_text(json.dumps(station))
        os.chmod(t / "station.json", 0o600)
        (t / "bootstrap.json").write_text(json.dumps({"slots_root": str(t / "slots"),
                                                      "runtime_state_path": str(t / "runtime-state.json")}))
        self.state = {"schema_version": 1, "active_slot": "B", "active_generation": 16,
                      "active_descriptor_sha256": "a" * 64, "previous_slot": "A", "previous_generation": 15,
                      "previous_descriptor_sha256": "b" * 64, "activation": None}
        self.ping = {"ok": True, "protocol_version": 4, "protected_runtime_valid": True, "config_valid": True,
                     "trusted_repository_ready": True, "update_execution_enabled": False, "maintenance_busy": False,
                     "runtime_version": 13}
        self.save()
        (t / "bin").mkdir()
        fake = t / "bin/systemctl"
        fake.write_text(f"""#!/bin/sh
case "$1" in
  show) echo "{{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 -I -B /x/updater_bootstrapd.py --config {t}/bootstrap.json --application-root /opt/isadoraair --worker-config {t}/station.json ; ignore_errors=no }}" ;;
  is-active) case "$2" in updater-bootstrapd.service) echo active;; *) echo inactive;; esac ;;
  is-enabled) case "$2" in updater-bootstrapd.service) echo enabled;; *) echo masked;; esac ;;
esac
""")
        fake.chmod(0o755)

    def save(self):
        (self.tmp / "runtime-state.json").write_text(json.dumps(self.state))
        (self.tmp / "slots/B/updaterctl.py").write_text(
            "import json, sys\nprint(json.dumps(%r)) if %r else sys.exit(3)\n" % (self.ping, bool(self.ping)))

    def inspect(self, record, *extra):
        script_path = self.tmp / "inspect.py"
        script_path.write_text(script("inspect"))
        env = dict(os.environ, PATH=f"{self.tmp / 'bin'}:{os.environ['PATH']}")
        return subprocess.run([sys.executable, "-I", "-B", str(script_path), str(self.tmp / record), *extra],
                              capture_output=True, text=True, env=env)

    def test_a_quiet_updater_is_ready_and_the_record_holds_no_secret(self):
        done = self.inspect("before.json")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(done.stdout.rstrip().endswith("READY"))
        record = json.loads((self.tmp / "before.json").read_text())
        self.assertEqual((record["active_slot"], record["active_generation"], record["weather_root"]), ("B", 16, OLD))
        self.assertEqual(record["worker_config"], str(self.tmp / "station.json"))
        self.assertEqual(record["slot_path"], str(self.tmp / "slots/B"))
        self.assertEqual(stat.S_IMODE(os.stat(self.tmp / "before.json").st_mode), 0o600)
        everything = done.stdout + (self.tmp / "before.json").read_text()
        for secret in ("pgpass", "database", "password"):
            self.assertNotIn(secret, everything)

    def test_each_unsafe_state_blocks(self):
        cases = {
            "activation": lambda: self.state.update(activation={"phase": "x"}),
            "ping": lambda: self.ping.clear(),
            "runtime": lambda: self.ping.update(protected_runtime_valid=False),
            "repository": lambda: self.ping.update(trusted_repository_ready=False),
            "maintenance": lambda: self.ping.update(maintenance_busy=True),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.setUp()
                change()
                self.save()
                done = self.inspect("r.json")
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertIn("NOT READY", done.stdout)
        self.setUp()
        (self.tmp / "jobs/6f9619ff-8b86-d011-b42d-00cf4fc964ff.json").write_text('{"state": "running"}')
        self.assertIn("update job is not finished", self.inspect("r.json").stdout)
        (self.tmp / "jobs/6f9619ff-8b86-d011-b42d-00cf4fc964ff.json").write_text('{"state": "succeeded"}')
        self.assertEqual(self.inspect("r.json").returncode, 0)

    def test_the_comparison_after_the_change_notices_any_moved_slot_or_generation(self):
        self.assertEqual(self.inspect("before.json").returncode, 0)
        text = (self.tmp / "station.json").read_text().replace(OLD, NEW)
        (self.tmp / "station.json").write_text(text)
        same = self.inspect("after.json", "--against", str(self.tmp / "before.json"))
        self.assertEqual(same.returncode, 0, same.stdout)
        self.assertIn(NEW, same.stdout)
        self.state["active_generation"] = 17
        self.save()
        moved = self.inspect("after2.json", "--against", str(self.tmp / "before.json"))
        self.assertEqual(moved.returncode, 1)
        self.assertIn("active_generation changed", moved.stdout)
