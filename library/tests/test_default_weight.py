"""r0199: weight 2, the neutral one, is what a new Track gets on every way into the Library; nothing that has a weight loses it."""
import shutil
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from library.management.commands import cd_rip_run
from library.management.commands.sync_track_file import sync_track_file
from library.models import CDRipJob, NewMusicTrack, RotationPolicy, Track
from library.services import rotation_policy
from library.tests.test_isrc import _Library, make
from library.tests.test_library_registration import _Registration
from library.tests.test_r0198_migrations import R0198MigrationTests
from library.tests.test_upload_history import _History
from updatecenter.management.commands.updatecenter_probe import _classify_operation

BEFORE, AFTER = [("library", "0126_rotation_policy_new_music")], [("library", "0127_default_weight_two")]


class Files(_Library):
    def test_commands(self):
        make(self.path)
        for leave in (False, True):
            other = self.path.with_name(f"sync{leave}.flac")
            make(other)
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(sync_track_file(str(other), leave_analysis=leave)[0].rotation_weight, 2)
        self.import_all()
        self.assertEqual(Track.objects.get(filename="song.flac").rotation_weight, 2)

    def import_all(self):
        with self.captureOnCommitCallbacks(execute=True):
            call_command("import_songs", str(self.root), stdout=StringIO(), stderr=StringIO())

    def test_a_weight_stays_through_reimport_sync_and_other_audio(self):
        make(self.path)
        self.import_all()
        for weight in range(6):
            Track.objects.update(rotation_weight=weight)
            self.import_all()                                                     # unchanged
            sync_track_file(str(self.path))
            shutil.move(make(self.dir / "new" / "song.flac", tone=500 + 50 * weight), self.path)
            (sync_track_file(str(self.path)) if weight % 2 else self.import_all())  # another recording
            self.assertEqual(Track.objects.get().rotation_weight, weight)

    def test_a_cd_rip(self):
        job = CDRipJob.objects.create(device="/dev/none", staging_dir=str(self.dir / "rip"), category=self.category, album_meta={
            "album_title": "Disc", "album_artist": "Somebody", "tracks": [{"position": 1, "title": "One"}]})
        ripped = make(self.dir / "disc" / "01. One.flac")

        def whipper(args, **_):
            shutil.copy(ripped, args[args.index("-O") + 1])
            return SimpleNamespace(pid=1, returncode=0, stdout=StringIO(""), wait=lambda: 0)
        with patch.object(cd_rip_run.subprocess, "Popen", whipper):
            call_command("cd_rip_run", str(job.pk), stdout=StringIO())
        self.assertEqual(Track.objects.get().rotation_weight, 2)


class Upload(_History):
    def test_a_browser_upload_and_its_promotion(self):
        RotationPolicy.objects.update_or_create(pk=1, defaults={"promotion": "weighted"})
        track = self.imported("song.flac")
        self.assertEqual(track.rotation_weight, 2)
        with self.captureOnCommitCallbacks(execute=True):
            track.ready2air = True
            track.save()
        self.assertTrue(NewMusicTrack.objects.filter(track=track).exists())        # promotion knows nothing of the weight


class Registration(_Registration, TestCase):
    def test_an_unregistered_file(self):
        self.audio("Found/New one.flac", title="New one", artist="Somebody")
        self.scanned()
        self.register("Found/New one.flac", category=self.pop.pk)
        self.assertEqual(Track.objects.get(filename="New one.flac").rotation_weight, 2)


class Policy(TestCase):
    def test_two_is_neutral_and_the_scale_is_unchanged(self):
        self.assertEqual(rotation_policy.DEFAULT_MULTIPLIERS, (0.25, 0.5, 1.0, 1.5, 3.0, 6.0))
        self.assertEqual(rotation_policy.DEFAULT_MULTIPLIERS[Track().rotation_weight], 1.0)
        self.assertEqual(rotation_policy.LEGACY_MULTIPLIERS[Track().rotation_weight], 1.0)


class Migration(TransactionTestCase):
    migrate = R0198MigrationTests.migrate

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        self.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_no_existing_track_changes(self):
        old = self.migrate(BEFORE)
        get = lambda name: old.get_model("library", name).objects                  # noqa: E731
        category = get("Category").create(code="MIG", name="M", kind=get("CategoryKind").create(code="mig", name="M"))
        artist = get("Artist").create(name="M")
        rows = [get("Track").create(filepath=f"/tmp/w{n}", filename=f"w{n}", title=f"{n}", artist=artist, category=category, rotation_weight=n)
                for n in range(6)]
        rows.append(get("Track").create(filepath="/tmp/wd", filename="wd", title="d", artist=artist, category=category))
        self.assertEqual(rows[-1].rotation_weight, 3)                              # the former default
        before = list(get("Track").order_by("pk").values())
        self.migrate(AFTER)
        self.assertEqual(list(Track.objects.order_by("pk").values()), before)
        get("Track").create(filepath="/tmp/wo", filename="wo", title="o", artist=artist, category=category)     # by r0198's code
        self.assertEqual(Track.objects.get(filename="wo").rotation_weight, 3)

    def test_it_writes_nothing_and_one_operation_needs_a_review(self):
        """Django keeps a default in the code, so the database does nothing. The Update Center cannot tell that from the operation and
        asks for a reviewed authorization, as for every changed default."""
        loader = MigrationExecutor(connection).loader
        state = loader.project_state(AFTER, at_end=False)
        migration = loader.get_migration(*AFTER[0])
        with connection.schema_editor(collect_sql=True) as editor:
            migration.apply(state.clone(), editor, collect_sql=True)
        self.assertEqual([line for line in editor.collected_sql if not line.startswith("--")], [])
        found = {}
        for operation in migration.operations:
            before = state.clone()
            operation.state_forwards("library", state)
            found[operation.name] = _classify_operation(operation, app_label="library", before_state=before, after_state=state)["classification"]
        self.assertEqual(found, {"weight_2": "additive", "weight_3": "additive", "rotation_weight": "manual"})
