"""2.29: the analysis backend and Cue Out playout are station settings in Django Admin > Analysis Configuration.

Generated audio, temporary directories and an isolated test database only."""
import importlib
import json
import re
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.core import serializers
from django.db import DatabaseError, connection, migrations
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from library.management.commands import analyze_tracks
from library.models import AnalysisConfig, Category, CategoryKind, Track, TrackAnalysisJob
from library.services import analysis_backend, analysis_jobs, engine as eng_module, engine_restart_safety, \
    media_publication as mp, playout_end, stereo_analysis
from library.tests.cue_marker_support import set_markers
from library.tests.test_analysis_backend import D4P, LEGACY, schema
from library.tests.test_analysis_jobs_r7 import _Jobs
from library.tests.test_cue_out import OUT, Station
from library.tests.test_cue_out_playout import NEXT, _Playout, pump, wait_until
from library.tests.test_media_publication import Fixture
from monitoring.models import SystemEvent


def choose(**values):
    AnalysisConfig.load()
    AnalysisConfig.objects.filter(pk=1).update(**values)


def env(backend="legacy", cue_out=False):
    return override_settings(TRACK_ANALYSIS_BACKEND=backend, PLAYOUT_CUE_OUT_ENABLED=cue_out)


class PrecedenceTests(TestCase):
    def both(self):
        return analysis_backend.station_default(), playout_end.setting()

    def test_follow_is_the_default_and_keeps_what_the_environment_says(self):
        for row in (False, True):                                   # before and after the settings row exists
            if row:
                config = AnalysisConfig.load()
                self.assertEqual((config.track_analysis_backend, config.cue_out_playout), ("follow", "follow"))
            for backend, cue_out in (("d4p", True), ("legacy", False), ("d4p", False), ("legacy", True)):
                with self.subTest(row=row, backend=backend, cue_out=cue_out), env(backend, cue_out):
                    self.assertEqual(self.both(), ((backend, "env"), (cue_out, "env")))
        with override_settings():
            del settings.TRACK_ANALYSIS_BACKEND, settings.PLAYOUT_CUE_OUT_ENABLED
            self.assertEqual(self.both(), (("legacy", "env"), (False, "env")))

    def test_an_admin_choice_supersedes_the_environment(self):
        for backend in ("d4p", "legacy"):
            for word, on in (("enabled", True), ("disabled", False)):
                choose(track_analysis_backend=backend, cue_out_playout=word)
                for other, other_on in (("legacy", False), ("d4p", True), ("bogus", True)):
                    with self.subTest(backend=backend, word=word, other=other), env(other, other_on):
                        self.assertEqual(self.both(), ((backend, "admin"), (on, "admin")))

    def test_a_category_override_supersedes_both(self):
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        category = Category.objects.create(code="CFGRAD", name="x", kind=kind)
        for own in ("d4p", "legacy"):
            Category.objects.filter(pk=category.pk).update(analysis_backend=own)
            for station in ("follow", "d4p", "legacy"):
                choose(track_analysis_backend=station)
                self.assertEqual(analysis_backend.for_category_code(category.code), own)
        category.refresh_from_db()
        self.assertEqual(category.analysis_backend, "legacy")       # and is itself never changed

    def test_an_older_settings_class_without_the_fields_follows_the_environment(self):
        """A service that an update did not restart loads these files beside its older models."""
        old = SimpleNamespace(pk=1)
        with env("d4p", True):
            self.assertEqual((analysis_backend.station_default(old), playout_end.setting(old)),
                             (("d4p", "env"), (True, "env")))


