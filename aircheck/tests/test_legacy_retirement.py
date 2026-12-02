"""2.1-A: the Legacy Aircheck recorder is retired; its history is preserved.

Retired surfaces are absent, the historical models/rows survive read-only, no
migration is produced, the independent recorder's contract is untouched, and the
operator tooling (provenance export, Session-37 preservation script) works on
synthetic trees only -- nothing here reads a station path.
"""
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import tempfile
from io import StringIO
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings, SimpleTestCase, TestCase
from django.urls import NoReverseMatch, reverse

from aircheck.models import AircheckConfig, AircheckSession
from library.models import Artist, Track

BASE = Path(settings.BASE_DIR)


class RetiredSurfaceTests(SimpleTestCase):
    def test_legacy_modules_and_commands_are_gone(self):
        for name in ("aircheck.services", "aircheck.services.recorder", "aircheck.services.recovery", "aircheck.views"):
            with self.subTest(module=name):
                try:
                    spec = importlib.util.find_spec(name)
                except ModuleNotFoundError:  # parent package is gone too
                    spec = None
                self.assertIsNone(spec)
        for command in ("maintain_aircheck_buffer", "maintain_aircheck_recovery"):
            with self.subTest(command=command), self.assertRaises(CommandError):
                call_command(command)

    def test_legacy_url_names_do_not_reverse(self):
        for name in ("api-status", "api-start", "api-stop"):
            with self.subTest(name=name), self.assertRaises(NoReverseMatch):
                reverse(f"aircheck:{name}")
        # The independent recorder's contract is unchanged.
        self.assertEqual(reverse("aircheck:manual-status"), "/api/aircheck/manual/status/")
        self.assertEqual(reverse("aircheck:manual-command"), "/api/aircheck/manual/command/")

    def test_monitoring_template_has_no_legacy_card_controls_or_polling(self):
        text = (BASE / "monitoring/templates/monitoring/dashboard.html").read_text()
        for retired in ("aircheckCard", "toggleAircheck", "aircheckBtn", "aircheckPill", "aircheckBufferBar",
                        "aircheck:api-", "api/aircheck/status", "Legacy Aircheck", "bufferGuardStatus",
                        "recoveryPressureLine", "maintain_aircheck"):
            with self.subTest(retired=retired):
                self.assertNotIn(retired, text)
        for kept in ("manualAircheckMonitor", "manual-aircheck-status", "aircheck/manual_monitor.js",
                     "pollManualAircheckMonitor"):
            with self.subTest(kept=kept):
                self.assertIn(kept, text)

    def test_no_remaining_source_references_the_retired_symbols(self):
        pattern = re.compile(
            r"aircheck\.services|aircheck\.views|maintain_aircheck_(?:buffer|recovery)|AIRCHECK_TELNET|"
            r"AIRCHECK_CURRENT_PATH|host_aircheck|_aircheck_block|_telnet_server_block|api_aircheck_")
        offenders = []
        for path in subprocess.run(["git", "-C", str(BASE), "ls-files", "-z"], capture_output=True,
                                   check=True).stdout.decode().split("\0"):
            if not path or path.startswith(("docs/releases/", "deploy/releases/")) or "/migrations/" in path:
                continue
            if path in {"aircheck/tests/test_legacy_retirement.py", "encoders/tests/test_legacy_retirement.py",
                        "encoders/tests/test_encoder_manager.py",
                        "encoders/tests/test_legacy_writer.py", "encoders/services/legacy_writer.py",
                        "docs/LEGACY_AIRCHECK_RETIREMENT.md",
                        "encoders/management/commands/check_encoder_retirement_readiness.py",
                        "encoders/services/legacy_guard.py", "monitoring/services/run_check.py"} or path.startswith("updatecenter/tests/test_r0"):
                continue  # these assert the symbols' absence or pin historical releases
            try:
                content = (BASE / path).read_text()
            except (UnicodeDecodeError, OSError):
                continue
            if pattern.search(content):
                offenders.append(path)
        self.assertEqual(offenders, [])


class HistoricalDataTests(TestCase):
    def test_models_keep_their_exact_schema_so_no_migration_is_produced(self):
        out = StringIO()
        call_command("makemigrations", "aircheck", "--check", "--dry-run", stdout=out)
        migrations = sorted(p.name for p in (BASE / "aircheck/migrations").glob("0*.py"))
        self.assertEqual(len(migrations), 4)
        self.assertEqual(migrations[0], "0001_initial.py")

    def test_historical_rows_are_preserved_and_readable(self):
        config = AircheckConfig.objects.create(pk=1, audio_format="he_aac", bitrate="64k", output_directory="/x/Aircheck")
        session = AircheckSession.objects.create(
            filename="/x/Aircheck/aircheck-20261124-203605.m4a", audio_format="he_aac", bitrate="64k",
            source_device="airtap", still_running=False, size_bytes=784939)
        self.assertEqual(str(config), "Aircheck Configuration")
        self.assertTrue(str(session).startswith("Legacy Aircheck "))
        for retired in ("load", "effective_bitrate", "file_extension"):
            self.assertFalse(hasattr(AircheckConfig, retired), retired)
        self.assertEqual(AircheckSession.objects.get(pk=session.pk).size_bytes, 784939)


