"""Exercise the Weather command and guarded publisher with real media and PostgreSQL."""

from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TransactionTestCase, override_settings

from library.management.commands.analyze_tracks import get_waveforms_dir
from library.models import Category, CategoryKind, Track
from library.services import media_publication as mp, waveform_cache
from library.tests.test_media_publication import MP3, make
from weather import provenance
from weather.publication import PublicationError, publish_weather_asset
# Imported with the module, while the runner's isolated settings are in effect: the weather_ingest test package
# checks isolation when first imported, and the tests below override the media and data paths.
from weather_ingest.tests.nws_support import nws_alerts, update_local_wx_data


class PublicationTestCase(TransactionTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.library_root = self.root / "music"
        self.data_dir = self.root / "weather"
        self.library_root.mkdir()
        self.data_dir.mkdir()
        overrides = override_settings(LIBRARY_ROOT=str(self.library_root), WEATHER_DATA_DIR=str(self.data_dir),
                                      WAVEFORMS_DIR=str(self.root / "waveforms"), TRACK_ANALYSIS_BACKEND="legacy")
        overrides.enable()
        self.addCleanup(overrides.disable)
        self.kind, _ = CategoryKind.objects.get_or_create(code="imaging", defaults={"name": "Imaging"})
        self.category = Category.objects.create(code="WxTemp", name="Current Temperature", kind=self.kind)

    def make_candidate(self, name="candidate.mp3", *, tone=440, seconds=3):
        encoding = MP3 if name.endswith(".mp3") else ()
        return make(self.root / name, *encoding, tone=tone, seconds=seconds)

    def assert_trusted(self, result):
        track = result.track
        verdict = waveform_cache.validate(track)
        self.assertTrue(verdict.trusted, verdict.reason)
        self.assertEqual(Path(track.waveform_path), get_waveforms_dir() / f"{track.pk}.json")
        return verdict.payload


class D4PAdoptionTests(PublicationTestCase):
    """Weather media is analyzed with D4-P even on a station whose process-wide setting is legacy."""

    def test_each_weather_category_is_given_d4p_and_gets_a_trusted_stereo_waveform(self):
        from isadoraair import wx_alert_state
        from monitoring.models import SystemEvent

        forecast = Category.objects.create(code="WxFcst", name="Forecast", kind=self.kind)
        alert = Category.objects.create(code=wx_alert_state.CATEGORY_CODE, name="Weather Alert", kind=self.kind)
        for category, filename in ((self.category, "current.flac"), (forecast, "forecast.mp3"),
                                   (alert, wx_alert_state.AUDIO_FILENAME)):
            with self.subTest(category=category.code):
                result = publish_weather_asset(self.make_candidate(f"{category.code}-{filename}"), category.code,
                                               filename)
                category.refresh_from_db()
                self.assertEqual(category.analysis_backend, "d4p")
                payload = self.assert_trusted(result)
                self.assertEqual(payload["schema_version"], 3)
                self.assertEqual(payload["analysis"]["envelope_method"], "stereo_m2_v1")
        events = SystemEvent.objects.filter(category="weather", title__endswith="analysis backend set to D4-P")
        self.assertEqual(events.count(), 3)
        publish_weather_asset(self.make_candidate("again.flac", tone=550), "WxTemp", "current.flac")
        self.assertEqual(events.count(), 3)                         # only a blank override is ever filled in

    def test_an_explicit_operator_choice_is_kept(self):
        Category.objects.filter(pk=self.category.pk).update(analysis_backend="legacy")
        result = publish_weather_asset(self.make_candidate("kept.flac"), "WxTemp", "current.flac")
        self.category.refresh_from_db()
        self.assertEqual(self.category.analysis_backend, "legacy")
        self.assertEqual(self.assert_trusted(result)["schema_version"], 2)


class RoutineRefreshRecoveryTests(PublicationTestCase):
    def test_guarded_failure_retains_audio_reports_once_and_retry_recovers(self):
        from datetime import datetime, timezone
        from monitoring.models import MonitorCheck, NotificationConfig
        from monitoring.services import notify, probes
        from weather.diagnostics import WeatherDiagnosticsSnapshot, _check_routine_alert_refresh

        initial = publish_weather_asset(self.make_candidate("initial.flac"), "WxTemp", "current_temp.flac")
        path = Path(initial.track.filepath)
        old = path.read_bytes()
        argv = ["current_temp.py"]
        lines = ["A Tornado Warning is in effect for Saline County."]
        nws_alerts.record_alert_words(self.data_dir, "current_temp", nws_alerts.HEADLINES, lines, argv)
        (self.data_dir / "active_watches_warnings.json").write_text("[]")
        broken = self.root / "broken.flac"
        broken.write_bytes(b"invalid FLAC")
        updated = self.make_candidate("updated.flac", tone=600)

        def fail(*args, **kwargs):
            with self.assertRaises(PublicationError):
                publish_weather_asset(broken, "WxTemp", "current_temp.flac")
            return SimpleNamespace(returncode=1)

        def recover(*args, **kwargs):
            result = publish_weather_asset(updated, "WxTemp", "current_temp.flac")
            self.assertEqual(result.track_id, initial.track_id)
            nws_alerts.record_alert_words(self.data_dir, "current_temp", nws_alerts.HEADLINES, [], argv)
            return SimpleNamespace(returncode=0)

        def monitor():
            fact = _check_routine_alert_refresh(self.data_dir)
            snapshot = WeatherDiagnosticsSnapshot(generated_at="test", facts=(fact,))
            with patch("weather.diagnostics.get_weather_diagnostics", return_value=snapshot):
                return probes.probe_weather(check)

        check = MonitorCheck(pk=123, name="Weather Health", kind="weather", notify_on_warning=True)
        config = NotificationConfig(enabled=True, cooldown_minutes=60)
        cooldowns, incidents = {}, {}
        now = datetime.now(timezone.utc)
        with patch.object(update_local_wx_data, "DATA_DIR", self.data_dir), \
             patch.object(notify, "_send", return_value="sent") as sender:
            for previous in ("ok", "warning"):
                with patch.object(update_local_wx_data, "subprocess", SimpleNamespace(run=fail)):
                    self.assertEqual(update_local_wx_data._refresh_routine_products(now), {"current_temp"})
                self.assertEqual(path.read_bytes(), old)
                initial.track.refresh_from_db()
                self.assertTrue(initial.track.ready2air)
                self.assert_trusted(initial)
                status, detail = monitor()
                self.assertEqual(status, "warning")
                self.assertIn("outdated warning wording", detail["degraded_details"]["routine_alert_refresh"])
                notify.maybe_notify(check, status, detail, previous, cooldowns, incidents, config=config)
            self.assertEqual(sender.call_count, 1)
            with patch.object(update_local_wx_data, "subprocess", SimpleNamespace(run=recover)):
                update_local_wx_data._refresh_routine_products(now)
            self.assertNotEqual(path.read_bytes(), old)
            initial.track.refresh_from_db()
            self.assert_trusted(initial)
            status, detail = monitor()
            self.assertEqual(status, "ok")
            notify.maybe_notify(check, status, detail, "warning", cooldowns, incidents, config=config)
            self.assertEqual(sender.call_count, 2)
            self.assertIn("RECOVERED", sender.call_args.args[1])
            self.assertEqual(incidents, {})


class ValidationTests(PublicationTestCase):
    def test_candidate_and_category_validation(self):
        missing = self.root / "missing.mp3"
        unsupported = self.root / "unsupported.wav"
        unsupported.touch()
        empty = self.root / "empty.mp3"
        empty.touch()
        good = self.make_candidate()
        for candidate, category, filename, detail in (
            (missing, "WxTemp", "current.mp3", "not a file"),
            (unsupported, "WxTemp", "current.wav", "FLAC or MP3"),
            (empty, "WxTemp", "current.mp3", "empty"),
            (good, "NoSuchCategory", "current.mp3", "no Category"),
            (good, "WxTemp", "current.flac", "extension"),
            (good, "WxTemp", "../current.mp3", "plain name"),
        ):
            with self.subTest(detail=detail), self.assertRaisesRegex(PublicationError, detail):
                publish_weather_asset(candidate, category, filename)
        self.assertFalse(Track.objects.exists())

    def test_first_invalid_candidate_does_not_create_a_track_or_orphan_waveform(self):
        candidate = self.root / "bad.mp3"
        candidate.write_bytes(b"ID3 this is not audio")
        unrelated = get_waveforms_dir() / "987654.json"
        unrelated.write_text("another Track's waveform")
        with self.assertRaisesRegex(PublicationError, "did not decode cleanly"):
            publish_weather_asset(candidate, "WxTemp", "current.mp3")
        self.assertFalse(Track.objects.exists())
        self.assertFalse((self.library_root / "WxTemp/current.mp3").exists())
        self.assertEqual(list(get_waveforms_dir().glob("*.json")), [unrelated])
        self.assertEqual(unrelated.read_text(), "another Track's waveform")
        self.assertFalse(list((self.library_root / mp.CONTROL_DIRNAME).glob("*.json")))


class RoutinePublicationTests(PublicationTestCase):
    def test_first_mp3_publishes_real_waveform_and_weather_provenance(self):
        candidate = self.make_candidate()
        result = publish_weather_asset(candidate, "WxTemp", "current.mp3", producer="current_temp.py",
                                       voice="Claira_Sky", source_kind="derived_local", source_age_seconds=42.0)
        self.assertTrue(result.created)
        self.assertTrue(result.track.ready2air)
        self.assertEqual(result.final_path.read_bytes(), candidate.read_bytes())
        self.assertEqual(result.track.filepath, str(result.final_path))
        self.assert_trusted(result)
        payload, error = provenance.read_provenance(self.data_dir, "WxTemp")
        self.assertIsNone(error)
        self.assertEqual(payload["producer"], "current_temp.py")
        self.assertEqual(payload["voice"], "Claira_Sky")
        self.assertEqual(payload["source_kind"], "derived_local")
        self.assertEqual(payload["source_age_seconds"], 42.0)
        self.assertEqual(payload["sha256"], provenance.sha256_of(result.final_path))
        self.assertFalse(list((self.library_root / mp.CONTROL_DIRNAME / "staging").iterdir()))

    def test_regeneration_keeps_track_id_and_applies_category_thresholds_on_both_backends(self):
        self.category.cue_in_threshold_db_override = -30
        self.category.next_start_threshold_db_override = -20
        self.category.save()
        prior = self.make_candidate("first.flac")
        initial = publish_weather_asset(prior, "WxTemp", "current.flac")
        Track.objects.filter(pk=initial.track_id).update(ready2air=False)
        revision = initial.track.cue_marker_revision
        candidate = self.make_candidate("next.flac", seconds=4, tone=670)
        from library.management.commands import sync_track_file

        for backend in ("legacy", "d4p"):
            Category.objects.filter(pk=self.category.pk).update(analysis_backend=backend)
            with self.subTest(backend=backend), patch.object(
                sync_track_file, "analyze_one_track", wraps=sync_track_file.analyze_one_track,
            ) as analyze:
                result = publish_weather_asset(candidate, "WxTemp", "current.flac")
                self.assertEqual(analyze.call_args.args[1][3:5], (-20, -30))
                self.assertFalse(result.created)
                self.assertEqual(result.track_id, initial.track_id)
                self.assertTrue(result.track.ready2air)
                self.assertGreater(result.track.cue_marker_revision, revision)
                self.assertAlmostEqual(result.track.duration_seconds, 4, delta=0.1)
                self.assertEqual(result.final_path.read_bytes(), candidate.read_bytes())
                verdict = self.assert_trusted(result)
                if backend == "d4p":
                    self.assertEqual(verdict["analysis"]["envelope_method"], "stereo_m2_v1")
                revision = result.track.cue_marker_revision

    def test_invalid_regeneration_keeps_file_track_waveform_and_provenance(self):
        first = publish_weather_asset(self.make_candidate(), "WxTemp", "current.mp3")
        track_before = Track.objects.filter(pk=first.track_id).values().get()
        media_before = first.final_path.read_bytes()
        wave = Path(first.track.waveform_path)
        waveform_before = wave.read_bytes()
        provenance_before = first.provenance_path.read_bytes()
        candidate = self.root / "invalid.mp3"
        candidate.write_bytes(b"ID3 corrupt")
        with self.assertRaisesRegex(PublicationError, "did not decode cleanly"):
            publish_weather_asset(candidate, "WxTemp", "current.mp3")
        self.assertEqual(Track.objects.filter(pk=first.track_id).values().get(), track_before)
        self.assertEqual(first.final_path.read_bytes(), media_before)
        self.assertEqual(wave.read_bytes(), waveform_before)
        self.assertEqual(first.provenance_path.read_bytes(), provenance_before)
        self.assert_trusted(first)

    def test_provenance_write_failure_is_nonfatal_after_commit(self):
        candidate = self.make_candidate()
        out, err = StringIO(), StringIO()
        with patch.object(provenance, "write_provenance", side_effect=OSError("disk full")):
            call_command("publish_weather_asset", str(candidate), "WxTemp", "current.mp3", stdout=out, stderr=err)
        self.assertIn("Created track", out.getvalue())
        self.assertIn("provenance write failed (publish still succeeded): disk full", err.getvalue())
        track = Track.objects.get()
        self.assertEqual(Path(track.filepath).read_bytes(), candidate.read_bytes())
        self.assertTrue(waveform_cache.validate(track).trusted)

    def test_command_validation_raises_command_error(self):
        with self.assertRaises(CommandError):
            call_command("publish_weather_asset", str(self.root / "missing.mp3"), "WxTemp", "current.mp3")
