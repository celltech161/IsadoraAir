"""The findings of the r0190 engineering review (docs/TRACK_SPLITTING.md): schedule and reference protection, the identity of
the recording, bounded ffmpeg processes, and what is recorded after a split. Generated audio, real ffmpeg and real
PostgreSQL commits in per-test temporary directories; a stand-in ffmpeg for the faults. No station media, database or
service is touched."""
import os
import shutil
import signal
import stat
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone

from library.models import (LogItem, MediaRemediation, PlayEvent, Playlist, PlaylistItem, PlaylistLog, Rotation, RotationSlot,
                            Track, TrackIntegrityCheck, TrackPlaybackCheck, UploadItem, UploadSession, VoiceTrack)
from library.services import (flac_split, media_publication as mp, media_review, track_split, upload_history)
from library.tests import test_track_split_safety as safety
from library.tests.test_track_split import RATE, generate, pcm
from webrequests.models import SongRequest


def log_row(track, when, *, log_at=None, position=0, played=False):
    """A log entry for ``track`` at ``when``, in the log of the hour of ``log_at`` (or of ``when``)."""
    local = timezone.localtime(log_at or when)
    log, _ = PlaylistLog.objects.get_or_create(date=local.date(), hour=local.hour, defaults={"status": "approved"})
    return LogItem.objects.create(playlist_log=log, position=position, track=track, scheduled_time=when,
                                  played_at=when if played else None, track_title=track.title, track_artist=track.artist.name)


def playlist(track):
    mix = Playlist.objects.create(name=f"Mix {track.pk}")
    PlaylistItem.objects.create(playlist=mix, track=track, position=0)


def rotation(track):
    wheel = Rotation.objects.create(name=f"Wheel {track.pk}")
    RotationSlot.objects.create(rotation=wheel, position=0, track=track)


def request_of(track):
    SongRequest.objects.create(external_request_id=f"r{track.pk}", track=track, status="pending", submitted_at=timezone.now())


def voicetrack(track):
    VoiceTrack.objects.create(track=track, position="intro", filepath="/nowhere.flac", duration_seconds=2)


def later(track):
    log_row(track, timezone.now() + timedelta(days=1))


#: Uses a Track can get while its parts wait, none of which forbids keeping the Track with the first part.
NEW_USES = (("playlist", playlist), ("rotation", rotation), ("request", request_of), ("voicetrack", voicetrack),
            ("log", later))


class _Findings(safety._Safety):
    def confirm(self, track):
        """What the operator sends after looking at the page again."""
        op = self.state(track)["operation"]
        return self.apply(track, op, confirm_references=True)


