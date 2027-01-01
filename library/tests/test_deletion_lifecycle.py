"""What happens between the deletion of a Track and the removal of its file (r0197, review findings B1 to B5; docs/TRACK_DELETION.md).

Synthetic files in per-test folders and real commits."""
import os
import shutil
import threading
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from library.management.commands import sync_track_file as command
from library.models import DeletedTrackFile, Track, TrackIntegrityCheck
from library.services import audio_identity, cue_markers, media_import, media_review, track_deletion, waveform_cache
from library.tests.test_analysis_jobs_r7 import _Jobs
from library.tests.test_analyzer_admission import _Lock
from library.tests.test_deleted_track_files import _Notes, on_record
from library.tests.test_upload_history import RestoresOverContentTypes
from library.tests.test_waveform_integrity_package_b import _audio

S = DeletedTrackFile.State


class _Managed(_Lock, _Jobs):
    def setUp(self):
        super().setUp()
        self.updater()
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.media)))
        self.enterContext(patch.object(command, "LOCK_PATIENCE_SECONDS", 0.1))
        (self.media / "WAVETEST").mkdir()

    def put(self, name="show.flac", **audio):
        return _audio(self.media / "WAVETEST" / name, **audio)

    def damaged(self, name="show.flac"):
        path = self.put(name, freq=700, seconds=3.6)
        path.write_bytes(path.read_bytes()[:-9000])
        return path


class ImportRaceTests(_Managed):
    """B1."""

    def imported(self):
        said = StringIO()
        call_command("import_songs", str(self.media), stdout=said, stderr=said)
        return said.getvalue()

    def test_a_track_deleted_while_an_import_reads_its_file_does_not_come_back(self):
        for update in (False, True):
            with self.subTest(update=update):
                path = self.put(f"race-{update}.flac")
                self.imported()
                track = Track.objects.get(filepath=str(path))
                if update:
                    self.hold.touch()
                name = "read_only" if update else "read"
                real = getattr(media_import, name)

                def read(target, *args):
                    found = real(target, *args)
                    if Path(target) == path:
                        track_deletion.delete_track(Track.objects.get(pk=track.pk), remove_source=True, requested_by="operator")
                    return found
                with patch.object(media_import, name, side_effect=read):
                    said = self.imported()
                self.assertTrue(path.exists(), "the one-minute rule")
                self.assertFalse(Track.objects.filter(filepath=str(path)).exists())
                self.assertIn(f"it was to be deleted with Track {track.pk}", said)
                self.assertEqual(DeletedTrackFile.objects.get(filepath=str(path)).state, S.PENDING)


