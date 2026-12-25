"""Repair and replacement of an existing Track's file (docs/MEDIA_REPAIR.md): generated audio, real decoders, real PostgreSQL
commits and real process death, in per-test temporary directories. No station media, database or service is touched."""
import json
import os
import signal
import threading
import time
from datetime import timedelta
from importlib import import_module
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import DatabaseError, connection, connections, transaction
from django.test import TransactionTestCase
from django.utils import timezone

import authz.migrations
from authz.models import Capability
from library.management.commands import analyze_tracks
from library.models import (LogItem, MediaRemediation, MediaReview, Playlist, PlaylistItem, PlaylistLog, Track, TrackAnalysisJob,
                            UploadConfig)
from library.services import (audio_identity, cue_markers, library_duplicate_resolution as engine_view, media_holds, media_publication as mp,
                              media_remediation as mr, media_review, playback_checks, playout_end, waveform_cache)
from library.tests import media_integrity_fixtures as fx
from library.tests.test_media_publication import MP3, Fixture, corrupt, make
from monitoring.models import SystemEvent

S = MediaRemediation.State
V1 = fx.id3v1()
ENGINE = {"decks": {"A": None, "B": None}, "queue": [], "log_id": None}


class _Remediation(Fixture):
    def setUp(self):
        self.station()
        for migration in Path(authz.migrations.__file__).parent.glob("0*.py"):      # its rows are flushed with every other row
            seeds = import_module(f"authz.migrations.{migration.stem}")
            for slug, label, _sensitive in (*getattr(seeds, "CAPABILITIES", ()), *getattr(seeds, "NEW_CAPABILITIES", ())):
                Capability.objects.get_or_create(slug=slug, defaults={"label": label})
        self.user = get_user_model().objects.create_superuser("operator", "operator@example.invalid", "pw")
        self.client.force_login(self.user)
        self.engine = dict(ENGINE)
        for patched in (patch.object(engine_view, "_engine_state", side_effect=lambda: (self.engine, "") if self.engine else (None, "stopped")),
                        self.settings(SECURE_SSL_REDIRECT=False)):
            patched.enable() if hasattr(patched, "enable") else patched.start()
            self.addCleanup(patched.disable if hasattr(patched, "disable") else patched.stop)

    # -- a station's day
    def worker(self):
        call_command("analyze_tracks", stdout=StringIO())

    def post(self, track, body, client=None):
        extra = {"data": body} if any(hasattr(v, "read") for v in body.values()) else {
            "data": json.dumps(body), "content_type": "application/json"}
        return (client or self.client).post(f"/api/tracks/{track.pk}/remediation/", **extra)

    def upload(self, track, path, name=None):
        return self.post(track, {"file": SimpleUploadedFile(name or path.name, path.read_bytes())})

    def look(self, track):
        return self.client.get(f"/api/tracks/{track.pk}/review/").json()

    def op(self, track):
        return self.look(track)["remediation"]["operation"]

    def approve(self, track, **changes):
        op = self.op(track)
        return self.post(track, {"action": "approve", "operation": op["id"], "token": op["token"], **changes})

    def replaced(self, track, path):
        """Through the whole workflow; returns the finished operation."""
        self.assertEqual(self.upload(track, path).status_code, 202)
        self.worker()
        self.assertEqual(self.op(track)["state"], "ready", self.op(track))
        self.assertEqual(self.approve(track).status_code, 202)
        self.worker()
        op = self.op(track)
        self.assertEqual(op["state"], "completed", op)
        return op

    def row(self, track):
        return Track.objects.filter(pk=track.pk).values().get()

    def flac(self, name="seg.flac", **kw):
        track = self.last_good(name, **kw)
        Track.objects.filter(pk=track.pk).update(title="Own Title", album=None)
        return Track.objects.get(pk=track.pk)

    def wrap(self, track, head=None):
        """Put foreign metadata around a FLAC, as an MP3 tagger does, and let the station find out."""
        path = Path(track.filepath)
        path.write_bytes((fx.id3v2([(b"TIT2", b"\0Own Title")]) if head is None else head) + path.read_bytes() + V1)
        self.client.post(f"/api/tracks/{track.pk}/reanalyze/")
        self.client.post(f"/api/tracks/{track.pk}/check-integrity/")
        self.worker()
        return Track.objects.get(pk=track.pk)

    def set_markers(self, track, **values):
        revision = Track.objects.values_list("cue_marker_revision", flat=True).get(pk=track.pk)
        result = cue_markers.operator_edit(
            track.pk, expected_revision=revision, user=self.user, values=values,
            audio_revision=waveform_cache.measured_audio_revision(Track.objects.get(pk=track.pk)))
        self.assertTrue(result.ok, result.error or result.conflict)

    def originals(self):
        return sorted(p for p in (self.lib / mp.CONTROL_DIRNAME / "originals").glob("*/*"))

    def private_is_empty(self):
        self.assertEqual(list((self.lib / mp.CONTROL_DIRNAME / "remediation").glob("*")), [])

    KEPT = ("id", "filepath", "filename", "title", "artist_id", "album_id", "genre_id", "category_id", "ready2air", "play_count",
            "last_played_at", "rotation_weight", "blocked_slots", "energy", "related_artists", "created_at", "uploaded_by_id")

    def assertTrackKept(self, before, after):
        self.assertEqual({k: before[k] for k in self.KEPT}, {k: after[k] for k in self.KEPT})


