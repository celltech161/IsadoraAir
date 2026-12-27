"""What a Track split refuses, and what it leaves behind when it fails or is interrupted (docs/TRACK_SPLITTING.md): generated
audio, real decoders, real PostgreSQL commits and real process death, in per-test temporary directories."""
import errno
import json
import os
import signal
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError, connection, connections
from django.test import TransactionTestCase
from django.utils import timezone

from library.models import (AnalysisConfig, Category, LogItem, MediaRemediation, PlayEvent, PlaylistLog, Track, UploadSession,
                            VoiceTrack)
from library.services import (cue_markers, flac_split, media_publication as mp, media_remediation as mr, media_review,
                              track_split, waveform_cache)
from library.tests.test_track_split import RATE, _Split, generate, pcm
from webrequests.models import SongRequest

S = MediaRemediation.State


class _Safety(_Split):
    def files(self):
        return sorted(p.name for p in (self.lib / "Show").iterdir() if not p.name.startswith("."))

    def assertUntouched(self, track, original):
        self.assertEqual(Path(track.filepath).read_bytes(), original)
        self.assertEqual(Track.objects.count(), 1)
        self.assertEqual(self.files(), [Path(track.filepath).name], "no half of a split is left in the Library")
        self.assertEqual(self.originals(), [])
        self.assertFalse(UploadSession.objects.filter(source="split").exists())
        self.assertTrue(waveform_cache.validate(Track.objects.get(pk=track.pk)).trusted)

    def assertSplit(self, track, original_pcm, original):
        op = MediaRemediation.objects.get()
        self.assertEqual(op.state, "completed", op.detail)
        first, second = self.parts(op)
        self.assertEqual(Track.objects.count(), 2)
        self.assertEqual(len(self.files()), 2)
        self.assertEqual(pcm(first.filepath), original_pcm[:6 * RATE * 4])
        self.assertEqual(pcm(second.filepath), original_pcm[9 * RATE * 4:])
        self.assertEqual([p.read_bytes() for p in self.originals()], [original])
        for part in (first, second):
            self.assertTrue(waveform_cache.validate(part).trusted)
        self.assertEqual(UploadSession.objects.get(source="split").items.count(), 2)
        self.private_is_empty()

    def approved(self):
        track = self.track()
        op = self.staged(track)
        self.assertEqual(self.apply(track, op).status_code, 202)
        return track


