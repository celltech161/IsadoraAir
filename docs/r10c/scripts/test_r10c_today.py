"""R10-C phase A: what r0183 does today with audio that its own checks refuse. Characterization only: a passing test proves
the present behaviour, including the gaps. Copy to library/tests/ and run it in the isolated runner; it is not part of the suite.

Generated audio, a temporary Library and a test database."""
import json
import shutil
import tempfile
from io import StringIO
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from authz.models import Capability
from library.management.commands.sync_track_file import sync_track_file
from library.models import AnalysisConfig, Artist, Category, CategoryKind, LogItem, PlaylistLog, Track
from library.services import log_builder, media_publication
from library.services import engine as eng
from library.tests import media_integrity_fixtures as fixtures


class Today(TransactionTestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="r10c-"))
        self.addCleanup(shutil.rmtree, self.folder)
        self.root = self.folder / "music"
        (self.root / "R10C").mkdir(parents=True)
        (self.folder / "waves").mkdir()
        settings = override_settings(LIBRARY_ROOT=str(self.root), WAVEFORMS_DIR=str(self.folder / "waves"),
                                     TRACK_ANALYSIS_BACKEND="d4p")
        settings.enable()
        self.addCleanup(settings.disable)
        AnalysisConfig.load()
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category = Category.objects.create(code="R10C", name="R10C", kind=kind)
        self.artist = Artist.objects.create(name="Generated")
        self.good, self.bad = self.folder / "good.mp3", self.folder / "bad.mp3"
        fixtures.ff("-f", "lavfi", "-i", "sine=440:duration=12", "-ac", 2, "-b:a", "128k", "-write_xing", 0, "-id3v2_version", 0, self.good)
        data = bytearray(self.good.read_bytes())
        data[len(data) // 2:len(data) // 2 + 6000] = b"\x55" * 6000                  # a hole in the middle
        self.bad.write_bytes(data)
        for slug in ("library.upload", "playout.queue_manage", "schedule.edit"):       # flushed between tests
            Capability.objects.get_or_create(slug=slug)
        self.user = User.objects.create_superuser("r10c", "r10c@example.invalid", "x")
        self.client.force_login(self.user)
        self.client.defaults.update({"wsgi.url_scheme": "https", "HTTP_X_FORWARDED_PROTO": "https"})

    def track(self, source, name="t.mp3", **values):
        path = self.root / "R10C" / name
        shutil.copyfile(source, path)
        return Track.objects.create(**{**dict(filepath=str(path), filename=name, format="mp3", title=name, artist=self.artist,
                                              category=self.category, duration_seconds=12.0), **values})

    def item(self, track):
        now = timezone.localtime()
        log, _ = PlaylistLog.objects.get_or_create(date=now.date(), hour=now.hour, defaults={"status": "approved"})
        return LogItem.objects.create(playlist_log=log, position=log.items.count(), scheduled_time=now, track=track,
                                      track_title=track.title, category=self.category)

    def opens(self, track):
        with eng._deck_open_authority(LogItem.objects.select_related("track").get(pk=self.item(track).pk)) as (allowed, reason):
            return allowed is not None, reason

    def test_a_browser_upload_of_damaged_audio_becomes_a_track_and_can_be_approved(self):
        answer = self.client.post("/api/library/upload/", {"category_id": self.category.pk, "files": SimpleUploadedFile(
            "bad.mp3", self.bad.read_bytes())}).json()
        track = Track.objects.get(pk=answer["results"][0]["track_id"])
        self.assertFalse(track.ready2air)
        call_command("analyze_tracks", stdout=StringIO())
        self.assertEqual(track.analysis_job.state, "failed")
        track.refresh_from_db()
        track.ready2air = True                                      # the operator's approval; nothing objects
        track.save()
        self.assertIn(track, log_builder._tracks_for_category(self.category))
        self.assertEqual(self.opens(track), (True, None))

    def test_a_ready_track_whose_audio_is_found_damaged_stays_ready(self):
        track = self.track(self.bad, ready2air=True)
        call_command("analyze_tracks", stdout=StringIO())
        track.refresh_from_db()
        self.assertEqual(track.analysis_job.state, "failed")
        self.assertTrue(track.ready2air)
        self.assertIn(track, log_builder._tracks_for_category(self.category))

    def test_ready_to_air_is_not_asked_when_a_deck_opens(self):
        self.assertEqual(self.opens(self.track(self.good, ready2air=False)), (True, None))

    def test_the_console_inserts_a_track_that_is_not_ready(self):
        track = self.track(self.good, ready2air=False)
        first = self.item(self.track(self.good, "first.mp3", ready2air=True))
        state = ([first], 0)
        with mock.patch("library.views._read_engine_queue_state", return_value=state):
            answer = self.client.post("/api/engine/queue/insert/", json.dumps({"track_id": track.pk}), content_type="application/json")
        self.assertEqual(answer.status_code, 200)
        self.assertTrue(LogItem.objects.filter(track=track).exists())

    def test_song_swap_refuses_one(self):
        from webrequests.services import track_is_available
        self.assertFalse(track_is_available(self.track(self.good, ready2air=False)))

    def test_a_draft_log_takes_one(self):
        item = self.item(self.track(self.good, ready2air=True))
        PlaylistLog.objects.update(status="draft")
        track = self.track(self.good, "other.mp3", ready2air=False)
        answer = self.client.patch(f"/api/log/item/{item.pk}/swap/", json.dumps({"track_id": track.pk}), content_type="application/json")
        self.assertEqual(answer.status_code, 200)

    def test_the_unguarded_sync_makes_the_track_ready_before_it_knows_the_audio(self):
        track = self.track(self.good, ready2air=False)
        shutil.copyfile(self.bad, track.filepath)                    # a delivery script replaces the file itself
        with self.assertRaises(CommandError):
            sync_track_file(track.filepath)
        track.refresh_from_db()
        self.assertTrue(track.ready2air)

    def test_guarded_publication_keeps_the_last_good_audio(self):
        path = self.root / "R10C" / "show.mp3"
        media_publication.publish([(self.good, path)])
        before = path.read_bytes()
        with self.assertRaises(media_publication.PublicationFailed) as failed:
            media_publication.publish([(self.bad, path)])
        self.assertEqual(failed.exception.last_good, "retained")
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(list((self.root / media_publication.CONTROL_DIRNAME / "staging").glob("*")))   # and nothing is kept to review

    def test_guarded_publication_approves_what_an_operator_had_withdrawn(self):
        path = self.root / "R10C" / "show.mp3"
        media_publication.publish([(self.good, path)])
        Track.objects.update(ready2air=False)
        media_publication.publish([(self.good, path)])
        self.assertTrue(Track.objects.get().ready2air)

    def test_import_songs_and_a_damaged_new_file(self):
        shutil.copyfile(self.bad, self.root / "R10C" / "found.mp3")
        said = StringIO()
        call_command("import_songs", str(self.root), stdout=said, stderr=said)
        print("\nIMPORT_SONGS", Track.objects.count(), "|", " ".join(said.getvalue().replace(str(self.root), "").split())[-300:])

    def test_import_songs_leaves_a_replaced_ready_track_ready(self):
        track = self.track(self.good, ready2air=True, next_start_seconds=11.0)
        shutil.copyfile(self.bad, track.filepath)
        call_command("import_songs", str(self.root), stdout=StringIO(), stderr=StringIO())
        track.refresh_from_db()
        self.assertEqual((track.ready2air, track.next_start_seconds), (True, 11.0))

    def test_a_cart_accepts_anything_with_an_audio_extension(self):
        with mock.patch("library.views.FX_CART_UPLOAD_DIR", self.folder / "carts"):
            answer = self.client.post("/api/fx/cart-upload/", {"file": SimpleUploadedFile("bad.mp3", b"not audio")})
        self.assertEqual(answer.status_code, 200)
