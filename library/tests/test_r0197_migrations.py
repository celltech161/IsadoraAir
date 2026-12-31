"""0124 and 0125 on a populated database: every row stays as it was, and r0196's code goes on with the new schema."""
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from updatecenter.management.commands.updatecenter_probe import _classify_operation

BEFORE, AFTER = [("library", "0123_registration_source")], [("library", "0125_deleted_track_file")]


class R0197MigrationTests(TransactionTestCase):
    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    def tearDown(self):
        try:
            executor = MigrationExecutor(connection)
            executor.loader.build_graph()
            self.migrate(executor.loader.graph.leaf_nodes())
        finally:
            super().tearDown()

    @staticmethod
    def rows(apps):
        return {name: list(apps.get_model("library", name).objects.order_by("pk").values())
                for name in ("AnalysisConfig", "Category", "Track", "TrackAnalysisJob")}

    def test_a_station_that_used_the_earlier_analysis(self):
        old = self.migrate(BEFORE)
        get = lambda name: old.get_model("library", name).objects          # noqa: E731
        get("AnalysisConfig").update_or_create(pk=1, defaults={"track_analysis_backend": "legacy"})
        kind = get("CategoryKind").create(code="mig-kind", name="Migration kind")
        category = get("Category").create(code="MIGCAT", name="Migration", kind=kind, analysis_backend="legacy")
        artist = get("Artist").create(name="Migration Artist")
        track = get("Track").create(filepath="/tmp/r0197.flac", filename="r0197.flac", title="t", artist=artist, category=category,
                                    ready2air=True, next_start_seconds=1.5)
        get("TrackAnalysisJob").create(track=track, state="completed", requested_at=timezone.now(), configuration={"backend": "legacy"})
        before = self.rows(old)
        new = self.migrate(AFTER)
        self.assertEqual(self.rows(new), before)
        self.assertEqual(new.get_model("library", "DeletedTrackFile").objects.count(), 0)
        get("Track").create(filepath="/tmp/r0197-b.flac", filename="r0197-b.flac", title="t", artist=artist, category=category)
        get("Track").filter(pk=track.pk).delete()                          # r0196's code, which writes no row about the file

    def test_the_update_center_calls_every_operation_additive(self):
        loader = MigrationExecutor(connection).loader
        for name in ("0124_analysis_backend_retired", "0125_deleted_track_file"):
            state = loader.project_state([("library", name)], at_end=False)
            for operation in loader.get_migration("library", name).operations:
                before = state.clone()
                operation.state_forwards("library", state)
                with self.subTest(name, operation=str(operation)):
                    self.assertEqual(_classify_operation(operation, app_label="library", before_state=before, after_state=state)["classification"],
                                     "additive")
