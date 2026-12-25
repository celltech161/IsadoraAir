"""Track source playback/download endpoint and Track Detail UI regressions."""

import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.http import FileResponse
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone as station_time
from django.utils.http import parse_header_parameters
from django.utils.translation import override as language_override

from library.models import Artist, Track


User = get_user_model()


@override_settings(SECURE_SSL_REDIRECT=False)
class TrackAudioDownloadTests(TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.source_dir = Path(self.tempdir.name) / "private-library" / "album"
        self.source_dir.mkdir(parents=True)
        self.artist = Artist.objects.create(name="Download Test Artist")
        self.staff = User.objects.create_superuser(
            "downloadstaff", "downloadstaff@example.invalid", "pw"
        )
        self.client.force_login(self.staff)

    def make_track(self, filename="Prince - 1999.flac", content=b"original-audio"):
        source = self.source_dir / filename
        source.write_bytes(content)
        track = Track.objects.create(
            filepath=str(source),
            filename=filename,
            format=source.suffix.lstrip(".").lower(),
            title=source.stem,
            artist=self.artist,
        )
        return track, source

    def test_date_added_shows_original_creation_in_station_time_after_metadata_edit(self):
        track, _ = self.make_track()
        created = datetime(2026, 7, 4, 2, 15, tzinfo=timezone.utc)
        modified = datetime(2026, 12, 1, 3, 45, tzinfo=timezone.utc)
        Track.objects.filter(pk=track.pk).update(created_at=created, updated_at=modified)
        response = self.client.patch(
            reverse("library:api-track-detail", args=[track.pk]),
            data=json.dumps({"title": "Updated metadata", "created_at": modified.isoformat()}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        track.refresh_from_db()
        self.assertEqual(track.title, "Updated metadata")
        self.assertEqual(track.created_at, created)

        with station_time.override("America/Chicago"), language_override("en-us"):
            page = self.client.get(reverse("library:track-detail", args=[track.pk]))
            self.assertContains(
                page, '<div class="field-row"><label>Last Played</label><span class="field-static">Never</span></div>',
                html=True,
            )
            Track.objects.filter(pk=track.pk).update(last_played_at=created)
            page = self.client.get(reverse("library:track-detail", args=[track.pk]))

        display = "July 3, 2026, 9:15 p.m."
        self.assertContains(
            page, '<div class="field-row"><label>Date Added</label>'
            f'<time class="field-static" datetime="2026-07-03T21:15:00-05:00">{display}</time></div>',
            html=True,
        )
        self.assertContains(
            page, '<div class="field-row"><label>Last Played</label>'
            f'<span class="field-static">{display}</span></div>',
            html=True,
        )

    def test_recreating_a_deleted_track_gives_it_a_new_creation_date(self):
        track, _ = self.make_track()
        created = datetime(2026, 1, 1, tzinfo=timezone.utc)
        Track.objects.filter(pk=track.pk).update(created_at=created)
        original_id = track.pk
        track.delete()
        replacement, _ = self.make_track()
        self.assertNotEqual(replacement.pk, original_id)
        self.assertGreater(replacement.created_at, created)

    @staticmethod
    def response_bytes(response):
        return b"".join(response.streaming_content)

    def test_authorized_download_streams_original_bytes_as_attachment(self):
        original = b"\x00\x01original codec bytes\xff" * 100
        track, source = self.make_track(content=original)

        response = self.client.get(
            reverse("library:api-track-download", args=[track.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response, FileResponse)
        self.assertTrue(response.streaming)
        self.assertEqual(self.response_bytes(response), original)
        disposition, params = parse_header_parameters(
            response["Content-Disposition"]
        )
        self.assertEqual(disposition, "attachment")
        self.assertEqual(params["filename"], source.name)

    def test_filename_is_safe_basename_and_never_leaks_source_directory(self):
        track, source = self.make_track(filename='Station "ID".wav')
        url = reverse("library:api-track-download", args=[track.pk])

        response = self.client.get(url)

        self.assertNotIn(str(source.parent), url)
        self.assertNotIn(str(source.parent), response["Content-Disposition"])
        disposition, params = parse_header_parameters(
            response["Content-Disposition"]
        )
        self.assertEqual(disposition, "attachment")
        self.assertEqual(params["filename"], source.name)
        self.response_bytes(response)

    def test_download_404s_for_unknown_track(self):
        response = self.client.get(
            reverse("library:api-track-download", args=[999999999])
        )
        self.assertEqual(response.status_code, 404)

    def test_download_404s_when_track_has_no_configured_file(self):
        track = Track.objects.create(
            filepath="",
            filename="",
            format="",
            title="No File",
            artist=self.artist,
        )
        response = self.client.get(
            reverse("library:api-track-download", args=[track.pk])
        )
        self.assertEqual(response.status_code, 404)

    def test_playback_and_download_share_missing_file_behavior(self):
        track, source = self.make_track()
        source.unlink()

        audio = self.client.get(reverse("library:api-track-audio", args=[track.pk]))
        download = self.client.get(
            reverse("library:api-track-download", args=[track.pk])
        )

        self.assertEqual(audio.status_code, 404)
        self.assertEqual(download.status_code, 404)
        self.assertEqual(audio.json(), {"error": "File not found on disk"})
        self.assertNotContains(audio, str(source), status_code=404)
        self.assertNotContains(download, str(source), status_code=404)

    def test_unreadable_file_fails_cleanly_without_leaking_path(self):
        track, source = self.make_track()

        with patch.object(Path, "open", side_effect=PermissionError("denied")):
            audio = self.client.get(
                reverse("library:api-track-audio", args=[track.pk])
            )
            download = self.client.get(
                reverse("library:api-track-download", args=[track.pk])
            )

        self.assertEqual(audio.status_code, 404)
        self.assertEqual(download.status_code, 404)
        self.assertNotContains(audio, str(source), status_code=404)
        self.assertNotContains(download, str(source), status_code=404)

    def test_read_only_roles_cannot_see_or_directly_use_download(self):
        track, _source = self.make_track()
        download_url = reverse("library:api-track-download", args=[track.pk])

        for index, group_name in enumerate(("Contributor", "remote_dj")):
            with self.subTest(group=group_name):
                user = User.objects.create_user(
                    f"readonly{index}", f"readonly{index}@example.invalid", "pw"
                )
                Group.objects.get(name=group_name).user_set.add(user)
                self.client.force_login(user)

                detail = self.client.get(
                    reverse("library:track-detail", args=[track.pk])
                )
                direct = self.client.get(download_url)

                self.assertEqual(detail.status_code, 200)
                self.assertNotContains(detail, "Download Audio")
                self.assertNotContains(detail, download_url)
                self.assertNotContains(detail, "File Path")
                self.assertEqual(direct.status_code, 403)

    def test_track_detail_shows_download_and_folder_only_to_those_who_manage_tracks(self):
        track, source = self.make_track()
        detail_url = reverse("library:track-detail", args=[track.pk])
        download_url = reverse("library:api-track-download", args=[track.pk])

        response = self.client.get(detail_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Download Audio")
        self.assertContains(response, download_url)
        self.assertContains(response, source.name)
        self.assertContains(response, str(source.parent), count=1)              # File Info's File Path
        self.assertNotContains(response, str(source))                           # never the whole path in one piece

    def test_existing_audio_full_and_range_responses_are_unchanged(self):
        content = b"0123456789abcdefghijklmnopqrstuvwxyz"
        track, _source = self.make_track(filename="range-test.mp3", content=content)
        url = reverse("library:api-track-audio", args=[track.pk])

        full = self.client.get(url)
        self.assertEqual(full.status_code, 200)
        self.assertIsInstance(full, FileResponse)
        self.assertNotIn("attachment", full.get("Content-Disposition", ""))
        self.assertEqual(full["Accept-Ranges"], "bytes")
        self.assertEqual(self.response_bytes(full), content)

        partial = self.client.get(url, HTTP_RANGE="bytes=2-5")
        self.assertEqual(partial.status_code, 206)
        self.assertEqual(partial.content, content[2:6])
        self.assertEqual(partial["Content-Range"], f"bytes 2-5/{len(content)}")
        self.assertEqual(partial["Accept-Ranges"], "bytes")

    def test_download_keeps_bytes_that_flac_preview_intentionally_skips(self):
        id3_prefix = b"ID3\x04\x00\x00\x00\x00\x00\x03abc"
        flac_payload = b"fLaC\x00\x00source-payload"
        original = id3_prefix + flac_payload
        track, _source = self.make_track(
            filename="tagged.flac", content=original
        )

        audio = self.client.get(
            reverse("library:api-track-audio", args=[track.pk])
        )
        download = self.client.get(
            reverse("library:api-track-download", args=[track.pk])
        )

        self.assertEqual(self.response_bytes(audio), flac_payload)
        self.assertEqual(self.response_bytes(download), original)

    def test_large_download_uses_streaming_file_response(self):
        track, _source = self.make_track(
            filename="large-source.mp3", content=b"x" * (4 * 1024 * 1024)
        )

        response = self.client.get(
            reverse("library:api-track-download", args=[track.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response, FileResponse)
        self.assertTrue(response.streaming)
        self.assertFalse(hasattr(response, "content"))