class DeferredSyncTests(_Managed):
    """B5: without the analyzer's lock the file is validated first."""

    def sync(self, path):
        call_command("sync_track_file", str(path), stdout=StringIO())
        return Track.objects.get(filepath=str(path))

    def facts(self, track):
        return Track.objects.values_list("ready2air", "cue_in_seconds", "next_start_seconds", "cue_out_seconds").get(pk=track.pk)

    def test_a_new_file_that_does_not_decode_is_not_ready(self):
        self.hold.touch()
        path = self.damaged()
        with self.assertRaisesRegex(CommandError, "analysis failed"):
            self.sync(path)
        track = Track.objects.get(filepath=str(path))
        self.assertEqual(self.facts(track), (False, 0.0, None, None))
        self.assertTrue(TrackIntegrityCheck.objects.filter(track=track).exists(), "Media review lists it")

    def test_damaged_audio_in_the_place_of_good_audio(self):
        for ready in (True, False):
            with self.subTest(ready=ready):
                track = self.sync(self.put(f"{ready}.flac"))
                self.assertGreater(track.next_start_seconds, 1)
                Track.objects.filter(pk=track.pk).update(ready2air=ready)
                self.damaged(f"{ready}.flac")
                self.hold.touch()
                with self.assertRaises(CommandError):
                    self.sync(track.filepath)
                self.assertEqual(self.facts(track), (False, 0.0, None, None))
                self.hold.unlink()
                # the next good delivery is in service again
                self.put(f"{ready}.flac", freq=500)
                self.assertTrue(self.sync(track.filepath).ready2air)

    def refused(self, path, *, update):
        """The command with or without the analyzer's lock, for a file that does not decode."""
        (self.hold.touch if update else lambda: self.hold.unlink(missing_ok=True))()
        try:
            with self.assertRaises(CommandError) as caught:
                self.sync(path)
        finally:
            self.hold.unlink(missing_ok=True)
        return str(caught.exception)

    def examined(self, path):
        """Damaged, and looked at by the background analyzer."""
        self.refused(path, update=True)
        self.run_worker()
        track = Track.objects.get(filepath=str(path))
        check = TrackIntegrityCheck.objects.get(track=track)
        self.assertEqual((check.state, audio_identity.same_witness(check.source, audio_identity.stat_source(path))), ("done", True))
        return track

    def accept(self, track, *, ready):
        """Accept As-Is, as on the page, with a cue point of the operator's. Accepting leaves Ready to Air as it is."""
        Track.objects.filter(pk=track.pk).update(ready2air=ready)
        track.refresh_from_db()
        done = cue_markers.operator_edit(track.pk, expected_revision=track.cue_marker_revision, user=self.user,
                                         values={"next_start_seconds": 1.7})
        self.assertTrue(done.ok, done.error)
        media_review.decide(track.pk, "accept", user=self.user, token=media_review.describe(track.pk)["token"], reason="as it is")
        self.assertEqual((self.facts(track)[0], self.facts(track)[2], media_review.describe(track.pk)["state"]), (ready, 1.7, "accepted"))

    def ways(self):
        return [(update, ready, f"{update}-{ready}.flac") for update in (False, True) for ready in (False, True)]

    def test_an_accepted_recording_keeps_its_readiness_and_cue_points(self):
        """D1. Accepting a damaged recording is not approving it for the air."""
        for update, ready, name in self.ways():
            with self.subTest(update=update, ready=ready):
                path = self.damaged(name)
                track = self.examined(path)
                self.accept(track, ready=ready)
                before = self.facts(track)
                for _ in range(2):
                    self.assertIn("accepted", self.refused(path, update=update))
                    self.assertEqual(self.facts(track), before)
                    self.assertEqual(media_review.describe(track.pk)["state"], "accepted")
                self.run_worker()
                self.assertEqual(self.facts(track), before)
                # the acceptance was for that recording, not for the next one
                self.put(name, freq=300, seconds=3.1)
                path.write_bytes(path.read_bytes()[:-9000])
                self.refused(path, update=update)
                self.assertEqual(self.facts(track), (False, 0.0, None, None))
                # and a clean delivery is admitted as ever
                self.put(name, freq=500)
                (self.hold.touch if update else lambda: None)()
                self.assertTrue(self.sync(path).ready2air)
                self.hold.unlink(missing_ok=True)

    def test_an_accepted_recording_that_decodes_keeps_them_too(self):
        """Damaged, because there is less audio than its own header states."""
        for update, ready, name in self.ways():
            with self.subTest(update=update, ready=ready):
                path = self.put(name)
                data = bytearray(path.read_bytes())
                data[22:26] = (int.from_bytes(data[22:26]) + 44100).to_bytes(4)          # STREAMINFO, total samples
                path.write_bytes(data)
                track = self.sync(path)
                self.assertIn("flac_mismatch", {f["code"] for f in media_review.describe(track.pk)["findings"]})
                self.accept(track, ready=ready)
                before = self.facts(track)
                (self.hold.touch if update else lambda: None)()
                self.sync(path)
                self.hold.unlink(missing_ok=True)
                self.assertEqual(self.facts(track), before)
                self.run_worker()
                self.assertEqual(self.facts(track), before)
                self.assertEqual(media_review.describe(track.pk)["state"], "accepted")

    def test_a_decoder_that_cannot_work_says_nothing_about_the_file(self):
        from library.management.commands import import_songs
        from library.services import stereo_analysis
        for update, ready, name in self.ways():
            with self.subTest(update=update, ready=ready):
                path = self.damaged(name)
                track = self.examined(path)
                self.accept(track, ready=ready)
                before = self.facts(track)
                with patch.object(stereo_analysis, "analyze", side_effect=stereo_analysis.AnalysisFailed("no time", "time_limit")), \
                        patch.object(import_songs.audio_identity, "compute_fd_or_none", return_value=(None, "ffmpeg unavailable")):
                    self.refused(path, update=update)
                self.assertEqual(self.facts(track), before)
        path = self.put("new.flac")
        self.hold.touch()
        with patch.object(import_songs.audio_identity, "compute_fd_or_none", return_value=(None, "ffmpeg unavailable")):
            self.assertIn("says nothing about the file", self.refused(path, update=True))
        track = Track.objects.get(filepath=str(path))
        self.assertFalse(track.ready2air, "nobody has validated it")
        self.assertNotIn("refused", {f["code"] for f in media_review.describe(track.pk)["findings"]})

    def test_a_finished_check_is_not_an_acceptance(self):
        for name, report in (("damaged", None), ("clean", {"status": "INSPECTED", "findings": []})):
            for update in (True, False):
                with self.subTest(name, update=update):
                    path = self.damaged(f"{name}-{update}.flac")
                    track = self.examined(path)
                    if report is not None:               # it found nothing wrong, and the file fails to decode afterwards
                        TrackIntegrityCheck.objects.filter(track=track).update(report=report)
                    Track.objects.filter(pk=track.pk).update(ready2air=True)
                    self.refused(path, update=update)
                    self.assertEqual(self.facts(track), (False, 0.0, None, None))

    def test_a_hold_is_not_an_acceptance(self):
        path = self.damaged()
        track = self.examined(path)
        media_review.decide(track.pk, "hold", user=self.user, token=media_review.describe(track.pk)["token"], need="replace")
        self.refused(path, update=True)
        self.assertFalse(self.facts(track)[0])

    def test_with_the_lock_damaged_audio_is_not_ready_either(self):
        track = self.sync(self.put())
        self.assertGreater(track.next_start_seconds, 1)
        path = self.damaged()
        self.assertIn(f"Track row synced (id={track.pk}) but analysis failed", self.refused(path, update=False))
        self.assertEqual(self.facts(track), (False, 0.0, None, None))
        self.assertTrue(TrackIntegrityCheck.objects.filter(track=track).exists(), "Media review lists it")
        self.put(freq=500)
        again = self.sync(path)
        self.assertEqual((again.ready2air, again.next_start_seconds > 1), (True, True))

    def test_with_the_lock_a_failure_that_says_nothing_about_the_file_withdraws_nothing(self):
        from library.services import stereo_analysis
        track = self.sync(self.put())
        before = self.facts(track)
        for code in ("time_limit", "operational", "unreadable"):
            with self.subTest(code), patch.object(stereo_analysis, "analyze", side_effect=stereo_analysis.AnalysisFailed("no", code)):
                self.refused(Path(track.filepath), update=False)
                self.assertEqual(self.facts(track), before)

    def test_a_file_that_changes_while_it_is_validated_is_not_registered(self):
        from library.management.commands import import_songs
        real = import_songs.read_decodable

        def read(path, *args):
            found = real(path, *args)
            os.utime(path)
            return found
        self.hold.touch()
        path = self.put()
        with patch.object(import_songs, "read_decodable", side_effect=read), self.assertRaisesRegex(CommandError, "no Track was registered"):
            self.sync(path)
        self.assertFalse(Track.objects.filter(filepath=str(path)).exists())

    def test_nobody_sees_the_track_ready_before_the_file_was_read(self):
        from library.management.commands import import_songs
        real, seen = import_songs.read_decodable, []

        def read(path, *args):
            seen.append(Track.objects.filter(filepath=str(path), ready2air=True).exists())
            return real(path, *args)
        self.hold.touch()
        with patch.object(import_songs, "read_decodable", side_effect=read):
            self.assertTrue(self.sync(self.put()).ready2air)
        self.assertEqual(seen, [False])