class DependencyTests(_Findings, TransactionTestCase):
    def assertNeitherRefused(self, track, told="scheduled in a log"):
        response = self.send(track, self.plan(track, keep="new"))
        self.assertEqual(response.status_code, 409, response.json())
        self.assertIn(told, response.json()["error"])
        self.assertFalse(MediaRemediation.objects.exists())

    def test_an_overdue_row_of_this_hour_that_has_not_played_counts(self):
        track = self.track()
        now = timezone.now()
        log_row(track, now - timedelta(minutes=5), log_at=now)
        self.assertEqual(self.state(track)["dependencies"]["upcoming"], 1)
        self.assertNeitherRefused(track)

    def test_a_row_of_the_active_log_of_an_earlier_hour_counts(self):
        track = self.track()
        then = timezone.now() - timedelta(hours=3)
        row = log_row(track, then)
        self.assertEqual(self.state(track)["dependencies"]["upcoming"], 0, "an old log that is not active never plays")
        self.engine["log_id"] = row.playlist_log_id
        self.assertEqual(self.state(track)["dependencies"]["upcoming"], 1)
        self.assertNeitherRefused(track)

    def test_a_queued_track_is_still_required(self):
        track = self.track()
        self.engine["queue"] = [{"track_id": track.pk}]
        self.assertNeitherRefused(track, "queue")

    def test_a_use_added_while_the_parts_wait_needs_another_confirmation(self):
        for name, add in NEW_USES:
            with self.subTest(name):
                track = self.track(name=f"{name}.flac")
                op = self.staged(track)
                original, count = Path(track.filepath).read_bytes(), Track.objects.count()
                add(track)
                response = self.apply(track, self.state(track)["operation"])
                self.assertEqual(response.status_code, 409, response.json())
                self.assertIn("uses", response.json()["error"].lower())
                self.assertEqual((Path(track.filepath).read_bytes(), Track.objects.count()), (original, count))
                self.assertEqual(MediaRemediation.objects.get(pk=op["id"]).state, "ready")
                self.assertTrue(self.state(track)["operation"]["changes"])
                response = self.confirm(track)
                self.assertEqual(response.status_code, 202, response.json())
                self.worker()
                self.assertEqual(MediaRemediation.objects.get(pk=op["id"]).state, "completed")

    def test_a_use_added_after_the_confirmation_stops_the_publication(self):
        for name, add in NEW_USES:
            with self.subTest(name):
                track = self.track(name=f"after-{name}.flac")
                op = self.staged(track)
                self.assertEqual(self.apply(track, op).status_code, 202)
                original, count = Path(track.filepath).read_bytes(), Track.objects.count()
                add(track)
                self.worker()
                done = MediaRemediation.objects.get(pk=op["id"])
                self.assertEqual(done.state, "ready", done.detail)
                self.assertIn("Nothing was changed", done.detail)
                self.assertEqual((Path(track.filepath).read_bytes(), Track.objects.count()), (original, count))
                self.assertEqual(self.confirm(track).status_code, 202)
                self.worker()
                self.assertEqual(MediaRemediation.objects.get(pk=op["id"]).state, "completed")

    def test_neither_is_refused_when_the_schedule_takes_the_track_while_the_parts_wait(self):
        for name, add, told in (("overdue", lambda t: log_row(t, timezone.now() - timedelta(minutes=1), log_at=timezone.now()),
                                 "scheduled in a log"),
                                ("queue", lambda t: self.engine.update(queue=[{"track_id": t.pk}]), "queue"),
                                ("playlist", playlist, "playlist"), ("rotation", rotation, "rotation")):
            with self.subTest(name):
                self.engine = {"decks": {"A": None, "B": None}, "queue": [], "log_id": None}
                track = self.track(name=f"neither-{name}.flac")
                op = self.staged(track, keep="new")
                original = Path(track.filepath).read_bytes()
                add(track)
                response = self.confirm(track)
                self.assertEqual(response.status_code, 409, response.json())
                self.assertIn(told, response.json()["error"])
                self.assertEqual(Path(track.filepath).read_bytes(), original)
                self.assertEqual(MediaRemediation.objects.get(pk=op["id"]).state, "ready")
                self.assertFalse(media_review.held_among([track.pk]))

    def test_a_split_is_applied_only_from_its_own_page(self):
        track = self.track()
        op = self.staged(track)
        response = self.client.post(f"/api/tracks/{track.pk}/remediation/", content_type="application/json",
                                    data={"action": "approve", "operation": op["id"], "token": op["token"]})
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("Split Track page", response.json()["error"])
        self.assertEqual(MediaRemediation.objects.get().state, "ready")

    def test_plays_statistics_and_a_row_that_has_played_do_not_undo_the_preparation(self):
        track = self.track()
        row = log_row(track, timezone.now() + timedelta(days=1))
        op = self.staged(track)
        now = timezone.now()
        PlayEvent.objects.create(track=track, started_at=now - timedelta(hours=1), ended_at=now - timedelta(minutes=50),
                                 track_title=track.title, track_artist=track.artist.name)
        Track.objects.filter(pk=track.pk).update(play_count=7, last_played_at=now - timedelta(hours=1))
        LogItem.objects.filter(pk=row.pk).update(played_at=now - timedelta(hours=1))
        response = self.apply(track, self.state(track)["operation"])
        self.assertEqual(response.status_code, 202, response.json())
        self.worker()
        self.assertEqual(MediaRemediation.objects.get(pk=op["id"]).state, "completed")


