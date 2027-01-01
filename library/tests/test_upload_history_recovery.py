"""What survives: a request or an analyzer that dies part way, migration 0119 over a Library in use, and the backup."""
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from library.models import Track, TrackAnalysisJob, UploadItem, UploadSession
from library.services import upload_history
from library.tests.test_upload_history import RestoresOverContentTypes, _History

BEFORE = [("library", "0118_recurring_deliveries")]
NEW_TABLES = {"library_uploadsession", "library_uploaditem",
              "library_integritycensus", "library_deletedtrackfile",                              # 0121: the way to the present schema leads over it
              "library_rotationpolicy", "library_rotationpolicycategory", "library_newmusictrack"}


def _rows(cursor) -> dict:
    """Every row of every Library table, as the database holds it."""
    cursor.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename LIKE 'library\\_%' ORDER BY 1")
    found = {}
    for (table,) in cursor.fetchall():
        cursor.execute(f'SELECT to_jsonb(t)::text FROM "{table}" t')
        found[table] = sorted(row[0] for row in cursor.fetchall())
    return found


class InterruptedWorkTests(_History):
    def test_a_request_killed_in_the_middle_is_sent_again_without_a_second_track(self):
        session = self.register(["one.flac", "two.flac"])
        files = [("one.flac", self.tone()), ("two.flac", self.tone(seconds=3))]
        real = upload_history.imported

        def killed(item, track, **kwargs):
            if item.position == 1:
                raise SystemExit("the web server was restarted")     # not an Exception: nothing tidies up after it
            real(item, track, **kwargs)
        with patch.object(upload_history, "imported", side_effect=killed), self.assertRaises(SystemExit):
            self.send(files, session=session, positions=[0, 1])
        self.assertEqual([item.result for item in UploadItem.objects.order_by("position")], ["imported", "pending"])
        self.assertEqual(Track.objects.count(), 1)
        again = self.send(files, session=session, positions=[0, 1])
        self.assertEqual([result["ok"] for result in again["results"]], [True, True])
        self.assertEqual((Track.objects.count(), UploadItem.objects.filter(result="imported").count()), (2, 2))
        # The killed request's file is left on disk, belonging to no Track; Library Reconciliation lists such files.
        owned = set(Track.objects.values_list("filepath", flat=True))
        left = [path for path in (self.library / self.category.code).iterdir() if str(path) not in owned]
        self.assertEqual(len(left), 1, left)

    def test_an_analyzer_that_dies_before_writing_the_history_is_caught_up_with(self):
        track = self.imported("caught.flac")
        real = upload_history.qualify

        def dies_after_the_job(track_id, payload=None):
            if payload is not None:                                   # the call right after a finished job
                raise SystemExit("the analyzer was restarted")
            real(track_id, payload)
        with patch.object(upload_history, "qualify", side_effect=dies_after_the_job), self.assertRaises(SystemExit):
            self.run_worker()
        self.assertEqual(TrackAnalysisJob.objects.get(track_id=track.pk).state, "completed")
        self.assertEqual(self.item(track).qualified_at, None)
        self.run_worker()                                             # the next pass finds the entry out of date
        item = self.item(track)
        self.assertEqual((item.condition, item.analysis, bool(item.qualified_at)), ("excellent", "complete", True))
        # And it is all still there for whoever opens the page next.
        other = self.client_class()
        other.force_login(self.user)
        self.assertEqual(other.get("/api/reports/uploads/").json()["rows"][0]["condition"], "excellent")


