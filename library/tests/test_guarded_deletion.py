"""The Library's Delete and Track Detail's Delete Track go through the same guard as the damaged-track bulk delete."""
import json
import os
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from library.models import (Artist, Category, CategoryKind, FXCart, LogItem, MediaRemediation, PlayEvent, Playlist,
                            PlaylistItem, PlaylistLog, Rotation, RotationSlot, Track, VoiceTrack)
from library.services import guarded_deletion, track_deletion
from library.tests.engine_fixtures import fresh_engine


class _Deletions:
    """A library, waveforms, an engine and an operator of the test's own. ``commit``: in a TestCase nothing ever commits."""

    def commit(self):
        return self.captureOnCommitCallbacks(execute=True)

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.library, self.waves = self.root / "library", self.root / "waves"
        self.library.mkdir()
        self.waves.mkdir()
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.library), WAVEFORMS_DIR=str(self.waves),
                                            SECURE_SSL_REDIRECT=False))
        self.enterContext(patch.object(track_deletion, "SOURCE_FRESHNESS_GRACE_SECONDS", 0))
        self.engine = fresh_engine(self)
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category = Category.objects.create(code="GUARD", name="Guard", kind=kind)
        self.artist = Artist.objects.create(name="Guard Artist")
        self.user = User.objects.create_superuser("guard-op", "guard@example.invalid", "pw")
        self.client.force_login(self.user)
        (self.library / "keeps the folder non-empty").write_text("x")

    def track(self, title):
        path = self.library / f"{title}.flac"
        path.write_bytes(title.encode())
        track = Track.objects.create(title=title, artist=self.artist, category=self.category, filepath=str(path),
                                     filename=path.name, duration_seconds=10.0, format="flac", ready2air=True)
        wave = self.waves / f"{track.pk}.json"
        wave.write_text("{}")
        Track.objects.filter(pk=track.pk).update(waveform_path=str(wave))
        track.refresh_from_db()
        return track

    def post(self, body, status=200, client=None):
        with self.commit():
            answer = (client or self.client).post(reverse("library:api-track-bulk"), data=json.dumps(body),
                                                  content_type="application/json")
        self.assertEqual(answer.status_code, status, answer.content)
        return answer.json()

    def preview(self, *tracks):
        return self.post({"action": "delete_preview", "ids": [t.pk for t in tracks]})

    def remove(self, track, **headers):
        with self.commit():
            return self.client.delete(reverse("library:api-track-detail", args=[track.pk]), headers=headers)

    def uses(self):
        """One Track for every kind of use, and what is said about it."""
        made = {name: self.track(name) for name in (
            "listed", "slotted", "loaded", "queued", "scheduled", "voiced", "carted", "repairing", "played")}
        PlaylistItem.objects.create(playlist=Playlist.objects.create(name="Morning"), track=made["listed"], position=1)
        RotationSlot.objects.create(rotation=Rotation.objects.create(name="Clock"), track=made["slotted"], position=1)
        self.engine(decks={"A": {"track_id": made["loaded"].pk}, "B": None}, queue=[{"track_id": made["queued"].pk}])
        later = timezone.localtime() + timedelta(hours=2)
        log = PlaylistLog.objects.create(date=later.date(), hour=later.hour)
        LogItem.objects.create(playlist_log=log, position=1, track=made["scheduled"], scheduled_time=later)
        VoiceTrack.objects.create(track=made["voiced"], position="intro")
        FXCart.objects.create(name="cart", filepath=made["carted"].filepath)
        MediaRemediation.objects.create(track_id=made["repairing"].pk, kind="repair", folder="guard",
                                        created_at=timezone.now(), requested_by=self.user)
        PlayEvent.objects.create(track=made["played"], started_at=timezone.now(), track_title="played",
                                 track_artist="Guard Artist")
        said = {"listed": "playlist 'Morning'", "slotted": "'Clock'", "loaded": "loaded on a playback deck",
                "queued": "upcoming queue", "scheduled": "current or upcoming log hour", "voiced": "voice tracks",
                "carted": "sound effects cart", "repairing": "repair or replacement", "played": "started playing recently"}
        return made, said