def rewrite_in_place(path):
    """Other audio bytes in the same file: same inode, size and modification time. Only the change time tells."""
    before = os.stat(path)
    time.sleep(0.02)
    with open(path, "r+b") as handle:
        handle.seek(before.st_size // 2)
        chunk = handle.read(64)
        handle.seek(before.st_size // 2)
        handle.write(bytes(value ^ 0x5A for value in chunk))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(path)
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)


class RecordingIdentityTests(_Findings, TransactionTestCase):
    def check_refused(self, track, op, changed, rows):
        self.assertEqual(Path(track.filepath).read_bytes(), changed, "nothing else touched the file")
        self.assertEqual(list(Track.objects.order_by("pk").values("pk", "title", "filepath", "ready2air")), rows)
        folder = MediaRemediation.objects.get(pk=op["id"])
        for part in ("a", "b"):
            self.assertTrue(track_split.candidate_of(folder, part).is_file())
        self.assertEqual(self.originals(), [])
        self.assertFalse(media_review.held_among([track.pk]))

    def test_a_recording_rewritten_in_place_is_refused_whoever_keeps_the_track(self):
        for keep in ("a", "b", "new"):
            with self.subTest(keep=keep):
                track = self.track(name=f"{keep}.flac")
                op = self.staged(track, keep=keep)
                rows = list(Track.objects.order_by("pk").values("pk", "title", "filepath", "ready2air"))
                rewrite_in_place(track.filepath)
                changed = Path(track.filepath).read_bytes()
                response = self.confirm(track)
                self.assertEqual(response.status_code, 409, response.json())
                self.assertIn("changed", response.json()["error"])
                self.assertEqual(MediaRemediation.objects.get(pk=op["id"]).state, "ready")
                self.check_refused(track, op, changed, rows)

    def test_a_recording_rewritten_after_the_confirmation_is_refused(self):
        for keep in ("a", "b", "new"):
            with self.subTest(keep=keep):
                track = self.track(name=f"late-{keep}.flac")
                op = self.staged(track, keep=keep)
                self.assertEqual(self.apply(track, op).status_code, 202)
                rows = list(Track.objects.order_by("pk").values("pk", "title", "filepath", "ready2air"))
                rewrite_in_place(track.filepath)
                changed = Path(track.filepath).read_bytes()
                self.worker()
                done = MediaRemediation.objects.get(pk=op["id"])
                self.assertEqual(done.state, "ready", done.detail)
                self.check_refused(track, op, changed, rows)

    def test_a_change_time_alone_does_not_stop_the_split(self):
        for keep in ("a", "b", "new"):
            with self.subTest(keep=keep):
                track = self.track(name=f"ctime-{keep}.flac")
                op = self.staged(track, keep=keep)
                os.chmod(track.filepath, stat.S_IMODE(os.stat(track.filepath).st_mode))     # what a recovery leaves
                response = self.apply(track, self.state(track)["operation"])
                self.assertEqual(response.status_code, 202, response.json())
                self.worker()
                self.assertEqual(MediaRemediation.objects.get(pk=op["id"]).state, "completed")

    def test_a_recording_that_changes_while_it_is_compared_is_refused(self):
        track = self.track()
        op = self.staged(track, keep="new")
        os.chmod(track.filepath, stat.S_IMODE(os.stat(track.filepath).st_mode))
        real = mp._digest

        def digest_then_write(path):
            value = real(path)
            if str(path) == track.filepath:
                rewrite_in_place(path)
            return value

        token = self.state(track)["operation"]
        with patch.object(mp, "_digest", side_effect=digest_then_write):
            response = self.apply(track, token)
        self.assertEqual(response.status_code, 409, response.json())
        self.assertEqual(MediaRemediation.objects.get(pk=op["id"]).state, "ready")


#: A stand-in for ffmpeg: it does the fault named for its role and is the real one otherwise.
STAND_IN = """#!/bin/sh
echo $$ >> "{pids}"
role=decoder
case " $* " in
  *" pipe:0 "*) role=encoder ;;
  *"/check-a.flac "*|*"/check-b.flac "*) role=check ;;
esac
fault=$(cat "{faults}/$role" 2>/dev/null)
case "$fault" in
  stall) exec sleep 20 ;;
  midway) "{real}" "$@" | head -c 200000; exec sleep 20 ;;
  quit) exit 0 ;;
  fail) echo "stand-in failure" >&2; exit 1 ;;
  killed) kill -9 $$ ;;
esac
exec "{real}" "$@"
"""


class _Faulty:
    def install(self, root):
        real = shutil.which("ffmpeg")
        self.faults, self.pids = root / "faults", root / "pids"
        self.faults.mkdir()
        (root / "bin").mkdir()
        script = root / "bin" / "ffmpeg"
        script.write_text(STAND_IN.format(pids=self.pids, faults=self.faults, real=real))
        script.chmod(0o755)
        patched = patch.dict(os.environ, {"PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}"})
        patched.start()
        self.addCleanup(patched.stop)

    def fault(self, **roles):
        for old in self.faults.iterdir():
            old.unlink()
        for role, what in roles.items():
            (self.faults / role).write_text(what)
        self.pids.write_text("")

    def assertNoProcessLeft(self):
        started = [int(line) for line in self.pids.read_text().split()]
        self.assertTrue(started, "the stand-in was not used")
        for pid in started:
            with self.assertRaises(ProcessLookupError, msg=f"process {pid} is still there"):
                os.kill(pid, 0)


class BoundedProcessTests(_Faulty, SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = generate(self.root / "s.flac", [(6, 440), (3, 0), (5, 660)])
        self.install(self.root)

    def cut(self, timeout=2):
        return flac_split.split(self.source, RATE * 6, RATE * 9, self.root / "check-a.flac", self.root / "check-b.flac",
                                timeout=timeout)

    def test_every_stall_ends_at_the_deadline(self):
        for name, roles in (("decoder silent", {"decoder": "stall"}), ("decoder stops midway", {"decoder": "midway"}),
                            ("encoder takes nothing", {"encoder": "stall"}), ("check silent", {"check": "stall"}),
                            ("check stops midway", {"check": "midway"}),
                            ("all silent", {"decoder": "stall", "encoder": "stall"})):
            with self.subTest(name):
                for path in self.root.glob("check-*.flac"):
                    path.unlink()
                self.fault(**roles)
                began = time.monotonic()
                with self.assertRaisesRegex(flac_split.Unusable, "took too long"):
                    self.cut()
                self.assertLess(time.monotonic() - began, 10)
                self.assertNoProcessLeft()

    def test_a_process_that_ends_unexpectedly_is_a_failure(self):
        for role in ("decoder", "encoder", "check"):
            for fault in ("quit", "fail", "killed"):
                with self.subTest(role=role, fault=fault):
                    for path in self.root.glob("check-*.flac"):
                        path.unlink()
                    self.fault(**{role: fault})
                    with self.assertRaises(flac_split.Unusable):
                        self.cut(timeout=30)
                    self.assertNoProcessLeft()

    def test_an_interruption_stops_every_process(self):
        self.fault(decoder="stall")

        def interrupt(signum, frame):
            raise KeyboardInterrupt

        before = signal.signal(signal.SIGALRM, interrupt)
        self.addCleanup(signal.signal, signal.SIGALRM, before)
        signal.setitimer(signal.ITIMER_REAL, 1.0)
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 0)
        with self.assertRaises(KeyboardInterrupt):
            self.cut(timeout=30)
        self.assertNoProcessLeft()

    def test_the_stand_in_itself_cuts(self):
        self.fault()
        self.cut(timeout=30)
        self.assertEqual(pcm(self.root / "check-a.flac"), pcm(self.source)[:6 * RATE * 4])


class StalledWorkerTests(_Findings, TransactionTestCase):
    def test_a_stalled_decoder_fails_the_split_and_the_next_job_runs(self):
        track = self.track()
        original = Path(track.filepath).read_bytes()
        self.assertEqual(self.send(track, self.plan(track)).status_code, 202)
        with patch.object(flac_split, "TIMEOUT_SECONDS", 2), \
                patch.object(flac_split, "_decoder", lambda path, fmt, deadline: flac_split._Process(
                    ["-f", "lavfi", "-re", "-i", "anullsrc=r=44100:d=600", "-f", fmt, "pipe:1"], deadline,
                    stdin=flac_split.subprocess.DEVNULL, stdout=flac_split.subprocess.PIPE)):
            began = time.monotonic()
            self.worker()
            self.assertLess(time.monotonic() - began, 30)
        op = MediaRemediation.objects.get()
        self.assertEqual(op.state, "failed", op.detail)
        self.assertIn("took too long", op.detail)
        self.assertUntouched(track, original)
        self.private_is_empty()
        self.split(track)                                       # the worker is free for the next one


class FollowThroughTests(_Findings, TransactionTestCase):
    def assertRecorded(self, op):
        op = MediaRemediation.objects.get(pk=op.pk)
        self.assertEqual(op.state, "completed", op.detail)
        session = UploadSession.objects.get(source="split")
        self.assertEqual(sorted(session.items.values_list("track_id", "split_role")),
                         sorted((pk, "kept" if part == op.result["keep"] else "new")
                                for part, pk in op.result["tracks"].items()))
        for item in session.items.all():
            self.assertEqual(item.analysis, "complete")
            self.assertNotIn(item.condition, ("", "analyzing"))
            self.assertNotEqual(item.hidden_state, "pending")
        for pk in op.result["tracks"].values():
            self.assertEqual(TrackIntegrityCheck.objects.get(track_id=pk).state, "done")
            self.assertEqual(TrackPlaybackCheck.objects.get(track_id=pk).state, "done")
        self.assertEqual(Track.objects.count(), 3 if op.result["keep"] == "new" else 2)

    #: As the worker's lock holder dies at the ``nth`` call of ``target.attribute`` (see the safety tests).
    killed = safety.FailureTests.killed

    def approved_split(self, **kw):
        track = self.track(name=f"f{Track.objects.count()}.flac", **kw.pop("source", {}))
        op = self.staged(track, **kw)
        self.assertEqual(self.apply(track, op).status_code, 202)
        return track, op["id"]

    def checks(self):
        return tuple(list(model.objects.order_by("pk").values("pk", "requested_at"))
                     for model in (TrackIntegrityCheck, TrackPlaybackCheck))

    def assertSettled(self, done):
        """Recorded, and another run changes nothing."""
        self.assertRecorded(done)
        before = (self.checks(), list(UploadItem.objects.order_by("pk").values("pk", "created_at", "imported_at")))
        self.worker()
        self.assertEqual(UploadSession.objects.filter(source="split").count(), 1)
        self.assertEqual(UploadItem.objects.filter(session__source="split").count(), 2)
        self.assertEqual((self.checks(), list(UploadItem.objects.order_by("pk").values("pk", "created_at", "imported_at"))),
                         before)
        done.refresh_from_db()
        self.assertEqual((done.state, done.detail, done.result["followed"]), ("completed", "", True))

    def recorded_later(self, target, attribute, **kw):
        _track, pk = self.approved_split(**kw)
        with patch.object(target, attribute, side_effect=RuntimeError("not now")):
            self.worker()
        done = MediaRemediation.objects.get(pk=pk)
        self.assertEqual((done.state, done.detail), ("completed", track_split.UNFOLLOWED))
        self.worker()
        self.assertSettled(done)
        self.assertEqual(done.report["split"]["keep"], done.result["keep"])

    def test_a_report_that_could_not_be_written_is_written_later(self):
        self.recorded_later(upload_history, "register")

    def test_a_verification_that_could_not_be_requested_is_requested_later(self):
        self.recorded_later(media_review, "verify", keep="new")

    def test_the_report_dates_the_files_by_the_split_not_by_the_later_record(self):
        _track, pk = self.approved_split(keep="b")
        with patch.object(upload_history, "register", side_effect=RuntimeError("not now")):
            self.worker()
        done = MediaRemediation.objects.get(pk=pk)
        MediaRemediation.objects.filter(pk=pk).update(finished_at=done.finished_at - timedelta(days=3))
        self.worker()
        when = MediaRemediation.objects.get(pk=pk).finished_at
        session = UploadSession.objects.get(source="split")
        self.assertEqual({session.created_at, *session.items.values_list("imported_at", flat=True),
                          *session.items.values_list("created_at", flat=True)}, {when})

    def test_a_worker_killed_between_the_publication_and_what_follows_it(self):
        for name, target, attribute, before, nth in (
                ("right after the publication", track_split, "follow_through", True, 1),
                ("while the report is written", upload_history, "settle", True, 1),
                ("before the first check", media_review, "verify", True, 1),
                ("after a check was asked for, before it was noted", media_review, "verify", False, 1),
                ("between the checks", media_review, "verify", True, 2),
                ("after both checks", track_split, "_noted", False, 3)):
            with self.subTest(name):
                for track in Track.objects.all():
                    Path(track.filepath).unlink(missing_ok=True)
                Track.objects.all().delete()
                MediaRemediation.objects.all().delete()
                UploadSession.objects.all().delete()
                _track, pk = self.approved_split()
                self.killed(target, attribute, before, nth)
                done = MediaRemediation.objects.get(pk=pk)
                self.assertEqual((done.state, done.result["followed"]), ("completed", False))
                self.worker()
                self.assertSettled(done)

    def test_a_part_deleted_before_it_was_recorded_is_named_as_deleted(self):
        _track, pk = self.approved_split()
        with patch.object(track_split, "follow_through"):
            self.worker()
        done = MediaRemediation.objects.get(pk=pk)
        new = Track.objects.get(pk=done.result["tracks"]["b"])
        Path(new.filepath).unlink()
        new.delete()
        self.worker()
        done.refresh_from_db()
        self.assertEqual((done.result["followed"], done.detail), (True, ""))
        session = UploadSession.objects.get(source="split")
        self.assertEqual(list(session.items.order_by("position").values_list("result", flat=True)), ["imported", "failed"])
        self.assertEqual(TrackPlaybackCheck.objects.filter(track_id=done.result["tracks"]["a"]).count(), 1)