class RepairTests(_Remediation, TransactionTestCase):
    def test_a_wrapped_flac_is_repaired_with_all_eight_markers(self):
        track = self.flac(seconds=9)
        self.set_markers(track, cue_in_seconds=0.5, intro_until_seconds=1.0, hook_in_seconds=2.0, hook_out_seconds=3.0,
                         sweep_start_seconds=4.0, outro_starts_seconds=6.0, next_start_seconds=7.0, cue_out_seconds=8.0)
        clean, wrapped = Path(track.filepath).read_bytes(), self.wrap(track)
        damaged = Path(track.filepath).read_bytes()
        verdict = waveform_cache.validate(wrapped)
        self.assertTrue(verdict.range_verified)
        found = self.look(track)
        self.assertEqual((found["condition"]["status"], found["remediation"]["can_repair"]), ("needs_review", True))
        accepted = self.client.post(f"/api/tracks/{track.pk}/review/", json.dumps(
            {"action": "accept", "token": found["token"]}), content_type="application/json")
        self.assertEqual(accepted.status_code, 200, accepted.content)
        before = self.row(track)

        self.assertEqual(self.post(track, {"action": "repair"}).status_code, 202)
        self.assertEqual(self.op(track)["stage"], "Preparing a candidate")
        self.worker()
        op = self.op(track)
        self.assertEqual((op["state"], op["stage"], op["report"]["playback"]), ("ready", "Awaiting operator approval", "played"))
        self.assertIn("identical", op["proof"])
        self.assertEqual((Path(track.filepath).read_bytes(), self.row(track)), (damaged, before))      # nothing yet
        self.assertEqual(self.approve(track).status_code, 202)
        self.worker()

        op, after = self.op(track), self.row(track)
        self.assertEqual((op["state"], op["result"]["identical"], op["result"]["attention"]), ("completed", True, []))
        self.assertEqual(audio_identity.compute(track.filepath)["sha256"], verdict.payload["audio_identity"]["sha256"])
        self.assertEqual(Path(track.filepath).read_bytes()[-1000:], clean[-1000:])
        self.assertTrackKept(before, after)
        for name in cue_markers.MARKERS:
            self.assertEqual(after[name], before[name], name)
            old, new = before["cue_marker_state"][name], after["cue_marker_state"][name]
            self.assertEqual({**old, "audio_revision": None}, {**new, "audio_revision": None}, name)
            self.assertNotIn("range:", str(new["audio_revision"]))
        fresh = Track.objects.get(pk=track.pk)
        self.assertTrue(waveform_cache.validate(fresh).trusted)
        self.assertEqual(playout_end.resolve(fresh), (8.0, ""))          # the approved Cue Out goes on counting
        now = self.look(track)
        self.assertEqual((now["condition"]["status"], now["state"], now["stale"]), ("excellent", "accepted", False))
        self.assertEqual([p.read_bytes() for p in self.originals()], [damaged])
        self.private_is_empty()

    def test_tags_that_only_the_foreign_metadata_has_are_named_before_approval(self):
        track = self.wrap(self.flac(), fx.id3v2([(b"TIT2", b"\0Another Title"), (b"TPUB", b"\0Only Here")]))
        self.post(track, {"action": "repair"})
        self.worker()
        lost = " ".join(self.op(track)["report"]["lost_tags"])
        self.assertIn("Only Here", lost)
        self.assertIn("Another Title", lost)

    def test_artwork_is_repaired_and_the_audio_payload_stays(self):
        folder = self.src / "fixtures"
        folder.mkdir()
        name = next(n for n, (_v, codes, _t) in fx.build(folder).items() if "artwork_defect_readable" in codes and n.endswith(".flac"))
        track = self.last_good("art.flac")
        Path(track.filepath).write_bytes((folder / name).read_bytes())
        self.client.post(f"/api/tracks/{track.pk}/reanalyze/")
        self.worker()
        self.client.post(f"/api/tracks/{track.pk}/check-integrity/")
        self.worker()
        before = self.row(track)
        self.assertEqual(self.post(track, {"action": "repair"}).status_code, 202)
        self.worker()
        self.assertIn("cover picture", self.op(track)["report"]["changes"][0])
        self.approve(track)
        self.worker()
        self.assertEqual(self.op(track)["state"], "completed", self.op(track))
        after = self.row(track)
        self.assertTrackKept(before, after)
        self.assertEqual([before[n] for n in cue_markers.MARKERS], [after[n] for n in cue_markers.MARKERS])

    def test_damaged_audio_has_no_repair(self):
        track = self.last_good("bad.mp3")
        corrupt(Path(track.filepath))
        self.client.post(f"/api/tracks/{track.pk}/reanalyze/")
        self.worker()
        self.assertFalse(self.look(track)["remediation"]["can_repair"])
        self.assertEqual(self.post(track, {"action": "repair"}).status_code, 409)
        self.assertFalse(MediaRemediation.objects.exists())

    def test_a_file_changed_after_the_preparation_is_never_overwritten(self):
        track = self.wrap(self.flac())
        self.post(track, {"action": "repair"})
        self.worker()
        op = self.op(track)
        path = Path(track.filepath)
        path.write_bytes(path.read_bytes() + b"")                          # the same bytes, another moment
        changed = path.read_bytes()
        self.assertEqual(self.post(track, {"action": "approve", "operation": op["id"], "token": op["token"]}).status_code, 409)
        self.assertEqual(self.approve(track).status_code, 409)               # not even with a new token
        # and between approval and commit
        MediaRemediation.objects.filter(pk=op["id"]).update(live=audio_identity.stat_source(path))
        self.assertEqual(self.approve(track).status_code, 202)
        path.write_bytes(changed)
        self.worker()
        self.assertEqual((self.op(track)["state"], path.read_bytes()), ("ready", changed))
        self.assertIn("changed since it was approved", self.op(track)["detail"])
        self.assertEqual(self.originals(), [])

    def test_a_track_that_could_never_be_analyzed_gets_its_first_cue_points(self):
        track = self.wrap(self.flac())
        with cue_markers._authorized():
            Track.objects.filter(pk=track.pk).update(next_start_seconds=None, cue_in_seconds=0, cue_out_seconds=None,
                                                     cue_marker_state={}, waveform_path="")
        self.post(track, {"action": "repair"})
        self.worker()
        self.approve(track)
        self.worker()
        self.assertEqual(self.op(track)["state"], "completed", self.op(track))
        self.assertIsNotNone(self.row(track)["next_start_seconds"])


    def repaired_with(self, name, waveform=True, **values):
        """``(before, after)`` of a wrapped FLAC that has only ``values``, no marker records and no Next Start."""
        track = self.flac(name, seconds=9)
        self.wrap(track)
        with cue_markers._authorized():
            Track.objects.filter(pk=track.pk).update(cue_marker_state={}, **({} if waveform else {"waveform_path": ""}),
                                                     **{**dict.fromkeys(cue_markers.MARKERS), "cue_in_seconds": 0, **values})
        job = TrackAnalysisJob.objects.get(track_id=track.pk)
        job.result["no_next_start"] = True
        job.save(update_fields=["result"])
        before = self.row(track)
        self.assertEqual(self.post(track, {"action": "repair"}).status_code, 202)
        self.worker()
        self.approve(track)
        self.worker()
        self.assertEqual(self.op(track)["state"], "completed", self.op(track))
        return before, self.row(track)

    def assert_markers_kept(self, before, after):
        for name in cue_markers.MARKERS:
            self.assertEqual(after[name], before[name], name)
            protection = cue_markers.protection_of(name, before)
            if name == "cue_in_seconds" and not before["waveform_path"]:       # by the authority's rule its default 0 counts as set
                protection = cue_markers.LEGACY                               # from the first waveform on
            self.assertEqual(cue_markers.protection_of(name, after), protection, name)
        self.assertEqual(after["cue_marker_state"], before["cue_marker_state"])

    def test_a_historical_marker_at_exactly_zero_is_a_marker(self):
        """Hook In at 0.000 and nothing else, with and without a waveform: a position, protected like any historical value."""
        for waveform in (True, False):
            with self.subTest(waveform=waveform):
                before, after = self.repaired_with(f"zero{waveform}.flac", waveform, hook_in_seconds=0.0)
                self.assertEqual(cue_markers.protection_of("hook_in_seconds", before), cue_markers.LEGACY)
                self.assertEqual(after["hook_in_seconds"], 0.0)
                self.assert_markers_kept(before, after)

    def test_cue_in_at_zero_of_an_analyzed_track_is_a_marker(self):
        before, after = self.repaired_with("analyzed.flac")
        self.assertTrue(before["waveform_path"])
        self.assertEqual(cue_markers.protection_of("cue_in_seconds", before), cue_markers.LEGACY)
        self.assert_markers_kept(before, after)

    def test_the_default_cue_in_of_a_never_analyzed_track_is_none(self):
        before, after = self.repaired_with("never.flac", waveform=False)
        self.assertEqual(cue_markers.protection_of("cue_in_seconds", before), cue_markers.UNSET)
        self.assertIsNotNone(after["next_start_seconds"])

    def test_historical_cue_points_without_next_start_stay_as_they_are(self):
        """A Track from before the marker records: some values, no Next Start, no state. Unset is a decision there, too."""
        for values in ({"cue_in_seconds": 0.5, "intro_until_seconds": 2.0, "hook_in_seconds": 3.0}, {"cue_out_seconds": 8.0}):
            with self.subTest(values):
                track = self.flac(f"old{len(values)}{next(iter(values))[:5]}{int(sum(values.values()))}.flac", seconds=9)
                self.wrap(track)
                with cue_markers._authorized():
                    Track.objects.filter(pk=track.pk).update(cue_marker_state={}, **{**dict.fromkeys(cue_markers.MARKERS), "cue_in_seconds": 0, **values})
                job = TrackAnalysisJob.objects.get(track_id=track.pk)          # analyzed, and no Next Start was found
                job.result["no_next_start"] = True
                job.save(update_fields=["result"])
                before = self.row(track)
                protection = {name: cue_markers.protection_of(name, before) for name in cue_markers.MARKERS}
                self.assertEqual(self.post(track, {"action": "repair"}).status_code, 202)
                self.worker()
                self.approve(track)
                for _ in range(2):                                            # nor does the next analyzer run
                    self.worker()
                self.assertEqual(self.op(track)["state"], "completed", self.op(track))
                after = self.row(track)
                self.assertEqual({n: after[n] for n in (*cue_markers.MARKERS, "cue_marker_state")},
                                 {n: before[n] for n in (*cue_markers.MARKERS, "cue_marker_state")})
                self.assertEqual({name: cue_markers.protection_of(name, after) for name in cue_markers.MARKERS}, protection)
                self.assertEqual(self.op(track)["result"]["changed"], [])
                self.assertTrue(waveform_cache.validate(Track.objects.get(pk=track.pk)).trusted)


