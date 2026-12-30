"""r0155: station pipeline rates are 44.1 and 48 kHz; a stored retired rate is kept.

Drives the real Admin change view, as the 1.20 safeguard tests do, so the
rendered selection, form validation, restart request and audit all come from
the code an operator uses.
"""
import re
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from aircheck.manual import config as aircheck_config
from hardware import rates
from hardware.models import AudioPipeline, DuckingConfig, RemoteDJAudioInput
from library.tests.engine_restart_state_support import EngineStateFile
from monitoring.models import SystemEvent
from updatecenter.management.commands import updatecenter_probe as probe

RETIRED = (32000, 88200, 96000)
BEFORE = ("hardware", "0012_audiopipeline_audio_gap_diagnostics_enabled")
AFTER = ("hardware", "0013_audiopipeline_supported_sample_rates")


class SupportedRatesTests(SimpleTestCase):
    def test_choices_and_default(self):
        field = AudioPipeline._meta.get_field("sample_rate")
        self.assertEqual(rates.SUPPORTED_SAMPLE_RATES, (44100, 48000))
        self.assertEqual([value for value, _ in field.choices], [44100, 48000])
        self.assertEqual((field.default, rates.DEFAULT_SAMPLE_RATE), (48000, 48000))
        self.assertIn("44.1 kHz and 48 kHz", field.help_text)
        for component in ("engine", "streaming encoders", "Aircheck recorder", "external audio processors"):
            self.assertIn(component, field.help_text)

    def test_aircheck_native_rates_match_the_pipeline(self):
        self.assertEqual(tuple(aircheck_config.RATES), rates.SUPPORTED_SAMPLE_RATES)

    def test_labels_for_any_stored_rate(self):
        self.assertEqual([rates.label(r) for r in (32000, 44100, 48000, 88200, 96000)],
                         ["32 kHz", "44.1 kHz", "48 kHz", "88.2 kHz", "96 kHz"])

    def test_source_media_rates_are_not_restricted(self):
        # Only the station pipeline is narrowed; import admission keeps its range.
        from production import policy
        self.assertEqual((policy.PLATFORM_MIN_SAMPLE_RATE, policy.PLATFORM_MAX_SAMPLE_RATE), (8000, 192000))

    def test_migration_is_choices_only_and_classified_additive(self):
        loader = MigrationLoader(None, ignore_no_migrations=True)
        migration = loader.disk_migrations[AFTER]
        self.assertEqual(migration.dependencies, [BEFORE])
        (operation,) = migration.operations
        self.assertEqual((type(operation).__name__, operation.name), ("AlterField", "sample_rate"))
        self.assertEqual(operation.field.default, 48000)
        self.assertEqual(operation.field.choices, rates.SAMPLE_RATE_CHOICES)
        self.assertEqual(operation.field.help_text, rates.SAMPLE_RATE_HELP)
        ref = f"{AFTER[0]}.{AFTER[1]}"
        (plan,) = probe._serialize_exact_plan(loader, [ref])
        self.assertEqual([(op["operation"], op["classification"]) for op in plan["operations"]],
                         [("AlterField", "additive")])
        self.assertEqual(probe.extract_manual_operations([plan]), [])


class MigrationCompatibilityTests(TransactionTestCase):
    """Every stored rate, retired ones included, survives 0013 unchanged. No SQL is emitted."""

    serialized_rollback = True

    def test_no_sql_and_every_stored_rate_is_preserved(self):
        executor = MigrationExecutor(connection)
        try:
            executor.migrate([BEFORE])
            executor.loader.build_graph()
            old = executor.loader.project_state(BEFORE).apps.get_model("hardware", "AudioPipeline")
            migration = executor.loader.get_migration(*AFTER)
            state = executor.loader.project_state(BEFORE)
            with connection.schema_editor(collect_sql=True) as editor:
                migration.apply(state, editor)
            self.assertEqual([sql for sql in editor.collected_sql if not sql.startswith("--")], [])
            for rate in (32000, 44100, 48000, 88200, 96000):
                with self.subTest(rate=rate):
                    executor = MigrationExecutor(connection)
                    executor.migrate([BEFORE])
                    old.objects.update_or_create(pk=1, defaults={"sample_rate": rate})
                    MigrationExecutor(connection).migrate([AFTER])
                    self.assertEqual(AudioPipeline.objects.values_list("sample_rate", flat=True).get(pk=1), rate)
        finally:
            MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def test_a_fresh_database_gets_48_khz(self):
        AudioPipeline.objects.all().delete()
        self.assertEqual(AudioPipeline.load().sample_rate, 48000)


