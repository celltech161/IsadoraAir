"""2.1-A: the Legacy Aircheck recorder is retired; its history is preserved.

Retired surfaces are absent, the historical models/rows survive read-only, no
migration is produced, the independent recorder's contract is untouched, and the
read-only provenance export works on
synthetic trees only -- nothing here reads a station path.
"""
import hashlib
import importlib.util
import json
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
        # Retirement added none; the later ones extend the independent recorder's settings
        # (2.1-B Release B) add scheduled recording's own tables, and (r0163) the web-side issue acknowledgments.
        self.assertEqual(migrations[4:], ["0005_manualaircheckconfig_max_duration_minutes.py",
                                          "0006_scheduled_recording.py",
                                          "0007_manualrecordingissueacknowledgement.py"])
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