class ReplacementTests(_Remediation, TransactionTestCase):
    def scheduled(self, track):
        playlist = Playlist.objects.create(name="Kept")
        PlaylistItem.objects.create(playlist=playlist, track=track, position=0)
        log = PlaylistLog.objects.create(date=timezone.localdate() + timedelta(days=1), hour=9)
        return LogItem.objects.create(playlist_log=log, position=0, track=track, category=self.category,
                                      scheduled_time=timezone.now() + timedelta(days=1))

    def test_other_audio_replaces_a_damaged_file_and_nothing_else(self):
        track = self.last_good("song.mp3", seconds=9)
        self.set_markers(track, outro_starts_seconds=6.0)
        item = self.scheduled(track)
        Track.objects.filter(pk=track.pk).update(title="Station Title", play_count=17, last_played_at=timezone.now() - timedelta(days=3),
                                                 ready2air=True, rotation_weight=7)
        corrupt(Path(track.filepath))
        self.client.post(f"/api/tracks/{track.pk}/reanalyze/")
        self.worker()
        look = self.look(track)
        self.client.post(f"/api/tracks/{track.pk}/review/", json.dumps(
            {"action": "hold", "need": "replace", "token": look["token"]}), content_type="application/json")
        damaged, before = Path(track.filepath).read_bytes(), self.row(track)
        new = make(self.src / "bought.mp3", *MP3, "-metadata", "title=Somebody Else's Title", "-metadata", "artist=Nobody",
                   seconds=11, lead=1.5)
        self.assertEqual(self.upload(track, new).status_code, 202)
        self.worker()
        ready = self.op(track)
        self.assertEqual(ready["state"], "ready", ready)
        self.assertEqual(ready["report"]["tags"]["title"], "Somebody Else's Title")
        self.assertEqual([d["label"] for d in ready["report"]["differences"] if d["material"]], ["Duration"])
        self.assertEqual((Path(track.filepath).read_bytes(), self.row(track)), (damaged, before))
        audio = self.client.get(ready["audio"], HTTP_RANGE="bytes=0-99")
        self.assertEqual((audio.status_code, audio.content), (206, new.read_bytes()[:100]))
        self.assertEqual(self.approve(track).status_code, 202)
        self.worker()

        op, after = self.op(track), self.row(track)
        self.assertEqual((op["state"], op["result"]["identical"], op["result"]["attention"]),
                         ("completed", False, ["outro_starts_seconds"]))
        self.assertTrackKept(before, after)
        self.assertFalse(after["ready2air"])
        self.assertAlmostEqual(after["duration_seconds"], 11, delta=0.2)
        self.assertGreater(after["cue_in_seconds"], 1.2)
        self.assertGreater(after["next_start_seconds"], 10)
        self.assertEqual(after["cue_marker_state"]["outro_starts_seconds"]["protection"], "review")
        self.assertEqual(LogItem.objects.get(pk=item.pk).track_id, track.pk)
        self.assertEqual(PlaylistItem.objects.get().track_id, track.pk)
        import mutagen
        self.assertEqual(mutagen.File(track.filepath, easy=True)["title"], ["Station Title"])
        now = self.look(track)
        self.assertEqual((now["state"], now["can_release"], now["condition"]["status"]), ("held", True, "excellent"))
        self.assertTrue(media_holds.is_held(track.pk))
        self.assertNotIn(track.pk, media_review.listing(state="needs_review")["tracks"])
        self.assertEqual([p.read_bytes() for p in self.originals()], [damaged])
        released = self.client.post(f"/api/tracks/{track.pk}/review/", json.dumps(
            {"action": "release", "token": now["token"], "ready2air": True}), content_type="application/json").json()
        self.assertEqual((released["state"], released["ready2air"]), ("resolved", True))

    def test_an_automatic_cue_out_of_the_old_audio_is_gone(self):
        track = self.last_good("tail.flac")
        entry = {"protection": "unlocked", "source": "analysis", "audio_revision": waveform_cache.measured_audio_revision(track)}
        with cue_markers._authorized():
            Track.objects.filter(pk=track.pk).update(cue_out_seconds=4.9, cue_marker_state={**track.cue_marker_state, "cue_out_seconds": entry})
        self.replaced(track, self.new("other.flac", seconds=6))
        after = Track.objects.get(pk=track.pk)
        self.assertNotEqual(after.cue_out_seconds, 4.9)
        self.assertNotEqual(playout_end.resolve(after)[0], 4.9)

    def test_identical_audio_keeps_the_markers_and_the_acceptance(self):
        track = self.flac()
        self.set_markers(track, intro_until_seconds=2.0, next_start_seconds=4.5, cue_out_seconds=4.8)
        before = self.row(track)
        same = self.src / "same.flac"
        fx.ff("-i", track.filepath, "-c:a", "flac", "-compression_level", 0, same)
        self.assertNotEqual(same.read_bytes(), Path(track.filepath).read_bytes())
        op = self.replaced(track, same)
        after = self.row(track)
        self.assertTrue(op["result"]["identical"])
        self.assertTrackKept(before, after)
        for name in (*cue_markers.MARKERS, "cue_marker_state", "cue_marker_revision", "duration_seconds"):
            self.assertEqual(before[name], after[name], name)
        self.assertEqual(playout_end.resolve(Track.objects.get(pk=track.pk)), (4.8, ""))

    def test_a_missing_file_is_replaced_without_an_original(self):
        track = self.flac()
        Path(track.filepath).unlink()
        op = self.replaced(track, self.new("found.flac"))
        self.assertEqual((op["state"], self.originals(), self.look(track)["remediation"]["originals"]), ("completed", [], []))

    def test_unusable_uploads_change_nothing(self):
        track = self.last_good("keep.mp3")
        before, data = self.row(track), Path(track.filepath).read_bytes()
        good = self.new("good.mp3")
        for name, content, status in (("wrong.flac", b"fLaC", 415), ("none", b"x", 415), ("empty.mp3", b"", 400)):
            self.assertEqual(self.post(track, {"file": SimpleUploadedFile(name, content)}).status_code, status, name)
        UploadConfig.objects.update_or_create(pk=1, defaults={"max_batch_size_mb": 0})
        self.assertEqual(self.upload(track, good).status_code, 413)
        UploadConfig.objects.update(max_batch_size_mb=100)
        self.assertFalse(MediaRemediation.objects.exists())
        flac = make(self.src / "really.flac")
        for content, words in ((corrupt(self.new("cut.mp3")).read_bytes(), "clean copy"), (b"not audio" * 500, ""),
                               (flac.read_bytes(), "not MP3")):
            self.assertEqual(self.post(track, {"file": SimpleUploadedFile("up.mp3", content)}).status_code, 202)
            self.worker()
            op = self.op(track)
            self.assertEqual(op["state"], "failed")
            self.assertIn(words, op["detail"])
            self.assertEqual(self.client.get(f"/api/tracks/{track.pk}/remediation/{op['id']}/audio/").status_code, 404)
        self.assertEqual((self.row(track), Path(track.filepath).read_bytes()), (before, data))
        self.private_is_empty()

    def test_a_file_the_on_air_decoder_refuses_or_cannot_answer_for(self):
        track = self.last_good("deck.mp3")
        with patch.object(playback_checks, "play", return_value=({}, "refused", "stream.decode")):
            self.upload(track, self.new())
            self.worker()
        self.assertEqual(self.op(track)["state"], "failed")
        with patch.object(playback_checks, "play", return_value=(None, "inconclusive", "it took too long")):
            self.upload(track, self.new("n2.mp3"))
            self.worker()
        op = self.op(track)
        self.assertEqual((op["state"], op["report"]["playback"], op["report"]["playback_detail"]), ("ready", "inconclusive", "it took too long"))

    def test_an_uploaded_flac_with_a_foreign_tag_is_unwrapped_first(self):
        track, new = self.flac(), self.new("shop.flac")
        new.write_bytes(fx.id3v2([(b"TIT2", b"\0Shop")]) + new.read_bytes() + V1)
        self.replaced(track, new)
        self.assertEqual(Path(track.filepath).read_bytes()[:4], b"fLaC")

    def test_cancel_at_each_step(self):
        track = self.last_good("c.mp3")
        before = self.row(track)
        self.upload(track, self.new())
        self.assertEqual(self.upload(track, self.new("n2.mp3")).status_code, 409)              # one at a time
        cancel = lambda: self.post(track, {"action": "cancel", "operation": self.op(track)["id"]})   # noqa: E731
        self.assertEqual(cancel().status_code, 202)
        self.private_is_empty()
        self.worker()
        self.assertEqual(self.op(track)["state"], "cancelled")
        self.upload(track, self.new("n3.mp3"))
        real = mr._uploaded

        def cancelled_meanwhile(*args):
            mr.cancel(track.pk, self.op(track)["id"], user=self.user)
            return real(*args)
        with patch.object(mr, "_uploaded", side_effect=cancelled_meanwhile):
            self.worker()
        self.assertEqual(self.op(track)["state"], "cancelled")
        self.private_is_empty()
        self.upload(track, self.new("n4.mp3"))
        self.worker()
        self.approve(track)
        self.assertEqual(cancel().status_code, 202)                                           # approved, not yet applied
        self.worker()
        self.assertEqual((self.row(track), self.op(track)["state"]), (before, "cancelled"))
        self.assertEqual(cancel().status_code, 409)

    def test_on_a_deck_or_with_an_unknown_engine_it_waits(self):
        track = self.last_good("air.mp3")
        self.upload(track, self.new())
        self.worker()
        data = Path(track.filepath).read_bytes()
        for engine in ({**ENGINE, "decks": {"A": {"track_id": track.pk}, "B": None}}, None):
            self.engine = engine
            self.assertEqual(self.approve(track).status_code, 409)
        self.engine = {**ENGINE, "queue": [{"track_id": track.pk}]}                             # later in the hour: no obstacle
        self.assertEqual(self.approve(track).status_code, 202)
        self.engine = {**ENGINE, "decks": {"A": None, "B": {"track_id": track.pk}}}             # loaded since
        self.worker()
        op = self.op(track)
        self.assertEqual((op["state"], Path(track.filepath).read_bytes()), ("ready", data))
        self.assertIn("deck", op["detail"])
        self.engine = dict(ENGINE)
        self.approve(track)
        self.worker()
        self.assertEqual(self.op(track)["state"], "completed")

    def test_an_open_deck_plays_the_old_file_to_its_end(self):
        track = self.last_good("open.mp3")
        data = Path(track.filepath).read_bytes()
        with open(track.filepath, "rb") as deck:
            deck.read(1000)
            self.replaced(track, self.new())
            deck.seek(0)
            self.assertEqual(deck.read(), data)

    def test_the_review_or_the_hold_changed_after_approval(self):
        track = self.last_good("rev.mp3")
        self.upload(track, self.new())
        self.worker()
        op = self.op(track)
        self.approve(track)
        look = self.look(track)
        self.client.post(f"/api/tracks/{track.pk}/review/", json.dumps(
            {"action": "hold", "need": "repair", "token": look["token"]}), content_type="application/json")
        self.worker()
        self.assertEqual(self.op(track)["state"], "ready")
        self.assertIn("review changed", self.op(track)["detail"])
        self.assertEqual(self.post(track, {"action": "approve", "operation": op["id"], "token": op["token"]}).status_code, 409)
        self.assertEqual(self.approve(track).status_code, 202)
        self.worker()
        self.assertEqual((self.op(track)["state"], self.look(track)["state"]), ("completed", "held"))

    def test_managed_audio_and_folders_without_a_category_are_refused(self):
        track = self.last_good("m.mp3")
        with patch.object(media_review, "owner", return_value="Weather"):
            self.assertFalse(self.look(track)["remediation"]["can_replace"])
            self.assertEqual(self.upload(track, self.new()).status_code, 409)
        Track.objects.filter(pk=track.pk).update(filepath=str(self.src / "outside.mp3"))
        self.assertEqual(self.upload(track, self.new("n2.mp3")).status_code, 409)

    def test_only_track_managers(self):
        track = self.last_good("p.mp3")
        self.upload(track, self.new())
        self.worker()
        op = self.op(track)
        other = self.client_class()
        other.force_login(get_user_model().objects.create_user("listener", password="pw"))
        for answer in (self.post(track, {"action": "cancel", "operation": op["id"]}, other), other.get(op["audio"]),
                       self.post(track, {"file": SimpleUploadedFile("a.mp3", b"x")}, other)):
            self.assertIn(answer.status_code, (302, 403))
        self.assertEqual(self.op(track)["state"], "ready")
        for body in ({"action": "approve"}, {"action": "nonsense", "operation": op["id"]}, {"action": "cancel", "operation": True}, {}):
            self.assertEqual(self.post(track, body).status_code, 400, body)


