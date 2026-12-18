"""Category-scoped analysis backend: one resolver for guarded publication, synchronization and re-analysis."""
import shutil
import tempfile
from pathlib import Path

from django.test import TestCase, TransactionTestCase, override_settings

from library.management.commands import analyze_tracks
from library.management.commands.sync_track_file import sync_track_file
from library.models import Artist, Category, CategoryKind, Track
from library.services import analysis_backend, media_publication as mp, waveform_cache
from library.tests.test_media_publication import Fixture
from library.tests.test_stereo_analysis_d4p import CFG, make_audio


def schema(track):
    track.refresh_from_db()
    verdict = waveform_cache.validate(track)
    return verdict.status, (verdict.payload or {}).get("schema_version")


D4P, LEGACY = (waveform_cache.TRUSTED, 3), (waveform_cache.TRUSTED, 2)


class Resolver(TestCase):
    def setUp(self):
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category = Category.objects.create(code="ABTEST", name="Backend test", kind=kind)

    def test_blank_inherits_the_process_setting_and_an_override_wins(self):
        for process in ("legacy", "d4p"):
            with self.subTest(process=process), override_settings(TRACK_ANALYSIS_BACKEND=process):
                self.assertEqual(analysis_backend.for_category_code("ABTEST"), process)
                self.assertEqual(analysis_backend.for_category_code("NO-SUCH"), process)
                for override in ("legacy", "d4p"):
                    Category.objects.filter(pk=self.category.pk).update(analysis_backend=override)
                    self.assertEqual(analysis_backend.for_category_code("ABTEST"), override)
                Category.objects.filter(pk=self.category.pk).update(analysis_backend=None)

    def test_an_unsupported_process_setting_is_passed_on_so_analysis_still_refuses_it(self):
        with override_settings(TRACK_ANALYSIS_BACKEND="bogus"):
            self.assertEqual(analysis_backend.for_category_code("ABTEST"), "bogus")
            Category.objects.filter(pk=self.category.pk).update(analysis_backend="d4p")
            self.assertEqual(analysis_backend.for_category_code("ABTEST"), "d4p")

    def test_a_track_resolves_through_its_category(self):
        artist, _ = Artist.get_or_create_ci("Backend")
        track = Track.objects.create(filepath="/x/ABTEST/a.flac", filename="a.flac", title="a", artist=artist,
                                     category=self.category)
        orphan = Track.objects.create(filepath="/x/b.flac", filename="b.flac", title="b", artist=artist)
        with override_settings(TRACK_ANALYSIS_BACKEND="legacy"):
            self.assertEqual(analysis_backend.for_track(track.pk), "legacy")
            Category.objects.filter(pk=self.category.pk).update(analysis_backend="d4p")
            self.assertEqual(analysis_backend.for_track(track.pk), "d4p")
            self.assertEqual(analysis_backend.for_track(orphan.pk), "legacy")


class GuardedPublication(Fixture, TransactionTestCase):
    """The destination's category decides the strict decode, whatever the process setting."""
    backend = "legacy"

    def setUp(self):
        self.station()

    def test_a_d4p_category_gets_a_strict_stereo_decode_under_a_legacy_process(self):
        Category.objects.filter(pk=self.category.pk).update(analysis_backend="d4p")
        track = self.last_good()
        self.assertEqual(schema(track), D4P)
        self.consistent()
        mp.publish([(self.new(), self.dest())])
        self.assertEqual(schema(track), D4P)
        self.consistent()

    def test_a_blank_category_keeps_the_process_setting(self):
        self.assertEqual(schema(self.last_good()), LEGACY)

    @override_settings(TRACK_ANALYSIS_BACKEND="d4p")
    def test_a_legacy_category_stays_legacy_under_a_d4p_process(self):
        Category.objects.filter(pk=self.category.pk).update(analysis_backend="legacy")
        self.assertEqual(schema(self.last_good()), LEGACY)


@override_settings(TRACK_ANALYSIS_BACKEND="legacy")
class Reanalysis(TransactionTestCase):
    """Synchronization, periodic and manual analysis all go through analyze_one_track."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="isadoraair-backend-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.lib, self.waves = self.root / "music", self.root / "waves"
        self.waves.mkdir()
        (self.lib / "WxTest").mkdir(parents=True)
        override = override_settings(LIBRARY_ROOT=str(self.lib), WAVEFORMS_DIR=str(self.waves))
        override.enable()
        self.addCleanup(override.disable)
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category = Category.objects.create(code="WxTest", name="Weather test", kind=kind,
                                                analysis_backend="d4p")
        self.path = make_audio(self.lib / "WxTest" / "clip.flac")

    def test_library_synchronization_uses_the_category_backend(self):
        sync_track_file(str(self.path), wave_dir=self.waves)
        self.assertEqual(schema(Track.objects.get(filepath=str(self.path))), D4P)

    def test_reanalysis_follows_a_changed_override_and_nothing_else_is_touched(self):
        sync_track_file(str(self.path), wave_dir=self.waves)
        track = Track.objects.get(filepath=str(self.path))
        artist, _ = Artist.get_or_create_ci("Elsewhere")
        other = make_audio(self.root / "other.flac")
        untouched = Track.objects.create(filepath=str(other), filename=other.name, title="o", artist=artist)
        Category.objects.filter(pk=self.category.pk).update(analysis_backend="legacy")
        row = (track.pk, track.filepath, track.filename, track.duration_seconds, track.title, track.artist.name,
               track.related_artists)
        self.assertTrue(analyze_tracks.analyze_one_track(row, CFG, self.waves, force=True))
        self.assertEqual(schema(track), LEGACY)
        self.assertFalse((self.waves / f"{untouched.pk}.json").exists())     # no mass re-analysis