@override_settings(SECURE_SSL_REDIRECT=False)
class ReadOnlyAdminTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("retire_admin", "a@example.invalid", "pw")
        self.client.force_login(self.admin)
        self.config = AircheckConfig.objects.create(pk=1)
        self.session = AircheckSession.objects.create(
            filename="/x/Aircheck/aircheck-20261124-203605.m4a", audio_format="he_aac", source_device="airtap",
            still_running=False)

    def test_historical_models_are_view_only_even_for_a_superuser(self):
        cases = (("aircheckconfig", self.config.pk), ("aircheckSession".lower(), self.session.pk))
        for model, pk in cases:
            with self.subTest(model=model):
                self.assertEqual(self.client.get(reverse(f"admin:aircheck_{model}_changelist")).status_code, 200)
                self.assertEqual(self.client.get(reverse(f"admin:aircheck_{model}_change", args=[pk])).status_code, 200)
                self.assertEqual(self.client.get(reverse(f"admin:aircheck_{model}_add")).status_code, 403)
                self.assertEqual(self.client.post(reverse(f"admin:aircheck_{model}_delete", args=[pk]),
                                                  {"post": "yes"}).status_code, 403)
                self.assertEqual(self.client.post(reverse(f"admin:aircheck_{model}_change", args=[pk]),
                                                  {"audio_format": "mp3", "bitrate": "1k"}).status_code, 403)
        self.config.refresh_from_db()
        self.assertEqual(self.config.audio_format, "he_aac")
        self.assertTrue(AircheckSession.objects.filter(pk=self.session.pk).exists())


class ProvenanceExportTests(TestCase):
    def test_export_is_read_only_and_describes_only_legacy_recordings(self):
        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp) / "Aircheck"
            library.mkdir()
            legacy = library / "aircheck-20261124-203605.m4a"
            manual = library / "manual-aircheck-20261201-155717-d6dfffd2b5b447608fc8eb9a75064e34.m4a"
            legacy.write_bytes(b"legacy-bytes")
            manual.write_bytes(b"manual-bytes")
            AircheckConfig.objects.create(pk=1)
            AircheckSession.objects.create(filename=str(legacy), audio_format="he_aac", source_device="airtap",
                                           still_running=False, size_bytes=12)
            for path in (legacy, manual):
                Track.objects.create(filepath=str(path), filename=path.name, title=path.stem,
                                     artist=Artist.objects.get_or_create(name="Aircheck test artist")[0])
            out = StringIO()
            call_command("export_legacy_aircheck_provenance", "--hash-files", stdout=out)
            document = json.loads(out.getvalue())
            self.assertEqual([t["filepath"] for t in document["library_tracks"]], [str(legacy)])
            self.assertEqual(len(document["sessions"]), 1)
            self.assertEqual(len(document["config"]), 1)
            (fact,) = document["files"]
            self.assertEqual(fact["sha256"], hashlib.sha256(b"legacy-bytes").hexdigest())
            self.assertEqual(fact["bytes"], 12)
            self.assertEqual(legacy.read_bytes(), b"legacy-bytes")
        self.assertEqual(AircheckSession.objects.count(), 1)


SCRIPT = BASE / "deploy/preserve_legacy_aircheck_evidence.sh"
SEGMENTS = [f"segment-00000{n}.aac" for n in range(1, 6)]
PARTIAL = ".aircheck-20261124-220236.aircheck-partial-37.m4a"


