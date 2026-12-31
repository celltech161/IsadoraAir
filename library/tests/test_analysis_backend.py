"""D4-P is the only analysis (r0197). What a station still has in its retired settings is neither used nor changed, and
nothing is analyzed again because of them."""
import re
from io import StringIO
from pathlib import Path

from django.conf import settings
from django.contrib.admin.sites import site
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings

from library.models import AnalysisConfig, Category, Track, TrackAnalysisJob
from library.services import analysis_backend, waveform_cache
from library.tests.earlier_analysis import earlier_analysis
from library.tests.test_analysis_jobs_r7 import _Jobs


class RetiredSettingsTests(_Jobs):
    def retired(self, value):
        AnalysisConfig.load()
        AnalysisConfig.objects.filter(pk=1).update(track_analysis_backend=value)
        Category.objects.filter(pk=self.category.pk).update(analysis_backend=value)

    def test_every_analysis_is_d4p_whatever_a_station_had_chosen(self):
        self.retired("legacy")
        track = self.track(analyzed=False)
        with override_settings(TRACK_ANALYSIS_BACKEND="legacy"):         # left in an .env file, and loaded by nothing
            self.assertEqual((analysis_backend.for_category_code(self.category.code), analysis_backend.for_category_code("NONE"),
                              analysis_backend.for_track(track.pk)), ("d4p",) * 3)
            self.run_worker()
        track.refresh_from_db()
        verdict = waveform_cache.validate(track)
        self.assertEqual((verdict.status, verdict.payload["schema_version"]), (waveform_cache.TRUSTED, 3))
        self.assertEqual(self.job(track).backend, "d4p")
        self.category.refresh_from_db()
        self.assertEqual((self.category.analysis_backend, AnalysisConfig.load().track_analysis_backend), ("legacy", "legacy"))

    def test_the_update_analyzes_nothing_again(self):
        """Tracks as the retired analysis left them: their waveform, cue points, readiness and finished or failed job stay."""
        self.retired("legacy")
        done, failed = self.track("done.flac", analyzed=False), self.track("failed.flac", analyzed=False)
        with earlier_analysis():
            self.run_worker()
            self.post(failed)
            with self.failing("undecodable"):
                self.run_worker()
        for job in TrackAnalysisJob.objects.all():                       # what the earlier release wrote
            job.configuration = {**job.configuration, "backend": "legacy"}
            job.save(update_fields=["configuration"])
        waves = {path.name: path.read_bytes() for path in self.waves.glob("*.json")}
        tracks, jobs = list(Track.objects.order_by("pk").values()), list(TrackAnalysisJob.objects.order_by("pk").values())
        self.assertEqual({job["state"] for job in jobs}, {"completed", "failed"})
        with self.analyses() as analyze:
            for _ in range(2):
                call_command("analyze_tracks", stdout=StringIO())
        analyze.assert_not_called()
        self.assertEqual({path.name: path.read_bytes() for path in self.waves.glob("*.json")}, waves)
        self.assertEqual((list(Track.objects.order_by("pk").values()), list(TrackAnalysisJob.objects.order_by("pk").values())),
                         (tracks, jobs))
        done.refresh_from_db()
        self.assertEqual(waveform_cache.validate(done).payload["schema_version"], 2)
        self.assertTrue(waveform_cache.validate(done).trusted)


class SourceTests(SimpleTestCase):
    def test_no_operator_page_offers_it(self):
        from django.test import RequestFactory
        for model in (Category, AnalysisConfig):
            admin = site._registry[model]
            request = RequestFactory().get("/")
            request.user = type("U", (), {"is_active": True, "is_staff": True, "is_superuser": True, "pk": 1,
                                          "has_perm": lambda *a: True, "has_module_perms": lambda *a: True})()
            names = str(admin.get_fieldsets(request)) + str(admin.get_list_display(request)) + str(admin.get_list_filter(request))
            self.assertNotIn("analysis_backend", names)

    def test_nothing_reads_the_retired_settings(self):
        root = Path(settings.BASE_DIR)
        found = [str(path.relative_to(root)) for app in ("library", "weather", "road_conditions", "aircheck", "active_messages",
                                                         "monitoring", "production", "schedule", "webrequests", "isadoraair")
                 for path in (root / app).rglob("*.py")
                 if "tests" not in path.parts and "migrations" not in path.parts and path.name != "models.py"
                 and re.search(r"settings\\.TRACK_ANALYSIS_BACKEND|\\.(track_)?analysis_backend\\b(?! import)", path.read_text())]
        self.assertEqual(found, [])
