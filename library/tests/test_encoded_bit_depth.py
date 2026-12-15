"""Track.bit_depth is the file's encoded precision (roadmap 3.11 FLAC-I): generated fixtures only."""
import shutil
import subprocess
import tempfile
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings

from library.management.commands import analyze_tracks
from library.management.commands.import_songs import parse_tags
from library.models import Artist, Category, CategoryKind, Track

FORMATS = {
    # name: (ffmpeg output arguments, encoded precision)
    "f16.flac": (["-c:a", "flac", "-sample_fmt", "s16"], 16),
    "f24.flac": (["-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24"], 24),
    "f32.flac": (["-c:a", "flac", "-sample_fmt", "s32", "-strict", "experimental"], 32),
    "w16.wav": (["-c:a", "pcm_s16le"], 16),
    "w24.wav": (["-c:a", "pcm_s24le"], 24),
    "w32.wav": (["-c:a", "pcm_s32le"], 32),
    "wfloat.wav": (["-c:a", "pcm_f32le"], 32),
    "a16.m4a": (["-c:a", "alac", "-sample_fmt", "s16p"], 16),
    "a24.m4a": (["-c:a", "alac", "-sample_fmt", "s32p", "-bits_per_raw_sample", "24"], 24),
    "aac.m4a": (["-c:a", "aac", "-b:a", "128k"], None),
    "l.mp3": (["-c:a", "libmp3lame", "-b:a", "128k"], None),
    "v.ogg": (["-c:a", "libvorbis"], None),
}


def make(path, args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:d=1",
                    "-ac", "2", *args, str(path)], check=True)


def decoded_sample_format(path):
    return subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=sample_fmt",
                           "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True).stdout.strip()


class EncodedBitDepthTests(TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category, _ = Category.objects.get_or_create(code="BitDepth", defaults={"name": "BitDepth", "kind": kind})
        self.folder = self.root / "BitDepth"
        self.folder.mkdir()
        override = override_settings(LIBRARY_ROOT=str(self.root), WAVEFORMS_DIR=str(self.root / "waveforms"))
        override.enable()
        self.addCleanup(override.disable)

    def test_metadata_reader_reports_encoded_precision_not_the_decoded_format(self):
        for name, (args, expected) in FORMATS.items():
            make(self.folder / name, args)
            _tags, info = parse_tags(self.folder / name)
            self.assertEqual(info.get("bit_depth"), expected, name)
        # The trap: a 24-bit FLAC decodes into 32-bit samples.
        self.assertEqual(decoded_sample_format(self.folder / "f24.flac"), "s32")

    def test_sync_registers_the_native_precision(self):
        path = self.folder / "f24.flac"
        make(path, FORMATS["f24.flac"][0])
        call_command("sync_track_file", str(path), stdout=mock.MagicMock())
        track = Track.objects.get(filepath=str(path))
        self.assertEqual((track.bit_depth, track.sample_rate, track.channels), (24, 44100, 2))

    def test_conversion_records_the_precision_of_the_new_flac(self):
        for name, expected in (("w16.wav", 16), ("w24.wav", 24), ("w32.wav", 24), ("wfloat.wav", 24)):
            source = self.folder / name
            make(source, FORMATS[name][0])
            artist, _ = Artist.get_or_create_ci("Tone")
            track = Track.objects.create(
                filepath=str(source), filename=name, format="wav", title=name, artist=artist, category=self.category,
                bit_depth=FORMATS[name][1], sample_rate=44100, channels=2, duration_seconds=1.0, ready2air=True,
                cue_out_seconds=0.9)
            before = Track.objects.filter(pk=track.pk).values(
                "duration_seconds", "sample_rate", "channels", "cue_out_seconds", "cue_marker_revision",
                "ready2air").get()
            new_path, new_name = analyze_tracks.transcode_lossless_to_flac(track.pk, str(source), name)
            track.refresh_from_db()
            self.assertEqual((track.filepath, track.format, track.bit_depth), (new_path, "flac", expected), name)
            self.assertEqual(Track.objects.filter(pk=track.pk).values(*before).get(), before)

    def test_an_unreadable_conversion_result_is_unknown_not_the_source_value(self):
        self.assertIsNone(analyze_tracks.flac_bit_depth(self.folder / "absent.flac"))

    def test_fix_unknown_artists_uses_the_converted_files_precision(self):
        source = self.folder / "Band - Tune.wav"
        make(source, FORMATS["w24.wav"][0])          # the stored 32 below is stale
        artist, _ = Artist.get_or_create_ci("Unknown Artist")
        Track.objects.create(filepath=str(source), filename=source.name, format="wav", title="Band - Tune",
                             artist=artist, category=self.category, bit_depth=32, sample_rate=44100, channels=2,
                             duration_seconds=1.0)
        out = StringIO()
        call_command("fix_unknown_artists", "--apply", stdout=out)
        self.assertTrue(Track.objects.filter(format="flac").exists(), out.getvalue())
        self.assertEqual(Track.objects.get(format="flac").bit_depth, 24)
        self.assertEqual(Track.objects.get(format="wav").bit_depth, 32)         # the original row is not rewritten