class PreservationScriptTests(SimpleTestCase):
    """The exact operator procedure, against a synthetic copy of the KOGR layout."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "music" / "Aircheck"
        self.staging = self.source / ".isadoraair-aircheck-staging" / "37"
        self.staging.mkdir(parents=True)
        for index, name in enumerate(SEGMENTS):
            (self.staging / name).write_bytes(bytes([index]) * (1000 + index))
        (self.staging / "segments.ffconcat").write_text("ffconcat version 1.0\n" + "".join(f"file '{n}'\n" for n in SEGMENTS))
        (self.source / PARTIAL).write_bytes(b"partial-m4a" * 100)
        self.final = self.source / "aircheck-20261124-203605.m4a"
        self.final.write_bytes(b"published-legacy")
        self.manual_stage = self.source / ".manual-aircheck-v1"
        self.manual_stage.mkdir()
        (self.manual_stage / "journal").write_bytes(b"independent-recorder-state")
        self.evidence = self.root / "evidence" / "kogr"
        self.record = self.root / "provenance.json"
        self.record.write_text("{}")

    def run_script(self, *extra, execute=True, evidence=None):
        argv = ["bash", str(SCRIPT), "--source-dir", str(self.source), "--evidence-dir", str(evidence or self.evidence),
                "--record", str(self.record), "--inventory", str(self.final), *extra]
        if execute:
            argv.append("--execute")
        return subprocess.run(argv, capture_output=True, text=True)

    def snapshot(self):
        return {str(p.relative_to(self.source)): (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
                for p in sorted(self.source.rglob("*")) if p.is_file()}

    def test_dry_run_prints_the_exact_plan_and_writes_nothing(self):
        before = self.snapshot()
        result = self.run_script(execute=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DRY RUN", result.stdout)
        for name in SEGMENTS + ["segments.ffconcat", f"partial-37.m4a"]:
            self.assertIn(name, result.stdout)
        self.assertFalse(self.evidence.exists())
        self.assertEqual(self.snapshot(), before)

    def test_execute_copies_hashes_verifies_and_leaves_the_source_untouched(self):
        before = self.snapshot()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.snapshot(), before)
        manifest = [line.split("\t") for line in (self.evidence / "MANIFEST.tsv").read_text().splitlines()[1:]]
        self.assertEqual(len(manifest), 8)  # 5 segments + ffconcat + partial + 1 record
        for rel, size, digest, source in manifest:
            copy = self.evidence / rel
            self.assertEqual(copy.stat().st_size, int(size))
            self.assertEqual(hashlib.sha256(copy.read_bytes()).hexdigest(), digest)
            self.assertEqual(oct(copy.stat().st_mode & 0o777), "0o400")
            self.assertEqual(hashlib.sha256(Path(source).read_bytes()).hexdigest(), digest)
        self.assertEqual(oct(self.evidence.stat().st_mode & 0o777), "0o700")
        inventory = (self.evidence / "INVENTORY.tsv").read_text()
        self.assertIn(str(self.final), inventory)
        self.assertIn(hashlib.sha256(b"published-legacy").hexdigest(), inventory)
        self.assertFalse((self.evidence / self.final.name).exists())  # inventory only, never copied
        check = subprocess.run(["sha256sum", "--check", "--strict", "SHA256SUMS"], cwd=self.evidence,
                               capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stdout)

    def test_unexpected_staging_entries_are_reported_and_never_copied_or_touched(self):
        (self.staging / "stray.tmp").write_bytes(b"x")
        before = self.snapshot()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("stray.tmp", result.stderr)
        self.assertFalse((self.evidence / "staging-37" / "stray.tmp").exists())
        self.assertEqual(self.snapshot(), before)

    def test_a_missing_expected_file_refuses_before_writing(self):
        (self.staging / "segment-000003.aac").unlink()
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.evidence.exists())

    def test_refuses_an_evidence_directory_inside_the_library_or_nonempty(self):
        for bad in (self.source / "evidence", self.source, self.source.parent):
            with self.subTest(bad=str(bad)):
                result = self.run_script(evidence=bad)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.source / "evidence").exists())
        self.evidence.mkdir(parents=True)
        (self.evidence / "old").write_text("x")
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.evidence / "old").read_text(), "x")

    def test_refuses_symlinked_sources_and_relative_or_dotdot_paths(self):
        (self.staging / "segment-000002.aac").unlink()
        (self.staging / "segment-000002.aac").symlink_to(self.source / "aircheck-20261124-203605.m4a")
        self.assertNotEqual(self.run_script().returncode, 0)
        (self.staging / "segment-000002.aac").unlink()
        (self.staging / "segment-000002.aac").write_bytes(b"x" * 1001)
        result = subprocess.run(["bash", str(SCRIPT), "--source-dir", "relative/dir", "--evidence-dir",
                                 str(self.evidence)], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        result = subprocess.run(["bash", str(SCRIPT), "--source-dir", str(self.source) + "/../Aircheck",
                                 "--evidence-dir", str(self.evidence)], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)

    def test_script_contains_no_deletion_move_or_glob_over_the_library(self):
        text = SCRIPT.read_text()
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        self.assertIsNone(re.search(r"\brm\b|\bmv\s+[^\n]*\$source|\bfind\b[^\n]*-delete|\s-exec(?:dir)?\b|\bshred\b|\btruncate\b", code))