class RefusalTests(_Safety, TransactionTestCase):
    def test_bad_boundaries_and_details_are_refused_before_anything_is_recorded(self):
        track = self.track()
        for end_a, start_b in [(-1, 9), (0, 9), (0.5, 9), (9, 6), (6, 13.5), (6, 99), (14, 14), ("6", 9), (True, 9),
                               (None, 9), (10 ** 400, 9), (float("nan"), 9), (6, float("inf"))]:
            with self.subTest(end_a=end_a, start_b=start_b):
                self.assertEqual(self.send(track, self.plan(track, end_a=end_a, start_b=start_b)).status_code, 400)
        for name, value in [("title", ""), ("artist", "  "), ("title", "x" * 300), ("year", -1), ("track_number", "3"),
                            ("category_id", 999999), ("ready2air", "yes")]:
            body = self.plan(track)
            body["portions"]["b"][name] = value
            with self.subTest(name=name, value=str(value)[:10]):
                self.assertIn(self.send(track, body).status_code, (400, 409))
        for change in ({"keep": "c"}, {"portions": {}}, {"revision": "0"}, {"fingerprint": "0"}, {"action": "nothing"}):
            with self.subTest(change=change):
                self.assertIn(self.send(track, self.plan(track, **change)).status_code, (400, 409))
        self.assertFalse(MediaRemediation.objects.exists())

    def test_new_names_never_collide_and_fit_a_file_system(self):
        track = self.track()
        body = self.plan(track, keep="new")
        for portion in body["portions"].values():
            portion.update(title="\u6b4c" * 120, artist="The Band")
        self.assertEqual(self.send(track, body).status_code, 202)
        self.worker()
        self.apply(track, self.state(track)["operation"])
        self.worker()
        first, second = self.parts(MediaRemediation.objects.get())
        self.assertNotEqual(first.filepath, second.filepath)
        self.assertTrue(all(len(Path(t.filepath).name.encode()) < 255 for t in (first, second)))

    def test_the_shortest_parts_are_one_second(self):
        track = self.track()
        self.split(track, end_a=1.0, start_b=13.0)
        first = Track.objects.get(pk=track.pk)
        self.assertAlmostEqual(first.duration_seconds, 1.0, delta=0.02)
        self.assertEqual(sorted(round(t.duration_seconds) for t in Track.objects.all()), [1, 1])

    def test_a_damaged_or_cut_off_track_cannot_be_split(self):
        track = self.track()
        path = Path(track.filepath)
        path.write_bytes(path.read_bytes()[:path.stat().st_size * 3 // 4])
        state = self.state(track)
        self.assertIn("no verified waveform", state["cannot"])
        self.assertEqual(state["suggestion"]["spans"], [])
        self.client.post(f"/api/tracks/{track.pk}/reanalyze/")
        self.worker()
        self.assertNotEqual(self.state(track)["cannot"], "", "a fresh analysis of a cut file does not make it splittable")
        self.assertEqual(self.send(track, {"action": "stage", "keep": "a"}).status_code, 409)

    def test_what_changes_after_the_parts_were_made_stops_the_apply(self):
        for name, change, told in (
                ("title", lambda t: Track.objects.filter(pk=t.pk).update(title="Renamed"), "details or cue points changed"),
                ("ready", lambda t: Track.objects.filter(pk=t.pk).update(ready2air=not t.ready2air), "details or cue points"),
                ("file", lambda t: os.utime(t.filepath, ns=(time.time_ns(), time.time_ns() + 10**9)), "changed"),
                ("deck", lambda t: self.engine.update(decks={"A": {"track_id": t.pk}, "B": None}), "playback deck"),
                ("engine", lambda t: self.engine.clear(), "cannot be confirmed"),
        ):
            with self.subTest(name):
                self.engine = {"decks": {"A": None, "B": None}, "queue": [], "log_id": None}
                track = self.track(name=f"{name}.flac")
                op = self.staged(track)
                original = Path(track.filepath).read_bytes()
                change(track)
                response = self.apply(track, op)
                self.assertEqual(response.status_code, 409, response.json())
                self.assertIn(told, response.json()["error"])
                self.assertEqual(Path(track.filepath).read_bytes(), original)
                self.assertEqual(MediaRemediation.objects.get(pk=op["id"]).state, "ready")
        self.assertEqual(Track.objects.count(), 5)

    def test_what_changes_between_approval_and_publication_stops_it_too(self):
        for name, change in (("deck", lambda t: self.engine.update(decks={"A": {"track_id": t.pk}, "B": None})),
                             ("engine", lambda t: self.engine.clear()),
                             ("title", lambda t: Track.objects.filter(pk=t.pk).update(title="Renamed")),
                             ("file", lambda t: os.utime(t.filepath, ns=(time.time_ns(), time.time_ns() + 10**9)))):
            with self.subTest(name):
                self.engine = {"decks": {"A": None, "B": None}, "queue": [], "log_id": None}
                track = self.track(name=f"{name}.flac")
                op = self.staged(track)
                self.assertEqual(self.apply(track, op).status_code, 202)
                original, count = Path(track.filepath).read_bytes(), Track.objects.count()
                files = self.files()
                change(track)
                self.worker()
                done = MediaRemediation.objects.get(pk=op["id"])
                self.assertEqual(done.state, "ready", done.detail)
                self.assertIn("Nothing was changed", done.detail)
                self.assertEqual((Path(track.filepath).read_bytes(), Track.objects.count(), self.files()),
                                 (original, count, files))

    def test_a_stale_confirmation_a_repeat_and_a_cancel(self):
        track = self.track()
        original = Path(track.filepath).read_bytes()
        op = self.staged(track)
        self.assertEqual(self.apply(track, op, token="0" * 32).status_code, 409)
        self.assertEqual(self.send(track, self.plan(track)).status_code, 409, "one split at a time")
        response = self.send(track, {"action": "cancel", "operation": op["id"]})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.apply(track, op).status_code, 409)
        self.private_is_empty()
        self.assertUntouched(track, original)
        # Cancelled while it waits to be made, and after approval.
        self.assertEqual(self.send(track, self.plan(track)).status_code, 202)
        waiting = self.state(track)["operation"]
        self.send(track, {"action": "cancel", "operation": waiting["id"]})
        self.worker()
        self.assertEqual(self.state(track)["operation"]["state"], "cancelled")
        op = self.staged(track)
        self.assertEqual(self.apply(track, op).status_code, 202)
        self.assertEqual(self.apply(track, op).status_code, 409, "approved once")
        self.assertEqual(self.send(track, {"action": "cancel", "operation": op["id"]}).status_code, 202)
        self.worker()
        self.assertUntouched(track, original)

    def test_one_operation_on_a_file_at_a_time(self):
        track = self.track()
        self.assertEqual(self.upload(track, generate(self.src / "other.flac", [(8, 500)])).status_code, 202)
        self.assertEqual(self.send(track, self.plan(track, revision=self.state(track)["revision"])).status_code, 409)
        self.send(track, {"action": "cancel", "operation": 0})
        MediaRemediation.objects.update(state=S.CANCELLED)
        self.staged(track)
        self.assertEqual(self.upload(track, generate(self.src / "more.flac", [(8, 500)])).status_code, 409)
        self.assertEqual(self.post(track, {"action": "repair"}).status_code, 409)
        deletion = self.client.delete(f"/api/tracks/{track.pk}/")
        self.assertEqual(deletion.status_code, 409)
        self.assertIn("in progress", deletion.json()["error"])

    def test_only_a_track_manager_splits(self):
        track = self.track()
        body = self.plan(track)
        self.client.logout()
        self.assertIn(self.send(track, body).status_code, (302, 401, 403))
        self.client.force_login(get_user_model().objects.create_user("plain", password="pw"))
        self.assertIn(self.send(track, body).status_code, (302, 403))
        self.assertIn(self.client.get(f"/api/tracks/{track.pk}/split/1/a/audio/").status_code, (302, 403))
        self.assertFalse(MediaRemediation.objects.exists())

    def test_what_uses_the_track_decides_which_part_may_keep_it(self):
        track = self.track()
        base = track_split.dependencies(track)
        self.assertEqual(track_split.dependency_blockers("new", base), [])
        for name, keeps in (("intro_voicetrack", {"a"}), ("outro_voicetrack", {"b"}), ("requests", {"a"}), ("cart", set()),
                            ("playlists", {"a", "b"}), ("rotations", {"a", "b"}), ("upcoming", {"a", "b"}),
                            ("scheduled_hours", {"a", "b"}), ("queued", {"a", "b"})):
            found = {**base, name: 1}
            with self.subTest(name):
                self.assertEqual({k for k in track_split.KEEP if not track_split.dependency_blockers(k, found)}, keeps)
        VoiceTrack.objects.create(track=track, position="intro", filepath="/nowhere.flac", duration_seconds=2)
        SongRequest.objects.create(external_request_id="r1", track=track, status="pending", submitted_at=timezone.now())
        response = self.send(track, self.plan(track, keep="b"))
        self.assertEqual(response.status_code, 409)
        self.assertIn("intro VoiceTrack", response.json()["error"])
        self.assertIn("listener request", response.json()["error"])
        op = self.split(track, keep="a")
        self.assertEqual(list(VoiceTrack.objects.values_list("track_id", flat=True)), [track.pk])
        self.assertEqual(list(SongRequest.objects.values_list("track_id", "status")), [(op.result["tracks"]["a"], "pending")])

    def test_history_and_the_log_are_not_rewritten(self):
        track = self.track()
        then = timezone.now() - timedelta(days=2)
        PlayEvent.objects.create(track=track, started_at=then, ended_at=then + timedelta(seconds=14), track_title=track.title,
                                 track_artist=track.artist.name)
        log = PlaylistLog.objects.create(date=(timezone.localtime() + timedelta(days=1)).date(), hour=9)
        LogItem.objects.create(playlist_log=log, position=0, track=track, scheduled_time=timezone.now() + timedelta(days=1),
                               track_title=track.title, track_artist=track.artist.name)
        before = (list(PlayEvent.objects.values()), list(LogItem.objects.values()))
        self.assertEqual(self.state(track)["dependencies"]["upcoming"], 1)
        self.assertIn("scheduled in a log", self.send(track, self.plan(track, keep="new")).json()["error"])
        self.split(track)
        self.assertEqual((list(PlayEvent.objects.values()), list(LogItem.objects.values())), before)

    def test_a_hold_stays_and_the_new_part_is_not_ready(self):
        track = self.track()
        described = media_review.describe(track.pk)
        media_review.decide(track.pk, "hold", user=self.user, token=described["token"], need="repair", reason="Check it")
        body = self.plan(track)
        body["portions"]["b"]["ready2air"] = True
        self.assertEqual(self.send(track, body).status_code, 409)
        body = self.plan(track)
        body["portions"]["a"]["ready2air"] = True
        self.assertEqual(self.send(track, body).status_code, 409, "a held Track is not released by splitting it")
        op = self.split(track)
        first, second = self.parts(op)
        self.assertEqual(media_review.held_among([first.pk, second.pk]), {first.pk})
        self.assertEqual((first.ready2air, second.ready2air), (False, False))

    def test_set_cue_points_are_confirmed_cleared_or_recalculated_and_their_history_kept(self):
        track = self.track()
        self.set_markers(track, cue_in_seconds=0.5, intro_until_seconds=2.0, hook_in_seconds=3.0)
        track.refresh_from_db()
        state = self.state(track)
        self.assertEqual(set(state["marker_names"]), {"cue_in_seconds", "intro_until_seconds", "hook_in_seconds"})
        response = self.send(track, self.plan(track, confirm_markers=["cue_in_seconds"]))
        self.assertEqual(response.status_code, 409)
        self.assertIn("Intro", response.json()["error"])
        self.split(track)
        first = Track.objects.get(pk=track.pk)
        self.assertIsNone(first.intro_until_seconds)
        self.assertIsNone(first.hook_in_seconds)
        self.assertLess(first.cue_in_seconds, 0.1, "Cue In is calculated again for the new audio")
        history = json.dumps(first.cue_marker_state)
        for value in ("0.5", "2.0", "3.0"):
            self.assertIn(value, history)
        second = Track.objects.exclude(pk=track.pk).get()
        self.assertEqual([getattr(second, name) for name in ("intro_until_seconds", "hook_in_seconds")], [None, None])

    def test_each_part_uses_the_settings_of_its_category(self):
        config = AnalysisConfig.load()
        config.cue_out_mode = "digital"
        config.save()
        other = Category.objects.create(code="Other", name="Other", kind=self.category.kind, cue_out_mode_override="off")
        track = self.track()                                        # 6 s of tone, 3 s of silence, 5 s of tone
        body = self.plan(track, end_a=7.5, start_b=7.5)
        body["portions"]["b"]["category_id"] = other.pk
        self.assertEqual(self.send(track, body).status_code, 202)
        self.worker()
        op = self.state(track)["operation"]
        self.assertAlmostEqual(op["parts"]["a"]["cue_out"], 6.0, delta=0.6)
        self.assertIsNone(op["parts"]["b"]["cue_out"])
        self.apply(track, op)
        self.worker()
        first, second = self.parts(MediaRemediation.objects.get())
        self.assertEqual(first.cue_out_seconds, op["parts"]["a"]["cue_out"])
        self.assertIsNone(second.cue_out_seconds)
        self.assertEqual(Path(second.filepath).parent.name, "Other")
        self.assertEqual(pcm(first.filepath) + pcm(second.filepath), pcm(self.originals()[0]))

    def test_mono_24_bit_at_48_khz_goes_all_the_way(self):
        track = self.track(rate=48000, bits=24, channels=1)
        original = pcm(track.filepath, 24)
        op = self.split(track)
        first, second = self.parts(op)
        self.assertEqual(pcm(first.filepath, 24), original[:6 * 48000 * 3])
        self.assertEqual(pcm(second.filepath, 24), original[9 * 48000 * 3:])
        for part in (first, second):
            self.assertEqual((part.sample_rate, part.channels, part.bit_depth), (48000, 1, 24))
            self.assertTrue(waveform_cache.validate(part).trusted)

    def test_the_whole_recording_can_be_put_back_on_the_kept_track_only(self):
        track = self.track()
        original = pcm(track.filepath)
        op = self.split(track)
        second = Track.objects.exclude(pk=track.pk).values().get()
        self.assertEqual(self.post(track, {"action": "original", "operation": op.pk}).status_code, 202)
        self.worker()
        self.assertEqual(self.approve(track).status_code, 202)
        self.worker()
        self.assertEqual(pcm(Track.objects.get(pk=track.pk).filepath), original)
        self.assertEqual(Track.objects.exclude(pk=track.pk).values().get(), second)


class FailureTests(_Safety, TransactionTestCase):
    def test_a_part_that_cannot_be_made_leaves_the_track_alone(self):
        track = self.track()
        original = Path(track.filepath).read_bytes()
        full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        real = flac_split._encoder
        for name, patched in (
                ("disk full while tagging", patch.object(track_split, "_tag", side_effect=full)),
                ("disk full while cutting", patch.object(flac_split, "split", side_effect=full)),
                ("a part cannot be written", patch.object(
                    flac_split, "_encoder", side_effect=lambda path, *a: real(path.parent / "nowhere" / path.name, *a))),
                ("analysis fails", patch.object(track_split, "_analyzed", side_effect=mp.PublicationFailed("v", "no"))),
                ("a bug", patch.object(track_split, "_analyzed", side_effect=ValueError("bug")))):
            with self.subTest(name), patched:
                self.assertEqual(self.send(track, self.plan(track)).status_code, 202)
                self.worker()
                op = self.state(track)["operation"]
                self.assertEqual(op["state"], "failed", op)
                self.assertTrue(op["detail"])
                self.private_is_empty()
                self.assertUntouched(track, original)
        self.assertEqual(self.staged(track)["state"], "ready", "a later attempt works")

    def test_no_room_is_said_at_once(self):
        track = self.track()
        with patch.object(mr, "_room", side_effect=mr.Refused("There is not enough free space.", 507)):
            self.assertEqual(self.send(track, self.plan(track)).status_code, 507)
        self.assertFalse(MediaRemediation.objects.exists())

    def test_a_failure_while_publishing_changes_nothing_and_can_be_tried_again(self):
        track = self.approved()
        original, original_pcm = Path(track.filepath).read_bytes(), pcm(track.filepath)
        op = MediaRemediation.objects.get()
        real_link, real_analyze, real_journal = os.link, track_split._analyze, mp._journal
        calls = []

        def second(real, error):
            def run(*args, **kwargs):
                calls.append(1)
                if len(calls) == 2:
                    raise error
                return real(*args, **kwargs)
            return run

        def no_original(source, target, **kwargs):
            if "originals" in str(target):
                raise OSError(errno.EIO, "I/O error")
            return real_link(source, target, **kwargs)

        for name, patched in (
                ("the recording cannot be kept", lambda: patch.object(os, "link", side_effect=no_original)),
                ("disk full at the second journal", lambda: patch.object(
                    mp, "_journal", side_effect=second(real_journal, OSError(errno.ENOSPC, "full")))),
                ("the database fails on the second part", lambda: patch.object(
                    track_split, "_analyze", side_effect=second(real_analyze, DatabaseError("lost")))),
                ("the database fails at the end", lambda: patch.object(
                    track_split._Split, "_finish", side_effect=DatabaseError("lost")))):
            with self.subTest(name):
                calls.clear()
                with patched():
                    self.worker()
                op.refresh_from_db()
                self.assertEqual(op.state, "ready", op.detail)
                self.assertIn("Nothing was changed", op.detail)
                self.assertUntouched(track, original)
                shown = self.state(track)["operation"]
                self.assertEqual(self.apply(track, shown).status_code, 202)
        self.worker()
        self.assertSplit(track, original_pcm, original)

    def killed(self, target, attribute, before, nth=1):
        """Run the worker in a child process that dies at the ``nth`` call of ``target.attribute``."""
        connections.close_all()
        pid = os.fork()
        if pid == 0:
            try:
                real, calls = getattr(target, attribute), []

                def wrapped(*args, **kwargs):
                    calls.append(1)
                    if before and len(calls) == nth:
                        os.kill(os.getpid(), signal.SIGKILL)
                    result = real(*args, **kwargs)
                    if len(calls) == nth:
                        os.kill(os.getpid(), signal.SIGKILL)
                    return result
                setattr(target, attribute, wrapped)
                self.worker()
            finally:
                os._exit(0)
        self.assertEqual(os.waitpid(pid, 0)[1] & 127, signal.SIGKILL, f"{attribute} was not reached")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")
                if not cursor.fetchone()[0]:
                    return
            time.sleep(0.05)

    def reset(self):
        for track in Track.objects.all():
            Path(track.filepath).unlink(missing_ok=True)
        Track.objects.all().delete()
        MediaRemediation.objects.all().delete()
        UploadSession.objects.all().delete()
        for path in self.originals():
            path.unlink()

    def test_a_killed_worker_while_the_parts_are_made(self):
        for name, target, attribute, before, nth in (
                ("during extraction", flac_split, "_decoded", True, 1),
                ("after the first part", track_split, "_analyzed", False, 1),
                ("after both parts", mr, "_durable", False, 2)):
            with self.subTest(name):
                self.reset()
                track = self.track()
                original = Path(track.filepath).read_bytes()
                self.assertEqual(self.send(track, self.plan(track)).status_code, 202)
                self.killed(target, attribute, before, nth)
                self.assertEqual(MediaRemediation.objects.get().state, "preparing")
                self.assertUntouched(track, original)
                self.worker()                                       # recovery, then the second and last attempt
                self.worker()
                op = self.state(track)["operation"]
                self.assertEqual(op["state"], "ready", op)
                self.assertUntouched(track, original)

    def test_a_killed_worker_while_it_publishes(self):
        for name, target, attribute, before, nth, outcome in (
                ("before the recording is kept", mp, "_journal", True, 1, "ready"),
                ("after the recording is kept", mp, "_journal", False, 1, "ready"),
                ("after both journals", mp, "_journal", False, 2, "ready"),
                ("after one file is in place", track_split._Part, "register", True, 1, "ready"),
                ("after both files are in place", track_split._Part, "register", True, 2, "ready"),
                ("before the database commit", track_split._Split, "_finish", False, 1, "ready"),
                ("after the database commit", mp, "_finish", True, 1, "completed"),
                ("during the final cleanup", mr, "_discard_folder", True, 1, "completed")):
            with self.subTest(name):
                self.reset()
                track = self.approved()
                original, original_pcm = Path(track.filepath).read_bytes(), pcm(track.filepath)
                self.killed(target, attribute, before, nth)
                with patch.object(mr, "run_next", return_value=False):      # recovery alone
                    self.worker()
                op = MediaRemediation.objects.get()
                self.assertEqual(op.state, outcome, op.detail)
                if outcome == "ready":
                    self.assertUntouched(track, original)
                    self.assertEqual(self.apply(track, self.state(track)["operation"]).status_code, 202)
                    self.worker()
                self.assertSplit(track, original_pcm, original)
                self.worker()                                       # recovery again changes nothing
                self.assertSplit(track, original_pcm, original)
