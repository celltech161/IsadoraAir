"""r0199: the bitrate shown in Track Detail's File Info, on real files of each format."""
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import mutagen
from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase, TestCase
from mutagen.flac import Picture
from mutagen.id3 import APIC
from mutagen.mp4 import MP4Cover

from library.models import Artist, Category, CategoryKind, Track
from library.services import bitrate


def make(path, *args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=d=6:c=pink:r=44100:seed=1", "-ac", "2",
                    *args, str(path)], check=True, timeout=60)
    return path


class Formats(SimpleTestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def check(self, name, args, kind, low, high, duration=6.0):
        found = bitrate.of(str(make(self.dir / name, *args)), duration)
        self.assertEqual(found["kind"], kind, found)
        self.assertTrue(low <= found["kbps"] <= high, found)
        return found["text"]

    def test_each_format(self):
        self.assertEqual(self.check("c.mp3", ("-b:a", "192k"), "constant", 192, 192), "192 kbps, constant")
        self.assertRegex(self.check("v.mp3", ("-q:a", "4"), "variable", 75, 90), r"^\d+ kbps average, variable$")
        self.check("f.flac", (), "lossless", 900, 1000)
        self.assertEqual(self.check("w.wav", (), "uncompressed", 1411, 1411), "1,411 kbps, uncompressed")
        self.check("w.aiff", (), "uncompressed", 1411, 1411)
        self.check("a.m4a", ("-c:a", "aac", "-b:a", "128k"), "average", 120, 135)
        self.check("alac.m4a", ("-c:a", "alac"), "lossless", 1200, 1400)            # its header states 2117
        self.check("o.ogg", (), "about", 70, 95)
        self.check("o.opus", (), "about", 50, 80)

    def test_an_mp3_without_a_header_is_not_judged_by_its_first_frame(self):
        self.check("c.mp3", ("-b:a", "128k", "-write_xing", "0"), "constant", 128, 128)
        self.check("v.mp3", ("-q:a", "4", "-write_xing", "0"), "variable", 75, 90)
        self.assertEqual(bitrate.of(str(self.dir / "v.mp3"))["text"], "Unknown")     # without a decoded length

    def test_cover_art_does_not_count(self):
        art = b"\xff\xd8" + bytes(2_000_000)
        for name, args, kind in (("x.mp3", ("-b:a", "128k", "-write_xing", "0"), "constant"), ("x.m4a", ("-c:a", "aac", "-b:a", "128k"), "average"),
                                 ("x.flac", (), "lossless")):
            path = make(self.dir / name, *args)
            before = bitrate.of(str(path), 6.0)
            audio = mutagen.File(str(path))
            if name.endswith("mp3"):
                audio.tags is None and audio.add_tags()
                audio.tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="", data=art))
            elif name.endswith("m4a"):
                audio["covr"] = [MP4Cover(art)]
            else:
                picture = Picture()
                picture.data = art
                audio.add_picture(picture)
            audio.save()
            with self.subTest(name):
                self.assertEqual((before["kind"], bitrate.of(str(path), 6.0)), (kind, before))

    def test_what_cannot_be_said(self):
        self.assertEqual(bitrate.of(str(self.dir / "gone.flac"))["text"], "Unavailable: the file is not there")
        self.assertEqual(bitrate.of("")["kind"], "missing")
        for name, data in (("t.flac", b"fLaC\x00"), ("t.mp3", b"ID3\x04"), ("t.m4a", b"\x00\x00\x00\x08ftyp"), ("t.txt", b"text"), ("e.mp3", b"")):
            (self.dir / name).write_bytes(data)
            found = bitrate.of(str(self.dir / name), 6.0)
            with self.subTest(name):
                self.assertIsNone(found["kbps"])
                self.assertTrue(found["text"].startswith(("Unavailable", "Unknown")))
        path = make(self.dir / "ok.flac")
        path.chmod(0)
        self.assertEqual(bitrate.of(str(path))["kind"], "unreadable")


class Page(TestCase):
    def test_track_detail_shows_it_and_the_library_does_not_read_files(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = make(folder / "c.mp3", "-b:a", "192k")
        kind = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})[0]
        track = Track.objects.create(filepath=str(path), filename=path.name, title="T", artist=Artist.objects.create(name="A"),
                                     category=Category.objects.create(code="BR", name="BR", kind=kind), duration_seconds=6, format="mp3")
        client = Client()
        client.force_login(get_user_model().objects.create_superuser("br"))
        self.assertContains(client.get(f"/track/{track.pk}/", secure=True), '<span class="field-static" id="fileBitrate">192 kbps, constant</span>')
        self.assertEqual(client.get(f"/api/tracks/{track.pk}/", secure=True).json()["bitrate"]["kbps"], 192)
        with patch.object(bitrate, "of", side_effect=AssertionError("read a file")):
            self.assertEqual(client.get("/api/tracks/", secure=True).status_code, 200)
        path.unlink()
        self.assertContains(client.get(f"/track/{track.pk}/", secure=True), "Unavailable: the file is not there")
