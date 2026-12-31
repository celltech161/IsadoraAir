"""Track.bit_depth is the file's encoded precision (roadmap 3.11 FLAC-I): generated fixtures only."""
import shutil
import subprocess
import tempfile
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from mutagen.mp4 import MP4, MP4Info

from library.management.commands import analyze_tracks
from library.management.commands.import_songs import encoded_bit_depth, parse_tags
from library.models import Artist, Category, CategoryKind, Track
from library.services import media_remediation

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
    # Lossy codecs in an importable .m4a: the container still carries a sample-size value (R7).
    "ac3.m4a": (["-c:a", "ac3", "-f", "mp4"], None),
    "eac3.m4a": (["-c:a", "eac3", "-f", "mp4"], None),
    "mp3in.m4a": (["-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp4"], None),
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
        for name, expected in (("w16.wav", 16), ("w24.wav", 24), ("w32.wav", None), ("wfloat.wav", None)):
            source = self.folder / name
            make(source, FORMATS[name][0])
            artist, _ = Artist.get_or_create_ci("Tone")
            track = Track.objects.create(
                filepath=str(source), filename=name, format="wav", title=name, artist=artist, category=self.category,
                bit_depth=FORMATS[name][1], sample_rate=44100, channels=2, duration_seconds=1.0, ready2air=True)
            row = (track.pk, str(source), name, 1.0, name, "Tone", "")
            with mock.patch.object(media_remediation, "loaded", return_value=""):
                outcome = analyze_tracks.analyze_one_track(row, (8000, 0.05, 800, -30.0, -30.0, 0.1), self.root / "waveforms", True)
            track.refresh_from_db()
            if expected is None:                     # a FLAC would keep only 24 of the 32 bits
                self.assertEqual((bool(outcome), outcome.code), (False, "not_convertible"))
                self.assertEqual((track.filepath, track.format, track.bit_depth, source.exists()), (str(source), "wav", 32, True))
                continue
            self.assertTrue(outcome, outcome.reason)
            self.assertEqual((track.filepath, track.format, track.bit_depth, source.exists()),
                             (str(source.with_suffix(".flac")), "flac", expected, False), name)
            self.assertEqual((track.sample_rate, track.channels, track.ready2air), (44100, 2, True))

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


class Mp4CodecIdentificationTests(TestCase):
    """R7: the container's sample size is kept only for a codec positively known to carry real precision."""

    def test_the_demonstrated_ac3_counterexample_stores_no_precision(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ac3.m4a"
            make(path, FORMATS["ac3.m4a"][0])
            info = MP4(path).info
            self.assertEqual(info.codec, "ac-3")
            self.assertGreater(info.bits_per_sample, 0)              # the value that was being mistaken for precision
            self.assertIsNone(parse_tags(path)[1]["bit_depth"])

    def test_lossless_lossy_and_unknown_codecs(self):
        def info(codec, bits):
            fake = mock.Mock(spec=MP4Info)
            fake.codec, fake.bits_per_sample = codec, bits
            return fake

        self.assertEqual(encoded_bit_depth(info("alac", 24)), 24)               # lossless, positively identified
        self.assertEqual(encoded_bit_depth(info("alac", 16)), 16)
        for codec in ("mp4a.40.2", "mp4a.40.5", "ac-3", "ec-3", "mp4a.6B", "mp4a.69", "opus", "fLaC", "xyz", "", None):
            self.assertIsNone(encoded_bit_depth(info(codec, 16)), codec)        # lossy, other or unidentified
        self.assertIsNone(encoded_bit_depth(info("alac", 0)))                    # a zero is no precision either

    def test_other_containers_are_unchanged(self):
        class Native:
            bits_per_sample = 24

        class Silent:
            pass

        self.assertEqual(encoded_bit_depth(Native()), 24)
        self.assertIsNone(encoded_bit_depth(Silent()))
