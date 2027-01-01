"""0126 on a populated database: every row stays as it was, nothing of it is new music, and r0197's code goes on with the schema."""
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from library.apps import _begin_new_music
from library.models import NewMusicTrack, RotationPolicy, Track
from library.services import new_music, rotation_policy
from updatecenter.management.commands.updatecenter_probe import _classify_operation

BEFORE, AFTER = [("library", "0125_deleted_track_file")], [("library", "0126_rotation_policy_new_music")]


class R0198MigrationTests(TransactionTestCase):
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

    def test_an_existing_library_and_then_a_new_track(self):
        old = self.migrate(BEFORE)
        get = lambda name: old.get_model("library", name).objects          # noqa: E731
        _begin_new_music(None, "default")                                  # before the table is there: nothing, and no error
        kind = get("CategoryKind").create(code="mig-kind", name="Migration kind")
        category = get("Category").create(code="MIGCAT", name="Migration", kind=kind)
        artist = get("Artist").create(name="Migration Artist")
        for number, weight in enumerate((0, 3, 5)):
            get("Track").create(filepath=f"/tmp/r0198-{number}.flac", filename=f"r0198-{number}.flac", title=f"t{number}", artist=artist,
                                category=category, ready2air=number < 2, rotation_weight=weight)
        before = list(get("Track").order_by("pk").values())
        new = self.migrate(AFTER)
        self.assertEqual(list(new.get_model("library", "Track").objects.order_by("pk").values()), before)
        self.assertFalse(RotationPolicy.objects.exists())
        self.assertEqual(rotation_policy.load().multipliers, rotation_policy.DEFAULT_MULTIPLIERS)
        _begin_new_music(None, "default")                                  # what migrate does when it has finished
        moment = RotationPolicy.objects.get().baseline_at
        _begin_new_music(None, "default")                                  # a later migrate, also after a restored backup
        self.assertEqual(RotationPolicy.objects.get().baseline_at, moment)
        Track.objects.filter(filename="r0198-2.flac").update(ready2air=True)           # approved later, still not new
        get("Track").create(filepath="/tmp/r0198-n.flac", filename="r0198-n.flac", title="n", artist=artist, category=category,
                            ready2air=True)                                # written by r0197's code
        self.assertEqual(new_music.sweep(), 1)
        self.assertEqual(NewMusicTrack.objects.get().track.title, "n")
        get("Track").filter(pk=before[0]["id"]).delete()                   # and its deletion

    def test_the_update_center_calls_every_operation_additive(self):
        loader = MigrationExecutor(connection).loader
        state = loader.project_state(AFTER, at_end=False)
        for operation in loader.get_migration(*AFTER[0]).operations:
            before = state.clone()
            operation.state_forwards("library", state)
            with self.subTest(operation=str(operation)):
                self.assertEqual(_classify_operation(operation, app_label="library", before_state=before, after_state=state)["classification"],
                                 "additive")