class MigrationTests(TransactionTestCase):
    BEFORE, AFTER = "0114_hour_refill_swap_and_arming", "0115_analysis_config_graduation"

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def migrate(self, name):
        executor = MigrationExecutor(connection)
        executor.migrate([("library", name)])
        return MigrationExecutor(connection).loader.project_state([("library", name)]).apps

    def test_an_upgraded_station_keeps_its_row_and_follows_its_environment(self):
        apps = self.migrate(self.BEFORE)
        apps.get_model("library", "AnalysisConfig").objects.all().delete()
        apps.get_model("library", "AnalysisConfig").objects.create(pk=1, cue_out_mode="threshold", next_start_threshold_db=-21)
        self.migrate(self.AFTER)
        config = AnalysisConfig.objects.get()
        self.assertEqual((config.track_analysis_backend, config.cue_out_playout), ("follow", "follow"))
        self.assertEqual((config.cue_out_mode, config.next_start_threshold_db), ("threshold", -21))
        for backend, cue_out in (("d4p", True), ("legacy", False)):
            with env(backend, cue_out):
                self.assertEqual((analysis_backend.station_default()[0], playout_end.setting()[0]), (backend, cue_out))

    def test_only_columns_are_added(self):
        module = importlib.import_module(f"library.migrations.{self.AFTER}")
        self.assertEqual([(type(op), op.model_name, op.name) for op in module.Migration.operations], [
            (migrations.AddField, "analysisconfig", "cue_out_playout"),
            (migrations.AddField, "analysisconfig", "track_analysis_backend"),
            (migrations.AlterField, "category", "analysis_backend")])       # help text only
        with connection.schema_editor(collect_sql=True, atomic=False) as editor:
            executor = MigrationExecutor(connection)
            state = executor.loader.project_state([("library", self.BEFORE)])
            for op in module.Migration.operations[:2]:
                op.state_forwards("library", state)
            after = state.clone()
            module.Migration.operations[2].state_forwards("library", after)
            module.Migration.operations[2].database_forwards("library", editor, state, after)
        self.assertEqual([line for line in editor.collected_sql if not line.startswith("--")], [])

    def test_a_backup_restores_the_choices_and_an_older_one_follows(self):
        choose(track_analysis_backend="d4p", cue_out_playout="disabled")
        dump = serializers.serialize("json", AnalysisConfig.objects.all())
        for drop, expected in ((False, ("d4p", "disabled")), (True, ("follow", "follow"))):
            data = json.loads(dump)
            if drop:
                del data[0]["fields"]["track_analysis_backend"], data[0]["fields"]["cue_out_playout"]
            AnalysisConfig.objects.all().delete()
            for row in serializers.deserialize("json", json.dumps(data)):
                row.save()
            config = AnalysisConfig.objects.get(pk=1)
            self.assertEqual((config.track_analysis_backend, config.cue_out_playout), expected)


class JobTests(_Jobs):
    """The environment says d4p here (_Jobs); the Admin choice says otherwise."""

    def test_the_next_analysis_uses_the_choice_and_records_it(self):
        track = self.track()
        for chosen, trusted in (("legacy", LEGACY), ("d4p", D4P), ("follow", D4P)):
            choose(track_analysis_backend=chosen)
            self.post(track)
            self.run_worker()
            job = self.job(track)
            self.assertEqual((job.state, job.configuration["backend"]),
                             ("completed", "d4p" if chosen == "follow" else chosen))
            self.assertEqual(schema(track), trusted)

    def test_a_queued_request_is_analyzed_with_what_holds_when_it_starts(self):
        track = self.track()
        self.post(track)
        choose(track_analysis_backend="legacy")
        self.run_worker()
        self.assertEqual((schema(track), self.job(track).configuration["backend"]), (LEGACY, "legacy"))

    def test_a_running_analysis_keeps_the_backend_it_recorded(self):
        track = self.track()
        self.post(track)
        real, seen = analyze_tracks.analyze_one_track, []

        def change_first(*args, **kwargs):                          # after the job recorded its settings
            seen.append(kwargs.get("backend"))
            choose(track_analysis_backend="legacy")
            return real(*args, **kwargs)
        with patch.object(analyze_tracks, "analyze_one_track", side_effect=change_first):
            self.run_worker()
        self.assertEqual((seen, schema(track), self.job(track).configuration["backend"]), (["d4p"], D4P, "d4p"))
        with self.analyses() as again:                              # and the change alone repeats nothing
            self.run_worker()
        again.assert_not_called()

    def test_changing_the_settings_reanalyzes_no_finished_track(self):
        tracks = [self.track(f"{n}.flac") for n in range(3)]
        for track in tracks:
            self.post(track)
        self.run_worker()
        for track in tracks:
            set_markers(track, next_start_seconds=1.0)
        jobs = list(TrackAnalysisJob.objects.order_by("pk").values())
        for values in ({"track_analysis_backend": "legacy"}, {"track_analysis_backend": "d4p"},
                       {"cue_out_playout": "enabled"}, {"cue_out_playout": "disabled"}):
            choose(**values)
            with self.analyses() as analyze:
                self.run_worker()
            analyze.assert_not_called()
        self.assertEqual(list(TrackAnalysisJob.objects.order_by("pk").values()), jobs)

    def test_a_failed_track_is_tried_with_another_backend_but_not_for_cue_out_playout(self):
        track = self.track()
        self.post(track)
        with self.failing("undecodable"):
            self.run_worker()
            self.assertEqual(self.job(track).state, "failed")
            for values, runs in (({"cue_out_playout": "enabled"}, 0), ({"track_analysis_backend": "d4p"}, 0)):
                choose(**values)                                    # d4p is what the environment said already
                with self.analyses() as analyze:
                    self.run_worker()
                self.assertEqual(analyze.call_count, runs, values)
            choose(track_analysis_backend="legacy")
            with self.analyses() as analyze:
                self.run_worker()
        self.assertEqual((analyze.call_count, self.job(track).state), (1, "completed"))

    def test_looking_over_many_finished_jobs_reads_the_settings_once(self):
        counts = []
        for total in (2, 6):
            while Track.objects.count() < total:
                track = self.track(f"q{Track.objects.count()}.flac")
                self.post(track)
                with self.failing("undecodable"):
                    self.run_worker()
            with CaptureQueriesContext(connection) as queries:
                analysis_jobs.sweep()
            counts.append(sum("library_analysisconfig" in q["sql"] for q in queries))
        self.assertEqual(counts[0], counts[1])

    def test_the_command_line_and_direct_callers_use_it(self):
        track = self.track()
        choose(track_analysis_backend="legacy")
        row = (track.pk, track.filepath, track.filename, 3.0, track.title, "A", [])
        self.assertTrue(analyze_tracks.analyze_one_track(row, self.CFG, self.waves, True))
        self.assertEqual(schema(track), LEGACY)
        self.assertTrue(analyze_tracks.analyze_one_track(row, self.CFG, self.waves, True, backend="d4p"))
        self.assertEqual(schema(track), D4P)                        # an explicit choice of the caller stays


