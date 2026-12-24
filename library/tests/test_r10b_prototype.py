"""The FLAC checksum prototype (docs/r10b/prototype/native_md5.py), which the application does not use. Generated media only."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase

from library.management.commands import analyze_tracks as at
from library.services import audio_identity, cue_out, media_integrity as mi, range_analysis, stereo_analysis as sa
from library.tests import media_integrity_fixtures as fixtures

sys.path.insert(0, str(Path(settings.BASE_DIR) / "docs/r10b/prototype"))
import native_md5                                                        # noqa: E402

SETTINGS = (4410, 0.05, 2400)


class Corpus:
    folder = cases = None

    @classmethod
    def get(cls):
        if cls.folder is None:
            cls.folder = Path(tempfile.mkdtemp(prefix="r10b-"))
            cls.cases = fixtures.build(cls.folder)
        return cls


def tearDownModule():
    if Corpus.folder:
        shutil.rmtree(Corpus.folder)
        Corpus.folder = None


def released(path):
    try:
        return sa.analyze(str(path), audio_identity.stat_source(path), *SETTINGS)
    except sa.AnalysisFailed:
        return None


def measures(result):
    """Everything an analysis stores or calculates, except which method verified it."""
    length = result.times[-1]
    return {"identity": {k: v for k, v in result.identity.items() if k != "algorithm"}, "times": result.times,
            "envelope": result.envelope_db, "left": result.samples_left, "right": result.samples_right, "tail": result.tail,
            "window": result.window_seconds, "next_start": at.detect_next_start(result.times, result.envelope_db, length, -26.0),
            "cue_in": at.detect_cue_in(result.times, result.envelope_db, length, -45.0, 0.1),
            "cue_out": cue_out.propose(result.tail, result.identity, "threshold", -90.0)}


class Base(SimpleTestCase):
    def setUp(self):
        self.folder, self.cases = Corpus.get().folder, Corpus.cases
        self.scratch = Path(tempfile.mkdtemp(prefix="r10b-test-"))
        self.addCleanup(shutil.rmtree, self.scratch)


class NativeMD5Tests(Base):
    def made(self, name, *args, rate=44100, channels=2, seconds=8):
        path = self.scratch / name
        fixtures.ff("-f", "lavfi", "-i", f"anoisesrc=color=pink:amplitude=0.3:duration={seconds}:sample_rate={rate}:seed=5",
                    "-f", "lavfi", "-i", f"sine=700:sample_rate={rate}:duration={seconds}",
                    *(("-filter_complex", "[0][1]amerge=2") if channels == 2 else ("-map", "0:a")), *args, path)
        return path

    def facts(self, path):
        with open(path, "rb") as handle:
            return mi.structure(handle.fileno()).facts

    def both(self, path):
        plain = released(path)
        with native_md5.applied(self.facts(path)["bits"]) as found:
            result = sa.analyze(str(path), audio_identity.stat_source(path), *SETTINGS)
        # Nothing that D4-P stores may differ because of the additional branch.
        self.assertEqual((measures(result), result.strategy), (measures(plain), "single"))
        return found[0], self.facts(path)["md5"]

    def test_mono_and_stereo_at_every_qualified_rate_and_two_precisions(self):
        for rate in (22050, 32000, 44100, 48000, 88200, 96000, 192000):
            for channels in (1, 2):
                for bits, options in ((16, ("-sample_fmt", "s16")), (24, ("-sample_fmt", "s32", "-bits_per_raw_sample", 24))):
                    with self.subTest(rate=rate, channels=channels, bits=bits):
                        path = self.made(f"{rate}-{channels}-{bits}.flac", *options, rate=rate, channels=channels)
                        found, stated = self.both(path)
                        self.assertEqual(found, stated)
                        self.assertFalse(subprocess.run(["flac", "-t", "-s", path]).returncode)

    def test_the_precision_must_be_the_files_own(self):
        path = self.folder / "clean.flac"
        self.assertEqual(self.facts(path)["bits"], 24)
        with native_md5.applied(16) as found:
            sa.analyze(str(path), audio_identity.stat_source(path), *SETTINGS)
        self.assertNotEqual(found[0], self.facts(path)["md5"])

    def test_exchanged_channels_are_noticed(self):
        path = self.made("stereo.flac")
        swapped = self.scratch / "swapped.flac"
        fixtures.ff("-i", path, "-af", "pan=stereo|c0=c1|c1=c0", swapped)
        self.assertNotEqual(self.both(path)[0], self.both(swapped)[0])
        data, other = bytearray(path.read_bytes()), bytes.fromhex(self.facts(swapped)["md5"])
        data[26:42] = other
        path.write_bytes(data)
        found, stated = self.both(path)
        self.assertNotEqual(found, stated)

    def test_a_wrong_or_missing_checksum(self):
        right = self.facts(self.folder / "clean.flac")["md5"]
        self.assertEqual(self.both(self.folder / "clean.flac"), (right, right))
        found, stated = self.both(self.folder / "flac-wrong-md5.flac")      # passes today's strict decode
        self.assertEqual(found, right)
        self.assertNotEqual(stated, right)
        self.assertEqual(self.both(self.folder / "flac-no-md5.flac"), (right, "0" * 32))

    def test_a_damaged_or_cut_file_still_fails_the_decode(self):
        for name in ("flac-damaged.flac", "flac-cut.flac"):
            with self.subTest(name), native_md5.applied(24), self.assertRaises(sa.AnalysisFailed):
                sa.analyze(str(self.folder / name), audio_identity.stat_source(self.folder / name), *SETTINGS)

    def test_a_flac_cut_exactly_between_two_frames(self):
        """No frame is broken. The checksum tells, and so does STREAMINFO's sample count without any checksum."""
        data = (self.folder / "clean.flac").read_bytes()
        start = self.facts(self.folder / "clean.flac")["frames_start"]
        mark, at_byte = data[start:start + 2], len(data) // 2
        path, passed = self.scratch / "cut.flac", 0
        while (at_byte := data.find(mark, at_byte)) > 0 and not passed:
            path.write_bytes(data[:at_byte])
            strict = released(path)
            if strict:
                passed += 1
                found, stated = self.both(path)
                self.assertNotEqual(found, stated)
                self.assertNotEqual(strict.identity["frames"], self.facts(path)["total_samples"])
            at_byte += 1
        print("\nR10B-CUT a FLAC cut between frames passes today's strict decode:", bool(passed))

    def test_around_foreign_metadata_and_malformed_artwork(self):
        for name in ("flac-id3-both.flac", "flac-app-art.flac", "flac-noise-art.flac"):
            with self.subTest(name), native_md5.applied(self.facts(self.folder / name)["bits"]) as found:
                path = self.folder / name
                witness = audio_identity.stat_source(path)
                with self.assertRaises(sa.AnalysisFailed) as refused:
                    sa.analyze(str(path), witness, *SETTINGS)
                result = range_analysis.after_refusal(refused.exception, str(path), witness, *SETTINGS, timeout=60).result
            self.assertEqual(result.strategy, "single")
            self.assertEqual(found[0], self.facts(self.folder / name)["md5"])