class MigrationTests(RestoresOverContentTypes, TransactionTestCase):
    serialized_rollback = True

    def test_0119_leaves_every_existing_row_as_it_was(self):
        executor = MigrationExecutor(connection)
        head = executor.loader.graph.leaf_nodes()
        executor.migrate(BEFORE)
        try:
            executor.loader.build_graph()
            old = executor.loader.project_state(BEFORE + [node for node in head if node[0] != "library"]).apps
            model = old.get_model
            kind, _ = model("library", "CategoryKind").objects.get_or_create(code="music", defaults={"name": "Music"})
            category = model("library", "Category").objects.create(code="MIG", name="Migration", kind=kind)
            artist = model("library", "Artist").objects.create(name="Before")
            now = timezone.now()
            for number, state in enumerate(("pending", "running", "done", "failed")):
                track = model("library", "Track").objects.create(
                    title=f"before {number}", artist=artist, category=category, filepath=f"/nonexistent/{number}.flac",
                    duration_seconds=12.5, ready2air=bool(number % 2))
                model("library", "TrackAnalysisJob").objects.create(track_id=track.pk, state=state, attempts=number,
                                                                    requested_at=now)
                model("library", "TrackIntegrityCheck").objects.create(track_id=track.pk, state="done",
                                                                       requested_at=now, report={"status": "inspected"})
                model("library", "MediaReview").objects.create(track_id=track.pk, decision="held", need="repair",
                                                               created_at=now, ready_before=True, ready_after=False)
            model("library", "UploadConfig").objects.update_or_create(pk=1, defaults={"max_batch_size_mb": 321})
            with connection.cursor() as cursor:
                before = _rows(cursor)
            self.assertFalse(NEW_TABLES & set(before))

            MigrationExecutor(connection).migrate(head)
            with connection.cursor() as cursor:
                after = _rows(cursor)
            self.assertEqual(set(after) - set(before), NEW_TABLES)
            self.assertEqual({table: after[table] for table in NEW_TABLES}, {table: [] for table in NEW_TABLES},
                             "nothing is made up for what was imported before")
            config = [json.loads(row) for row in after["library_uploadconfig"]]
            self.assertEqual([row.pop("hidden_track_detection") for row in config], [True])
            self.assertEqual(config, [json.loads(row) for row in before["library_uploadconfig"]])
            jobs = [json.loads(row) for row in after.pop("library_trackanalysisjob")]           # 0122 adds two columns
            self.assertEqual([(row.pop("refresh_only"), row.pop("outstanding")) for row in jobs], [(False, None)] * 4)
            self.assertEqual(jobs, [json.loads(row) for row in before["library_trackanalysisjob"]])
            for table in before:
                if table not in ("library_uploadconfig", "library_trackanalysisjob"):
                    with self.subTest(table):
                        self.assertEqual(after[table], before[table])
            self.assertEqual(len(before["library_trackanalysisjob"]), 4)
        finally:
            MigrationExecutor(connection).migrate(head)


class BackupTests(RestoresOverContentTypes, TransactionTestCase):
    """The nightly backup and the updater's checkpoint are both ``pg_dump`` in custom format."""
    serialized_rollback = True
    RESTORE_INTO = "isadoraair_dev"          # the test cluster's other, empty database

    def test_the_history_comes_back_from_the_dump(self):
        now = timezone.now()
        session = UploadSession.objects.create(source="browser", created_at=now, last_activity_at=now, selected_count=2,
                                               uploaded_by_name="operator")
        UploadItem.objects.create(session=session, position=0, created_at=now, original_filename="Ünï 'quoted'.mp3",
                                  result="imported", track_id=999999, title="deleted since", condition="needs_review",
                                  codes=["last_frame"], hidden_state="found",
                                  hidden={"spans": [{"gap_start": 1.5, "resumed_at": 9.25}]})
        UploadItem.objects.create(session=session, position=1, created_at=now, original_filename="b.txt",
                                  result="rejected", message="Unsupported file type: .txt")
        settings = connection.settings_dict
        where = ["-h", settings["HOST"], "-p", str(settings["PORT"] or 5432), "-U", settings["USER"]]
        environment = {**os.environ, "PGPASSWORD": settings["PASSWORD"]}
        with tempfile.TemporaryDirectory() as folder:
            dump = Path(folder) / "database.dump"
            subprocess.run(["pg_dump", "-Fc", *where, settings["NAME"], "-f", str(dump)], env=environment, check=True,
                           capture_output=True, timeout=300)
            restored = subprocess.run(["pg_restore", "--exit-on-error", "--no-owner", "--no-acl", *where,
                                       "-d", self.RESTORE_INTO, str(dump)], env=environment, capture_output=True,
                                      text=True, timeout=300)
            self.assertEqual(restored.returncode, 0, restored.stderr[-2000:])
            print("BACKUP dump bytes", dump.stat().st_size, flush=True)
        other = connection.Database.connect(**{**connection.get_connection_params(), "dbname": self.RESTORE_INTO})
        try:
            with other.cursor() as cursor, connection.cursor() as here:
                cursor.execute("SET TIME ZONE 'UTC'")              # as this connection has it, so times read alike
                here.execute("SET TIME ZONE 'UTC'")
                self.assertEqual(_rows(cursor), _rows(here))
                shape = ("SELECT indexdef FROM pg_indexes WHERE tablename LIKE 'library\\_upload%%' ORDER BY 1",
                         "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid::regclass::text "
                         "LIKE 'library\\_upload%%' ORDER BY 1")
                for query in shape:
                    cursor.execute(query)
                    here.execute(query)
                    theirs = cursor.fetchall()
                    self.assertTrue(theirs)
                    self.assertEqual(theirs, here.fetchall())
        finally:
            other.close()