class PublicationTests(Fixture, TransactionTestCase):
    backend = "legacy"

    def setUp(self):
        self.station()

    def test_a_long_running_publisher_follows_the_choice_without_a_restart(self):
        self.assertEqual(schema(self.last_good()), LEGACY)
        for chosen, trusted in (("d4p", D4P), ("legacy", LEGACY), ("follow", LEGACY)):
            choose(track_analysis_backend=chosen)
            mp.publish([(self.new(), self.dest())])
            self.assertEqual(schema(Track.objects.get(filepath=str(self.dest()))), trusted, chosen)
            self.consistent()

    def test_a_prepared_publication_keeps_its_backend(self):
        self.last_good()
        choose(track_analysis_backend="d4p")
        real = mp._prepare

        def then_change(*args, **kwargs):
            prepared = real(*args, **kwargs)
            choose(track_analysis_backend="legacy")
            return prepared
        with patch.object(mp, "_prepare", side_effect=then_change):
            mp.publish([(self.new(), self.dest())])
        self.assertEqual(schema(Track.objects.get(filepath=str(self.dest()))), D4P)
        self.consistent()


class IndependenceTests(Station, TestCase):
    def test_detection_and_playout_do_not_touch_each_other(self):
        for mode in ("threshold", "off"):
            for word, on in (("disabled", False), ("enabled", True)):
                self.setting(mode)
                choose(cue_out_playout=word)
                self.analyze()
                self.assertEqual(self.row().cue_out_seconds is not None, mode == "threshold")
                self.assertEqual((playout_end.setting()[0], AnalysisConfig.load().cue_out_mode), (on, mode))

    def test_the_playout_setting_changes_no_marker(self):
        self.analyze()
        before = Track.objects.filter(pk=self.track.pk).values().get()
        for word in ("enabled", "disabled", "follow"):
            choose(cue_out_playout=word)
            self.assertEqual(Track.objects.filter(pk=self.track.pk).values().get(), before)

    def test_the_marker_safeguards_hold_with_the_admin_choice(self):
        self.analyze()
        choose(cue_out_playout="enabled")
        self.assertAlmostEqual(playout_end.resolve(self.row())[0], 8.05, delta=0.002)
        self.edit(approve=[OUT], cue_out_seconds=None)              # Lock to end
        self.assertIsNone(playout_end.resolve(self.row())[0])