class GuardedDeletionTests(_Deletions, TestCase):
    def test_nothing_in_use_is_deleted_by_either_page(self):
        made, said = self.uses()
        free = self.track("free")
        shown = self.preview(free, *made.values())
        rows = {row["id"]: row["reasons"] for row in shown["rows"]}
        self.assertEqual(rows[free.pk], [])
        for name, track in made.items():
            self.assertIn(said[name], "; ".join(rows[track.pk]), name)
            answer = self.remove(track)
            self.assertEqual(answer.status_code, 409, name)
            self.assertIn(said[name], answer.json()["error"], name)
        self.assertEqual(Track.objects.count(), 10, "a preview and a refusal change nothing")
        self.assertEqual([pk for pk, _ in guarded_deletion.signed(shown["token"], self.user)], [free.pk])
        answer = self.post({"action": "delete", "token": shown["token"]})
        self.assertEqual((answer["deleted"], answer["blocked"]), (1, []))
        self.assertFalse(Path(free.filepath).exists())
        self.assertFalse((self.waves / f"{free.pk}.json").exists())
        for track in made.values():
            self.assertTrue(Path(track.filepath).exists(), track.title)

    def test_without_a_current_engine_state_nothing_is_deleted(self):
        track = self.track("unknown")
        self.engine(timestamp=1)
        shown = self.preview(track)
        self.assertEqual(shown["token"], "")
        self.assertIn("cannot be confirmed", shown["rows"][0]["reasons"][0])
        self.assertEqual(self.remove(track).status_code, 409)
        self.assertTrue(Path(track.filepath).exists())

    def test_what_changed_after_it_was_shown_is_left_alone(self):
        replaced, scheduled, gone, good = [self.track(n) for n in ("replaced", "scheduled", "gone", "good")]
        shown = self.preview(replaced, scheduled, gone, good)
        Path(replaced.filepath).write_bytes(b"a repaired file, under the same name")
        later = timezone.localtime() + timedelta(hours=2)
        log = PlaylistLog.objects.create(date=later.date(), hour=later.hour)
        LogItem.objects.create(playlist_log=log, position=1, track=scheduled, scheduled_time=later)
        Track.objects.filter(pk=gone.pk).delete()
        answer = self.post({"action": "delete", "token": shown["token"]})
        self.assertEqual(answer["deleted"], 1)
        said = {row["id"]: row["reason"] for row in answer["blocked"]}
        self.assertIn("file changed", said[replaced.pk])
        self.assertIn("log hour", said[scheduled.pk])
        self.assertIn("no longer exists", said[gone.pk])
        self.assertEqual(Path(replaced.filepath).read_bytes(), b"a repaired file, under the same name")

    def test_track_detail_names_the_file_it_showed(self):
        track = self.track("detail")
        shown = guarded_deletion.revision(track)
        os.utime(track.filepath, ns=(1, 1))
        answer = self.remove(track, **{"X-Track-Revision": shown})
        self.assertEqual(answer.status_code, 409)
        self.assertIn("file changed", answer.json()["error"])
        page = self.client.get(f"/track/{track.pk}/")
        self.assertContains(page, "'X-Track-Revision': playerRevision")
        self.assertEqual(self.remove(track, **{"X-Track-Revision": guarded_deletion.revision(track)}).status_code, 200)
        self.assertFalse(Track.objects.filter(pk=track.pk).exists())

    def test_play_history_stays(self):
        track = self.track("history")
        long_ago = timezone.now() - timedelta(days=30)
        event = PlayEvent.objects.create(track=track, started_at=long_ago, ended_at=long_ago, track_title="history",
                                         track_artist="Guard Artist")
        log = PlaylistLog.objects.create(date=long_ago.date(), hour=1)
        item = LogItem.objects.create(playlist_log=log, position=1, track=track, scheduled_time=long_ago,
                                      played_at=long_ago)
        self.assertEqual(self.remove(track).status_code, 200)
        event.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual((event.track_title, event.track_artist, event.track_id, item.track_id),
                         ("history", "Guard Artist", None, None))

    def test_a_track_whose_file_is_already_gone_can_still_be_removed(self):
        track = self.track("away")
        Path(track.filepath).unlink()
        self.assertEqual(self.preview(track)["rows"][0]["reasons"], [])
        self.assertEqual(self.remove(track).status_code, 200)

    def test_the_token_is_one_operators_and_the_old_request_is_refused(self):
        track = self.track("signed")
        shown = self.preview(track)
        other = User.objects.create_superuser("other", "other@example.invalid", "pw")
        second = self.client_class()
        second.force_login(other)
        self.post({"action": "delete", "token": shown["token"]}, status=409, client=second)
        self.post({"action": "delete", "token": shown["token"] + "x"}, status=409)
        self.assertTrue(self.post({"action": "delete", "ids": [track.pk]}, status=410)["retired"])
        self.post({"action": "delete_preview", "ids": ["1"]}, status=400)
        nobody = self.client_class()
        nobody.force_login(User.objects.create_user("nobody", "n@example.invalid", "pw"))
        for body in ({"action": "delete_preview", "ids": [track.pk]}, {"action": "delete", "token": shown["token"]}):
            with self.captureOnCommitCallbacks(execute=True):
                answer = nobody.post(reverse("library:api-track-bulk"), data=json.dumps(body),
                                     content_type="application/json")
            self.assertIn(answer.status_code, (302, 403))
        self.assertTrue(Track.objects.filter(pk=track.pk).exists())