@override_settings(SECURE_SSL_REDIRECT=False)
class AdminSampleRateTests(TestCase):
    def setUp(self):
        EngineStateFile(self).write()
        self.pipeline = AudioPipeline.load()
        DuckingConfig.load()
        RemoteDJAudioInput.load()
        self.superuser = User.objects.create_superuser("rate-root", password="x")
        self.client = Client()
        self.client.force_login(self.superuser)
        patcher = patch("hardware.admin.UpdaterClient")
        self.addCleanup(patcher.stop)
        self.restart = patcher.start().return_value.restart_operator_service
        self.restart.return_value = {"operation_id": "op-rate", "state": "accepted"}
        self.url = reverse("admin:hardware_audiopipeline_change", args=[self.pipeline.pk])

    def store(self, rate):
        # As an older release left it: written directly, never through this form.
        AudioPipeline.objects.filter(pk=1).update(sample_rate=rate)
        self.pipeline.refresh_from_db()

    def form_data(self, **overrides):
        ducking = DuckingConfig.load()
        data = {"sample_rate": self.pipeline.sample_rate, "program_gain_db": self.pipeline.program_gain_db,
                "vu_meter_min_db": self.pipeline.vu_meter_min_db,
                "audio_gap_history_minutes": self.pipeline.audio_gap_history_minutes,
                "audio_gap_memory_limit_mb": self.pipeline.audio_gap_memory_limit_mb,
                "audio_gap_capture_storage_mb": self.pipeline.audio_gap_capture_storage_mb,
                "ducking_enabled": "on" if ducking.enabled else "", "duck_level_db": ducking.duck_level_db,
                "ptt_auto_manual_enabled": "on" if ducking.ptt_auto_manual_enabled else "",
                "remote_dj_gain_db": RemoteDJAudioInput.load().gain_db, "_save": "Save"}
        data.update(overrides)
        return data

    def post(self, **overrides):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.url, self.form_data(**overrides))

    def stored(self):
        return AudioPipeline.objects.get(pk=1).sample_rate

    def selected(self, response):
        html = response.content.decode()
        select = re.search(r'<select name="sample_rate"[^>]*>(.*?)</select>', html, re.S).group(1)
        options = re.findall(r'<option value="(\d+)"( selected)?>([^<]*)</option>', select)
        return [(int(value), label) for value, chosen, label in options if chosen], [int(v) for v, _, _ in options]

    def rate_changes(self):
        return [event.detail["changes"]["sample_rate"] for event in SystemEvent.objects.order_by("pk")
                if event.detail.get("event_type") == "configuration_change"
                and "sample_rate" in event.detail.get("changes", {})]

    # ------------------------------------------------------------ supported rows
    def test_supported_rows_render_and_save_as_before(self):
        for rate, other in ((44100, 48000), (48000, 44100)):
            with self.subTest(rate=rate):
                self.store(rate)
                selected, offered = self.selected(self.client.get(self.url))
                self.assertEqual((selected, offered), ([(rate, rates.label(rate))], [44100, 48000]))
                self.assertEqual(self.post(duck_level_db=-9.0).status_code, 302)
                self.assertEqual((self.stored(), self.restart.call_count), (rate, 0))
                self.assertEqual(self.post(sample_rate=other).status_code, 302)
                self.assertEqual((self.stored(), self.restart.call_count), (other, 1))
                self.restart.reset_mock()

    def test_retired_or_malformed_values_are_refused_on_a_supported_row(self):
        self.store(48000)
        for value in (32000, 88200, 96000, 0, "text"):
            with self.subTest(value=value):
                response = self.post(sample_rate=value)
                self.assertEqual(response.status_code, 200)
                self.assertIn("Select a valid choice", response.content.decode())
                self.assertEqual((self.stored(), self.restart.call_count), (48000, 0))

    # ------------------------------------------------------------ legacy rows
    def test_a_retired_rate_is_shown_as_it_is_with_a_warning(self):
        for rate in RETIRED:
            with self.subTest(rate=rate):
                self.store(rate)
                response = self.client.get(self.url)
                selected, offered = self.selected(response)
                self.assertEqual(offered, [rate, 44100, 48000])
                self.assertEqual(len(selected), 1)
                self.assertEqual(selected[0][0], rate)
                self.assertIn("unsupported", selected[0][1])
                page = response.content.decode()
                self.assertIn(f"configured for {rates.label(rate)}, which IsadoraAir no longer supports", page)
                self.assertEqual(self.stored(), rate)

    def test_an_unrelated_save_keeps_the_retired_rate_and_does_not_restart(self):
        for rate in RETIRED:
            with self.subTest(rate=rate):
                self.store(rate)
                response = self.post(duck_level_db=-7.5, program_gain_db=self.pipeline.program_gain_db)
                self.assertEqual(response.status_code, 302, response.content[:2000])
                self.assertEqual(self.stored(), rate)
                self.assertEqual(DuckingConfig.load().duck_level_db, -7.5)
                self.assertEqual(self.restart.call_count, 0)
                self.assertEqual(self.rate_changes(), [])

    def test_selecting_a_supported_rate_is_the_explicit_transition(self):
        for rate, target in ((32000, 44100), (96000, 48000)):
            with self.subTest(rate=rate):
                SystemEvent.objects.all().delete()
                self.store(rate)
                self.assertEqual(self.post(sample_rate=target).status_code, 302)
                self.assertEqual((self.stored(), self.restart.call_count), (target, 1))
                self.assertEqual(self.rate_changes(), [{"old": rate, "new": target}])
                # Once supported, the retired rate is no longer offered.
                self.assertNotIn(rate, self.selected(self.client.get(self.url))[1])
                self.restart.reset_mock()

    def test_a_different_retired_rate_cannot_be_chosen(self):
        self.store(96000)
        for value in (32000, 88200):
            with self.subTest(value=value):
                response = self.post(sample_rate=value)
                self.assertEqual(response.status_code, 200)
                self.assertIn("Select a valid choice", response.content.decode())
                self.assertEqual((self.stored(), self.restart.call_count), (96000, 0))
                self.assertIn("which IsadoraAir no longer supports", response.content.decode())

    def test_the_restart_safeguard_still_applies_to_the_transition(self):
        self.store(88200)
        with patch("hardware.admin.engine_restart_safety.admit_engine_restart") as admit:
            admit.return_value.allowed = False
            admit.return_value.message = "Refused by the fixture safeguard"
            response = self.post(sample_rate=48000)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Refused by the fixture safeguard", response.content.decode())
        self.assertEqual((self.stored(), self.restart.call_count), (88200, 0))