class EngineSettingTests(TestCase):
    def setUp(self):
        self.engine = SimpleNamespace(decks={})
        for name in ("_cue_out_of", "_cue_out_counts_for", "_read_cue_out_playout", "_cue_out_playout_known"):
            setattr(self.engine, name, getattr(eng_module.PlaybackEngine, name).__get__(self.engine))
        self.enterContext(patch.object(playout_end, "resolve", return_value=(5.0, "")))
        choose(cue_out_playout="enabled")

    def item(self, n):
        return SimpleNamespace(id=n, track=SimpleNamespace(id=n))

    def test_an_occurrence_keeps_its_answer_and_the_next_one_gets_the_new(self):
        first = self.item(1)
        self.assertEqual(self.engine._cue_out_of(first), 5.0)
        choose(cue_out_playout="disabled")
        self.assertEqual((self.engine._cue_out_of(first), self.engine._cue_out_of(self.item(2))), (5.0, None))
        choose(cue_out_playout="enabled")
        self.assertEqual((self.engine._cue_out_of(self.item(2)), self.engine._cue_out_of(self.item(3))), (None, 5.0))

    def test_the_memory_is_bounded_and_keeps_what_is_on_a_deck(self):
        first = self.item(1)
        self.engine.decks["A"] = SimpleNamespace(log_item=first, track=first.track)
        self.engine._cue_out_of(first)
        choose(cue_out_playout="disabled")
        for n in range(2, 200):
            self.engine._cue_out_of(self.item(n))
        self.assertLessEqual(len(self.engine._cue_out_playout_of), 17)
        self.assertEqual(self.engine._cue_out_of(first), 5.0)

    def test_an_unreadable_setting_keeps_the_last_answer(self):
        self.engine._cue_out_of(self.item(1))
        with patch.object(playout_end, "setting", side_effect=DatabaseError("gone")):
            self.assertEqual(self.engine._cue_out_of(self.item(2)), 5.0)
        del self.engine._cue_out_playout
        with patch.object(playout_end, "setting", side_effect=DatabaseError("gone")), env(cue_out=False):
            self.assertIsNone(self.engine._cue_out_of(self.item(3)))

    def test_what_the_state_file_reports_reads_no_database(self):
        self.engine._read_cue_out_playout()
        with self.assertNumQueries(0):
            self.assertEqual(self.engine._cue_out_playout_known(), (True, "admin"))


class LivePlayoutTests(_Playout):
    """Real GStreamer decks; the environment says off throughout."""

    def setting(self, on):
        return patch.object(playout_end, "setting", return_value=(on, "admin"))

    def test_switching_off_leaves_the_playing_track_and_reaches_the_next(self):
        with self.setting(True):
            self.run_queue(self.song(1, 3, 3), self.song(2, 2, 2, NEXT))
        with self.setting(False):
            self.assertTrue(wait_until(self.gone(1), 10))
            self.assertTrue(wait_until(self.gone(2), 10))
        self.assertEqual((self.reasons(1), self.reasons(2)), (["cue_out"], ["eos"]))

    def test_switching_on_leaves_the_playing_track_and_reaches_the_next(self):
        with self.setting(False):
            self.run_queue(self.song(1, 2, 2), self.song(2, 2, 3, NEXT))
        with self.setting(True):
            self.assertTrue(wait_until(self.gone(1), 10))
            self.assertTrue(wait_until(self.gone(2), 10))
        self.assertEqual((self.reasons(1), self.reasons(2)), (["eos"], ["cue_out"]))

    def test_a_resume_of_the_same_occurrence_keeps_its_cue_out(self):
        with self.setting(True):
            self.run_queue(self.song(1, 4, 5))
        deck = self.i.deck_of(1)
        self.assertTrue(wait_until(lambda: self.engine._get_deck_position(deck) >= 1.0, 10))
        with self.setting(False):
            self.engine._pause_deck("A")
            pump(0.5)
            self.engine._resume_deck("A")
            self.assertTrue(wait_until(self.gone(1), 10))
        self.assertEqual(self.reasons(1)[-1], "cue_out")


class AdminTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        self.enterContext(override_settings(SECURE_SSL_REDIRECT=False))
        self.client.force_login(User.objects.create_superuser("cfg", "cfg@example.invalid", "pw"))
        AnalysisConfig.load()
        self.url = reverse("admin:library_analysisconfig_change", args=[1])
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory())) / "engine_state.json"
        self.enterContext(patch.object(engine_restart_safety, "ENGINE_STATE_PATH", self.state))

    def page(self):
        answer = self.client.get(self.url)
        self.assertEqual(answer.status_code, 200)
        return answer.content.decode()

    def save(self, **changes):
        form = self.client.get(self.url).context["adminform"].form
        data = {name: form[name].value() if form[name].value() is not None else "" for name in form.fields}
        answer = self.client.post(self.url, {**data, **changes})
        self.assertEqual(answer.status_code, 302, answer.content[:2000] if answer.status_code != 302 else "")

    def status(self, field):
        html = self.page()
        part = html[html.index(f"field-{field}"):]
        return " ".join(re.sub(r"<[^>]+>", " ", part[:part.index("</table>")]).split())

    def test_the_page_says_what_is_in_effect_and_who_decided(self):
        with env("d4p", True):
            self.assertIn("Backend D4-P Decided by the station&#x27;s .env file", self.status("backend_status"))
            self.assertIn("Cue Out playout enabled Decided by the station&#x27;s .env file",
                          self.status("cue_out_playout_status"))
            self.save(track_analysis_backend="legacy", cue_out_playout="disabled")
            self.assertIn("Backend Legacy Decided by this page .env file (this web process) D4-P",
                          self.status("backend_status"))
            self.assertIn("Cue Out playout disabled Decided by this page", self.status("cue_out_playout_status"))
        with env("bogus"):
            choose(track_analysis_backend="follow")
            self.assertIn("not supported, analysis is refused", self.status("backend_status"))

    def test_it_shows_what_the_engine_last_read(self):
        self.assertIn("not reporting", self.status("cue_out_playout_status"))
        for age, source, expected in ((0, "admin", "a Track enabled, decided by this page"), (600, "admin", "not reporting"),
                                      (0, None, "a Track enabled .env")):      # None: an engine before this release
            self.state.write_text(json.dumps({"timestamp": time.time() - age, "cue_out_playout": True,
                                              **({"cue_out_playout_source": source} if source else {})}))
            self.assertIn(expected, self.status("cue_out_playout_status"))
        for broken in ("[]", "{", '{"timestamp": "x"}'):
            self.state.write_text(broken)
            self.assertIn("not reporting", self.status("cue_out_playout_status"))

    def test_categories_with_their_own_backend_are_listed(self):
        self.assertIn("Categories with their own none", self.status("backend_status"))
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        Category.objects.create(code="OWN", name="own", kind=kind, analysis_backend="legacy")
        self.assertIn("OWN (Legacy)", self.status("backend_status"))

    def test_saving_requests_no_analysis_and_is_recorded(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.save(track_analysis_backend="d4p", cue_out_playout="enabled")
        config = AnalysisConfig.objects.get()
        self.assertEqual((config.track_analysis_backend, config.cue_out_playout), ("d4p", "enabled"))
        self.assertFalse(TrackAnalysisJob.objects.exists())
        self.assertEqual(SystemEvent.objects.filter(title="Analysis configuration updated").count(), 1)

    def test_detection_and_playout_are_told_apart(self):
        html = self.page()
        self.assertIn("Detection decides whether analysis WRITES", html)
        self.assertIn("Playout decides whether the audio engine HONORS", html)
        self.assertNotIn("does not use Cue Out yet", html)


class SourceTests(SimpleTestCase):
    def test_nothing_else_reads_the_two_environment_settings(self):
        root = Path(settings.BASE_DIR)
        for name, owner in (("TRACK_ANALYSIS_BACKEND", "analysis_backend.py"), ("PLAYOUT_CUE_OUT_ENABLED", "playout_end.py")):
            readers = {path.name for app in ("library", "weather", "road_conditions", "aircheck", "active_messages",
                                             "monitoring", "production", "schedule", "isadoraair")
                       for path in (root / app).rglob("*.py")
                       if "tests" not in path.parts and "migrations" not in path.parts
                       and (f"settings.{name}" in path.read_text() or f'getattr(settings, "{name}"' in path.read_text())}
            self.assertEqual(readers, {owner})