class OriginalTests(_Remediation, TransactionTestCase):
    def test_it_is_private_accounted_for_and_deleted_only_by_an_operator_in_time(self):
        track = self.last_good("o.mp3")
        data = Path(track.filepath).read_bytes()
        self.replaced(track, self.new())
        op = MediaRemediation.objects.get()
        self.assertEqual((op.original_size, op.original_sha256, op.original_path, op.approved_by_name),
                         (len(data), mp._digest(mr.original_of(op)), track.filepath, "operator"))
        self.assertGreaterEqual(op.retain_until - op.finished_at, timedelta(days=90))
        self.assertTrue(mp.private(mr.original_of(op)))
        self.assertEqual(mr.original_of(op).parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual((mr.storage()["originals"], mr.storage()["original_bytes"], mr.storage()["deletable"]), (1, len(data), 0))
        page = self.client.get("/admin/library/mediaremediation/")
        self.assertContains(page, "1 original(s) kept")
        delete = lambda: self.client.post("/admin/library/mediaremediation/", {   # noqa: E731
            "action": "delete_kept_originals", "_selected_action": [op.pk]}, follow=True)
        self.assertContains(delete(), "is kept at least until")
        self.assertTrue(mr.original_of(op).is_file())
        MediaRemediation.objects.update(retain_until=timezone.now() - timedelta(days=400))
        for _ in range(2):                                                    # age alone deletes nothing
            self.worker()
        self.assertTrue(mr.original_of(op).is_file())
        self.assertContains(delete(), "1 original(s) deleted")
        self.assertEqual(self.originals(), [])
        self.assertEqual((MediaRemediation.objects.get().original_deleted_by_name, mr.storage()["originals"]), ("operator", 0))
        self.assertTrue(SystemEvent.objects.filter(detail__action="media_remediation.original_deleted").exists())

    def test_reconciliation_never_admits_the_private_files(self):
        from library.services import library_reconciliation
        track = self.last_good("r.mp3")
        self.replaced(track, self.new())
        self.upload(track, self.new("n2.mp3"))
        call_command("reconcile_library", stdout=StringIO())
        self.assertNotIn(mp.CONTROL_DIRNAME + "/", json.dumps(library_reconciliation.load_report()))
        self.assertEqual(Track.objects.count(), 1)

    def test_a_wrong_replacement_is_undone_with_the_kept_original(self):
        track = self.flac()
        sound = audio_identity.compute(track.filepath)["sha256"]
        self.replaced(track, self.new("wrong.flac"))
        first = MediaRemediation.objects.get()
        self.assertEqual(self.post(track, {"action": "original", "operation": first.pk}).status_code, 202)
        MediaRemediation.objects.filter(pk=first.pk).update(retain_until=timezone.now())
        with self.assertRaises(mr.Refused):                                   # not while it is a candidate
            mr.delete_original(first.pk, user=self.user)
        self.worker()
        self.assertTrue(self.op(track)["from_original"])
        self.approve(track)
        self.worker()
        self.assertEqual(self.op(track)["state"], "completed", self.op(track))
        self.assertEqual(audio_identity.compute(track.filepath)["sha256"], sound)
        self.assertEqual(len(self.originals()), 2)

    def kept(self, name="keep.flac"):
        track = self.flac(name)
        self.replaced(track, self.new("n-" + name))
        return track, MediaRemediation.objects.get(track_id=track.pk)

    def put_back(self, track, op):
        return self.post(track, {"action": "original", "operation": op.pk})

    def refused_unchanged(self, track, op, spoil):
        live, row = Path(track.filepath).read_bytes(), self.row(track)
        path = mr.original_of(op)
        spoil(path)
        answer = self.put_back(track, op)
        self.assertEqual(answer.status_code, 409, answer.content)
        self.assertIn("could not be verified", answer.json()["error"])
        self.worker()
        self.assertEqual((Path(track.filepath).read_bytes(), self.row(track)), (live, row))
        self.assertEqual(MediaRemediation.objects.filter(track_id=track.pk).count(), 1)
        self.private_is_empty()

    def test_only_the_retained_original_itself_is_restored(self):
        def other(path):                                                      # decodes perfectly, and has the size of the original
            size, data = path.stat().st_size, self.new("other.flac").read_bytes()
            path.write_bytes(data[:size].ljust(size, b"\0"))

        def link(path):
            path.rename(self.tmp_file("elsewhere.flac"))
            path.symlink_to(self.tmp_file("elsewhere.flac"))

        def folder_link(path):
            path.parent.rename(self.tmp_file("elsewhere"))
            path.parent.symlink_to(self.tmp_file("elsewhere"))
        for number, spoil in enumerate((
                lambda path: path.write_bytes(self.new("perfect.flac").read_bytes()), other,
                lambda path: path.write_bytes(path.read_bytes()[:-1000]),
                lambda path: path.write_bytes(path.read_bytes()[:-1] + b"x"), link, folder_link)):
            with self.subTest(number):
                self.refused_unchanged(*self.kept(f"s{number}.flac"), spoil)

    def tmp_file(self, name):
        return self.lib.parent / name

    def test_an_original_that_changes_while_it_is_copied(self):
        track, op = self.kept()
        path, real, done = mr.original_of(op), os.read, []

        def read(fd, size):
            data = real(fd, min(size, 4096))
            if data and not done:
                done.append(True)
                with open(path, "r+b") as out:
                    out.seek(-10, os.SEEK_END)
                    out.write(b"0123456789")
            return data
        with patch.object(mr.os, "read", side_effect=read):
            self.assertIn("could not be verified", self.put_back(track, op).json()["error"])
        self.assertTrue(done)
        self.private_is_empty()

    def test_a_prepared_copy_that_is_no_longer_the_original(self):
        """After it was verified: before it is examined, and between the approval and the tags."""
        for late in (False, True):
            with self.subTest(late):
                track, op = self.kept(f"late{late}.flac")
                before = Path(track.filepath).read_bytes(), self.row(track)
                self.assertEqual(self.put_back(track, op).status_code, 202)
                if late:
                    self.worker()
                    self.assertEqual(self.approve(track).status_code, 202)
                again = MediaRemediation.objects.filter(track_id=track.pk, from_original=op.pk).get()
                mr.candidate_of(again).write_bytes(self.new("swapped.flac").read_bytes())
                self.worker()
                self.assertEqual(self.op(track)["state"], "failed", self.op(track))
                self.assertEqual((Path(track.filepath).read_bytes(), self.row(track)), before)

    def test_deleting_and_restoring_at_once(self):
        """Whoever is first: a restoration keeps the original, and one that comes too late is refused and leaves nothing."""
        track, op = self.kept()
        MediaRemediation.objects.filter(pk=op.pk).update(retain_until=timezone.now() - timedelta(days=1))
        real = mr._begin

        def deleted_first(*args, **kwargs):                                   # after the copy, before the record
            mr.delete_original(op.pk, user=self.user)
            return real(*args, **kwargs)
        with patch.object(mr, "_begin", side_effect=deleted_first):
            answer = self.put_back(track, op)
        self.assertEqual((answer.status_code, "no longer kept" in answer.json()["error"]), (404, True))
        self.private_is_empty()
        self.assertEqual(self.put_back(track, op).status_code, 404)

        track, op = self.kept("both.flac")
        MediaRemediation.objects.filter(pk=op.pk).update(retain_until=timezone.now() - timedelta(days=1))
        answers, start = {}, threading.Barrier(2)

        def act(name, run):
            start.wait()
            try:
                run()
                answers[name] = True
            except mr.Refused:
                answers[name] = False
            finally:
                connections.close_all()
        threads = [threading.Thread(target=act, args=args) for args in (
            ("delete", lambda: mr.delete_original(op.pk, user=self.user)), ("restore", lambda: mr.request_original(track.pk, self.user, op.pk)))]
        with patch.object(mr, "_wake"):
            [t.start() for t in threads]
            [t.join(30) for t in threads]
        self.assertNotEqual(answers["delete"], answers["restore"])
        op.refresh_from_db()
        self.assertEqual((mr.original_of(op).exists(), op.original_deleted_at is None), (answers["restore"], answers["restore"]))

    def test_a_missing_original_is_never_called_kept(self):
        track, op = self.kept()
        mr.original_of(op).unlink()
        self.assertTrue(self.look(track)["remediation"]["originals"][0]["missing"])
        self.assertEqual(mr.storage()["missing"], 1)
        self.assertContains(self.client.get("/admin/library/mediaremediation/"), "missing or changed")
        self.assertEqual(self.put_back(track, op).status_code, 404)

    def test_the_record_outlives_the_track(self):
        track = self.flac()
        self.replaced(track, self.new("x.flac"))
        from library.services.track_deletion import delete_track
        delete_track(Track.objects.get(pk=track.pk), remove_source=True)
        self.worker()
        self.assertEqual((MediaRemediation.objects.get().track_label != "", len(self.originals())), (True, 1))


class InterruptionTests(_Remediation, TransactionTestCase):
    """Whatever stops an application, the Track has either all of the new file or all of the old one."""

    def ready(self):
        track = self.flac("i.flac")
        self.set_markers(track, intro_until_seconds=2.0)
        self.upload(track, self.new("n.flac"))
        self.worker()
        self.assertEqual(self.approve(track).status_code, 202)
        self.before = self.state("i.flac")
        return track

    def killed(self, target, attribute, before):
        connections.close_all()
        pid = os.fork()
        if pid == 0:
            try:
                real = getattr(target, attribute)

                def wrapped(*args, **kwargs):
                    if before:
                        os.kill(os.getpid(), signal.SIGKILL)
                    real(*args, **kwargs)
                    os.kill(os.getpid(), signal.SIGKILL)
                setattr(target, attribute, wrapped)
                self.worker()
            finally:
                os._exit(0)
        self.assertEqual(os.waitpid(pid, 0)[1] & 127, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")
                if not cursor.fetchone()[0]:
                    return
            time.sleep(0.05)

    def test_a_killed_worker(self):
        for target, attribute, before, state in (
                (mp, "_journal", False, "ready"), (mr, "_audit", True, "ready"), (analyze_tracks, "_clear_processed_analysis_request", False, "ready"),
                (mp, "_finish", True, "completed"), (mr, "_discard_folder", True, "completed")):
            with self.subTest(attribute):
                track = self.ready()
                self.killed(target, attribute, before)
                with patch.object(mr, "run_next", return_value=False):          # recovery alone
                    self.worker()
                op = MediaRemediation.objects.order_by("-pk").first()
                self.assertEqual(op.state, state, op.detail)
                if state == "ready":
                    self.assertEqual(self.state("i.flac"), self.before)
                    self.assertEqual(self.originals(), [])
                    self.assertEqual(self.approve(track).status_code, 202)
                    self.worker()
                    self.assertEqual(self.op(track)["state"], "completed", self.op(track))
                self.assertEqual(len(self.originals()), 1)
                self.assertTrue(waveform_cache.validate(Track.objects.get(pk=track.pk)).trusted)
                self.private_is_empty()
                self.assertEqual(list((self.lib / mp.CONTROL_DIRNAME).glob("*.json")), [])
                Track.objects.all().delete()
                MediaRemediation.objects.all().delete()
                for path in (*self.originals(), self.dest("i.flac")):
                    path.unlink()

    def synced(self):
        """Every path that is made durable from now on, in order, with "journal", "commit" and "record" where they happen."""
        seen, real, write = [], os.fsync, mp._write_json

        def fsync(fd):
            seen.append(os.readlink(f"/proc/self/fd/{fd}"))
            return real(fd)

        def journal(path, data):
            seen.append("journal")
            return write(path, data)
        for patched in (patch.object(os, "fsync", side_effect=fsync), patch.object(mp, "_write_json", side_effect=journal)):
            patched.start()
            self.addCleanup(patched.stop)
        return seen

    def test_the_original_is_durable_before_the_journal_and_the_commit(self):
        track = self.ready()
        op, seen = MediaRemediation.objects.get(), self.synced()
        self.worker()
        control = self.lib / mp.CONTROL_DIRNAME
        journal = seen.index("journal")
        folder = control / "originals" / op.folder
        for path in (track.filepath, folder, folder.parent, control, self.lib):           # contents, name, folder, its folder
            self.assertIn(str(path), seen[:journal], seen)
        self.assertLess(seen.index(str(track.filepath)), seen.index(str(folder)))
        self.assertEqual(self.op(track)["state"], "completed")

    def test_a_candidate_is_durable_before_its_record_says_so(self):
        track, seen, states = self.flac("c.flac"), self.synced(), []
        real = mr._begin

        def begin(*args, **kwargs):
            states.append(list(seen))
            return real(*args, **kwargs)
        with patch.object(mr, "_begin", side_effect=begin):
            self.upload(track, self.new("n.flac"))
        op = MediaRemediation.objects.get()
        folder = mr.folder_of(op)
        for path in (folder / op.candidate, folder, folder.parent, folder.parent.parent):
            self.assertIn(str(path), states[0])
        self.wrap(self.flac("r.flac"))
        repair = Track.objects.get(filepath=str(self.dest("r.flac")))
        self.assertEqual(self.post(repair, {"action": "repair"}).status_code, 202)
        del seen[:]
        self.worker()
        op = MediaRemediation.objects.get(track_id=repair.pk)
        self.assertEqual(op.state, "ready")
        self.assertIn(str(mr.candidate_of(op)), seen)
        self.assertGreater(len(seen) - seen[::-1].index(str(mr.folder_of(op))), seen.index(str(mr.candidate_of(op))))

    def test_a_disk_that_cannot_make_the_original_durable(self):
        """Each synchronization of the retention fails once: the last-good file stays, and nothing is called retained."""
        track = self.ready()
        op, real, control = MediaRemediation.objects.get(), os.fsync, self.lib / mp.CONTROL_DIRNAME
        folder = control / "originals" / op.folder
        for number, broken in enumerate((track.filepath, folder, folder.parent)):
            with self.subTest(str(broken)):
                def fsync(fd, broken=broken):
                    if os.readlink(f"/proc/self/fd/{fd}") == str(broken):
                        raise OSError(5, "I/O error")
                    return real(fd)
                with patch.object(os, "fsync", side_effect=fsync):
                    self.worker()
                op.refresh_from_db()
                self.assertEqual((op.state, op.original_name), ("ready", ""), op.detail)
                self.assertEqual((self.state("i.flac"), self.originals()), (self.before, []))
                self.assertEqual(self.approve(track).status_code, 202)
        self.worker()
        self.assertEqual((self.op(track)["state"], len(self.originals())), ("completed", 1))

    def test_an_upload_that_cannot_be_made_durable_leaves_no_record(self):
        track, real = self.flac("u.flac"), os.fsync

        def fsync(fd):
            if os.path.isdir(f"/proc/self/fd/{fd}") and "remediation/" in os.readlink(f"/proc/self/fd/{fd}"):
                raise OSError(5, "I/O error")
            return real(fd)
        with patch.object(os, "fsync", side_effect=fsync):
            self.assertEqual(self.upload(track, self.new("n.flac")).status_code, 507)
        self.assertFalse(MediaRemediation.objects.exists())
        self.private_is_empty()

    def test_recovery_with_a_missing_file(self):
        """After the commit, before the journal was settled: a lost second name of the original is made again from the one that
        recovery has; if that is gone, too, the Track keeps its new file, and nothing says that an original is kept."""
        for both in (False, True):
            with self.subTest(both):
                track = self.ready()
                old = Path(track.filepath).read_bytes()
                self.killed(mp, "_finish", True)
                op = MediaRemediation.objects.get()
                mr.original_of(op).unlink()
                if both:
                    mp._file(Path(track.filepath), "prev").unlink()
                self.worker()
                self.assertFalse(self.fenced(track))
                shown = self.look(track)["remediation"]["originals"][0]
                self.assertEqual(shown["missing"], both)
                self.assertEqual(SystemEvent.objects.filter(detail__action="media_remediation.original_lost").exists(), both)
                if not both:
                    self.assertEqual(mr.original_of(op).read_bytes(), old)
                Track.objects.all().delete()
                MediaRemediation.objects.all().delete()
                for path in (*self.originals(), self.dest("i.flac")):
                    path.unlink()

    def test_a_lost_candidate_is_no_replacement(self):
        track = self.ready()
        mr.candidate_of(MediaRemediation.objects.get()).unlink()
        self.worker()
        self.assertEqual((self.op(track)["state"], self.state("i.flac")), ("failed", self.before))

    def test_a_failing_database_disk_or_decoder(self):
        track = self.ready()
        for target, attribute, error in ((cue_markers, "apply_calculation", DatabaseError("gone")), (mp.os, "replace", OSError(5, "I/O error")),
                                         (mp, "_journal", OSError(28, "No space left on device")),
                                         (mp, "_decode", mp.PublicationFailed("decode", "it does not decode"))):
            real = getattr(target, attribute)

            def fails(*args, real=real, error=error, attribute=attribute, **kwargs):
                if attribute == "replace" and str(args[1]) != str(self.dest("i.flac")):
                    return real(*args, **kwargs)
                raise error
            with self.subTest(attribute), patch.object(target, attribute, side_effect=fails):
                self.worker()
                self.assertEqual(self.state("i.flac"), self.before)
                op = self.op(track)
                self.assertEqual(op["state"], "ready")
                self.assertIn("unchanged", op["detail"])
                self.assertEqual(self.originals(), [])
            self.approve(track)
        self.worker()
        self.assertEqual(self.op(track)["state"], "completed")

    def test_an_interrupted_preparation_starts_once_more_and_then_gives_up(self):
        track = self.flac("p.flac")
        self.upload(track, self.new("n.flac"))
        MediaRemediation.objects.update(state=S.PREPARING, attempts=1)
        with patch.object(mr, "run_next", return_value=False):
            self.worker()
        self.assertEqual(self.op(track)["state"], "pending")
        MediaRemediation.objects.update(state=S.PREPARING, attempts=2)
        self.worker()
        self.assertEqual(self.op(track)["state"], "failed")
        self.private_is_empty()

    def test_no_engine_open_sees_a_half_applied_file(self):
        track = self.ready()
        seen, real = [], mp._journal

        def look(prepared, xid, kept):
            real(prepared, xid, kept)
            thread = threading.Thread(target=lambda: (seen.append(mp.blocked("/nowhere") or mp._read_json(mp._file(prepared.dest, "json"))["operation"]),
                                                      seen.append(self.fenced(track)), connections.close_all()))
            thread.start()
            thread.join(20)
        with patch.object(mp, "_journal", side_effect=look):
            self.worker()
        self.assertEqual(seen, [MediaRemediation.objects.get().pk, True])

    def fenced(self, track):
        return bool(mp.blocked(track.filepath))

    def test_two_operators_decide_at_once(self):
        track = self.flac("two.flac")
        self.upload(track, self.new("n.flac"))
        self.worker()
        op, answers = self.op(track), []

        def act(run):
            try:
                run()
                answers.append("ok")
            except mr.Refused:
                answers.append("refused")
            finally:
                connections.close_all()
        threads = [threading.Thread(target=act, args=(run,)) for run in (
            lambda: mr.approve(track.pk, op["id"], user=self.user, token=op["token"]),
            lambda: mr.approve(track.pk, op["id"], user=self.user, token=op["token"]))]
        with patch.object(mr, "_wake"):
            [t.start() for t in threads]
            [t.join(30) for t in threads]
        self.assertEqual(sorted(answers), ["ok", "refused"])
        self.assertEqual(MediaRemediation.objects.get().state, "approved")

    def test_the_database_allows_one_open_operation(self):
        track = self.flac("one.flac")
        self.upload(track, self.new("n.flac"))
        with self.assertRaises(DatabaseError), transaction.atomic():
            MediaRemediation.objects.create(track_id=track.pk, kind="replace", folder="x", created_at=timezone.now())
        self.assertFalse(TrackAnalysisJob.objects.filter(state="failed").exists())
        self.assertFalse(MediaReview.objects.exists())