class CleanupLifecycleTests(RestoresOverContentTypes, _Notes, TransactionTestCase):
    def left(self):
        return self.client.get("/api/tracks/reconciliation/").json()

    # B2
    def test_keep_between_the_commit_and_the_first_removal(self):
        track = self.track("kept")
        with transaction.atomic():
            transaction.on_commit(lambda: self.assertTrue(track_deletion.decide(self.note().pk, keep=True, by="guard-op")))
            cleanup = track_deletion.delete_track(track, remove_source=True)
        self.assertTrue(Path(track.filepath).exists())
        self.assertEqual((self.note().state, self.note().outcome), (S.DONE, "kept"))
        self.assertEqual(cleanup.outcome, "retained")

    def test_keep_waits_for_a_removal_that_is_under_way(self):
        """Both lock the note's row, so one of them is first. Here the removal is, and Keep says that it came too late."""
        track, answers = self.track("raced"), []

        def keep():
            try:
                answers.append(track_deletion.decide(DeletedTrackFile.objects.get().pk, keep=True, by="guard-op"))
            finally:
                connections.close_all()
        real = track_deletion._remove

        def remove(*args, **kwargs):
            thread = threading.Thread(target=keep)
            thread.start()
            thread.join(0.5)
            self.assertTrue(thread.is_alive(), "it waits")
            self.addCleanup(thread.join)
            self.thread = thread
            return real(*args, **kwargs)
        with patch.object(track_deletion, "_remove", side_effect=remove):
            self.assertEqual(self.delete(track).outcome, "deleted")
        self.thread.join()
        self.assertEqual((answers, self.note().outcome), ([False], "removed"))

    def test_keep_ends_every_deletion_of_that_file(self):
        """Deleted, registered again and deleted again, all before the first retry."""
        track = self.track("twice deleted")
        with self.recent():
            self.delete(track)
            again = Track.objects.create(title="again", artist=self.artist, category=self.category, filepath=track.filepath,
                                         filename="x.flac")
            self.delete(again)
        self.assertEqual(DeletedTrackFile.objects.filter(state=S.PENDING).count(), 2)
        self.assertTrue(track_deletion.decide(DeletedTrackFile.objects.latest("pk").pk, keep=True, by="guard-op"))
        self.later()
        self.assertTrue(Path(track.filepath).exists())

    # B3
    def test_a_file_of_another_part_of_the_system_is_never_removed(self):
        for rel in (f"UrgentPA/am-{'a' * 32}.flac", f"spoken-{'b' * 32}.flac"):
            with self.subTest(rel):
                path = self.library / rel
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(b"theirs")
                result = track_deletion.remove_unregistered_source(path)
                self.assertTrue(path.exists())
                self.assertEqual((result.outcome, DeletedTrackFile.objects.latest("pk").state), ("retained", S.ATTENTION))

    def test_a_file_with_a_second_name_is_kept(self):
        track = self.track("linked")
        os.link(track.filepath, self.root / "second name")
        cleanup = self.delete(track)
        self.assertEqual((cleanup.outcome, cleanup.status), ("retained", "retained_shared"))
        self.assertTrue(Path(track.filepath).exists())

    def test_ownership_is_asked_again_at_every_try(self):
        """The file was nobody's when its Track was deleted."""
        for outcome, owner in (("removed", ""), ("retained_managed", "a newer part of the system")):
            with self.subTest(outcome):
                track = self.track(f"claimed {outcome}")
                with self.recent():
                    self.delete(track)
                with patch.object(track_deletion, "_owner", return_value=owner):
                    self.later()
                self.assertEqual(DeletedTrackFile.objects.latest("pk").outcome, outcome)
                self.assertEqual(Path(track.filepath).exists(), bool(owner))

    def test_the_file_of_a_deleted_spoken_track_goes_with_it(self):
        """Deleting it gives up the projection (docs/SPOKEN_CONTENT.md), so this owner does not stand in the way."""
        track = self.track(f"spoken-{'c' * 32}")
        self.assertEqual(self.delete(track).outcome, "deleted")
        self.assertFalse(Path(track.filepath).exists())

    def test_a_program_that_owns_the_file_may_recall_it_with_a_second_name(self):
        track = self.track("recalled")
        os.link(track.filepath, self.root / "second name")
        call_command("remove_track_file", track.filepath, stdout=StringIO())
        self.assertFalse(Path(track.filepath).exists())
        self.assertTrue((self.root / "second name").exists())

    # B4
    def test_absence_counts_only_on_the_device_the_file_was_on(self):
        path = self.library / "x.flac"
        path.write_bytes(b"x")
        witness = track_deletion.source_witness(path)
        path.unlink()
        self.assertTrue(track_deletion._confirmed_absent(path, witness))
        self.assertFalse(track_deletion._confirmed_absent(path, (witness[0] + 1, *witness[1:])))

    # B4
    def unmount(self):
        self.library.rename(self.root / "disk")
        self.library.mkdir()

    def mount(self):
        self.library.rmdir()
        (self.root / "disk").rename(self.library)

    def test_a_disk_that_is_away_is_not_a_file_that_is_gone(self):
        track = self.track("away")
        with self.recent():
            self.delete(track)
        self.unmount()
        for _ in range(8):
            self.later()
            track_deletion.tidy()
        self.assertNotEqual(self.note().state, S.DONE)
        self.assertEqual([row["track_id"] for row in self.left()["left"]], [track.pk])
        self.mount()
        track_deletion.tidy()
        track_deletion.run_due()
        self.assertFalse(Path(track.filepath).exists())
        self.assertEqual((self.note().state, self.note().outcome), (S.DONE, "removed"))

    def test_a_track_deleted_while_the_disk_is_away(self):
        track = self.track("deleted away")
        self.unmount()
        cleanup, _ = track_deletion.delete_track(track, remove_source=True), None
        self.assertEqual(cleanup.outcome, "pending")
        self.assertNotEqual(self.note().state, S.DONE)
        self.mount()
        said = StringIO()
        call_command("import_songs", str(self.library), stdout=said, stderr=said)
        self.assertFalse(Track.objects.filter(filepath=track.filepath).exists(), said.getvalue())
        track_deletion.tidy()
        track_deletion.run_due()
        self.assertTrue(Path(track.filepath).exists(), "nobody saw which file it was")
        self.assertEqual(self.note().state, S.ATTENTION)

    def other_number(self, **note):
        """The disk is back under another device number: what was noted of the file names the earlier one."""
        row = DeletedTrackFile.objects.get(**note)
        DeletedTrackFile.objects.filter(pk=row.pk).update(witness=[row.witness[0] + 1, *row.witness[1:]])

    def imported(self):
        said = StringIO()
        call_command("import_songs", str(self.library), stdout=said, stderr=said)
        return said.getvalue()

    def real_track(self, name):
        """One that an import could register."""
        track = self.track(name)
        _audio(Path(track.filepath))
        os.utime(track.filepath, (1_700_000_000,) * 2)
        return track

    def test_a_disk_that_is_away_with_something_else_in_its_folder(self):
        """Files in the mount point itself. The Track was deleted while the disk was away, so nobody saw its file."""
        track = self.real_track("nonempty")
        pk = track.pk
        self.unmount()
        (self.library / "written while it was away").write_bytes(b"x")
        cleanup = track_deletion.delete_track(track, remove_source=True)
        self.assertEqual((cleanup.outcome, cleanup.status), ("pending", "retained_storage"))
        for _ in range(3):
            self.later()
            track_deletion.tidy()
        self.assertEqual([row["track_id"] for row in self.left()["left"]], [pk])
        (self.library / "written while it was away").unlink()
        self.mount()
        self.assertIn("to be deleted", self.imported())
        self.assertFalse(Track.objects.filter(filepath=track.filepath).exists())
        self.assertTrue(track_deletion.decide(self.note().pk, keep=True, by="guard-op"))
        self.imported()
        self.assertTrue(Track.objects.filter(filepath=track.filepath).exists(), "kept, so it may be imported")

    def test_a_disk_within_the_library_that_is_away(self):
        """Only one folder of the Library is on it; everything else is there."""
        (self.library / "other.flac").write_bytes(b"x")
        for known in (True, False):
            with self.subTest(known=known):
                mount = self.library / f"DISK-{known}"
                mount.mkdir()
                track = self.track(f"nested {known}")
                path = mount / "song.flac"
                Path(track.filepath).rename(path)
                Track.objects.filter(pk=track.pk).update(filepath=str(path))
                track.refresh_from_db()
                pk = track.pk
                if known:
                    with self.recent():
                        self.delete(track)
                    self.other_number(deleted_track_id=pk)             # the folder left behind is on the Library's own disk
                    mount.rename(self.root / f"away-{known}")
                else:
                    mount.rename(self.root / f"away-{known}")
                    track_deletion.delete_track(track, remove_source=True)
                for folder in (False, True):
                    if folder:
                        mount.mkdir()
                    self.later()
                    track_deletion.tidy()
                    self.assertNotEqual(DeletedTrackFile.objects.get(deleted_track_id=pk).state, S.DONE)

    def test_a_disk_that_comes_back_under_another_number(self):
        track = self.real_track("renumbered")
        with self.recent():
            self.delete(track)
        self.other_number()
        for _ in range(8):
            self.assertIn("to be deleted", self.imported())
            self.later()
            track_deletion.tidy()
        self.assertFalse(Track.objects.filter(filepath=track.filepath).exists())
        self.assertTrue(Path(track.filepath).exists(), "never removed on a guess")
        self.assertEqual((self.note().state, self.note().outcome), (S.ATTENTION, "retained_unverified"))
        [row] = self.left()["left"]
        self.assertTrue(track_deletion.decide(row["id"], keep=True, by="guard-op"))
        self.imported()
        self.assertTrue(Track.objects.filter(filepath=track.filepath).exists())

    def test_a_new_delivery_in_its_place_is_registered(self):
        for other in (False, True):
            with self.subTest(other_number=other):
                track = self.real_track(f"delivered {other}")
                with self.recent():
                    self.delete(track)
                if other:
                    self.other_number(deleted_track_id=track.pk)
                _audio(Path(track.filepath), freq=700, seconds=3.6)
                self.imported()
                self.assertTrue(Track.objects.filter(filepath=track.filepath).exists())
                self.later()
                self.assertTrue(Path(track.filepath).exists())

    def test_a_missing_file_is_settled_where_its_storage_is_on_record(self):
        """An analysis recorded the device of the Track's file; that device is there, and the file is not."""
        for off, outcome, state in ((0, "missing", S.DONE), (1, "pending", S.PENDING)):
            with self.subTest(off=off):
                track = self.track(f"missing {off}")
                pk, source = track.pk, audio_identity.stat_source(track.filepath)
                on_record(track)
                TrackIntegrityCheck.objects.update(source={**source, "dev": source["dev"] + off})
                Path(track.filepath).unlink()
                (self.library / "another").write_bytes(b"x")
                self.assertEqual(self.delete(track).outcome, outcome)
                self.assertEqual(DeletedTrackFile.objects.get(deleted_track_id=pk).state, state)

    def test_a_file_that_is_really_gone_is_settled(self):
        track, folder = self.track("gone"), self.library / "GUARD"
        folder.mkdir()
        path = folder / "gone.flac"
        Path(track.filepath).rename(path)
        Track.objects.filter(pk=track.pk).update(filepath=str(path))
        track.refresh_from_db()
        with self.recent():
            self.delete(track)
        shutil.rmtree(folder)
        self.later()
        self.assertEqual((self.note().state, self.note().outcome), (S.DONE, "missing"))

    def test_a_recall_says_that_the_storage_is_not_certain(self):
        track = self.track("recalled away")
        Path(track.filepath).unlink()
        with self.assertRaisesRegex(CommandError, "not certain that its storage is"):
            call_command("remove_track_file", track.filepath, stdout=StringIO())
        self.assertEqual(self.note().state, S.PENDING)

    # the smaller findings
    def test_more_than_five_hundred_can_all_be_dealt_with(self):
        folder, rows = self.library / "many", []
        folder.mkdir()
        for number in range(520):
            path = folder / f"{number}.flac"
            path.write_bytes(b"x")
            rows.append(DeletedTrackFile(state=S.ATTENTION, outcome="failed", filepath=str(path), created_at=timezone.now(),
                                         deleted_track_id=number + 1, witness=list(track_deletion.source_witness(path))))
        DeletedTrackFile.objects.bulk_create(rows)
        self.assertEqual(self.left()["left_total"], 520)
        for row in (rows[0], rows[-1]):
            answer = self.client.post("/api/tracks/reconciliation/left/", {"id": row.pk, "action": "keep"}, content_type="application/json")
            self.assertEqual(answer.status_code, 200, answer.content)
        self.assertEqual(self.left()["left_total"], 518)

    def test_a_waveform_that_could_not_be_removed_is_not_forgotten(self):
        track = self.track("wave")
        wave = Path(track.waveform_path)
        with patch.object(waveform_cache, "remove", side_effect=PermissionError("no")):
            cleanup = self.delete(track)
            self.assertEqual(cleanup.outcome, "deleted")
            self.assertIn("waveform", cleanup.message)
            [row] = self.left()["left"]
            self.assertIn("waveform", row["reason"])
            self.assertEqual(self.note().state, S.PENDING)
        self.later()
        self.assertFalse(wave.exists())
        self.assertEqual((self.note().state, self.note().outcome), (S.DONE, "removed"))
