"""Qualification of the R10-B prototype (docs/r10b/), which the application does not use. Generated media only."""
import errno
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase

from library.management.commands import analyze_tracks as at
from library.services import audio_identity, cue_markers, cue_out, media_integrity as mi, stereo_analysis as sa, waveform_cache
from library.tests import media_integrity_fixtures as fixtures

sys.path.insert(0, str(Path(settings.BASE_DIR) / "docs/r10b/prototype"))
import format_aware as fa                                                # noqa: E402
import native_md5                                                        # noqa: E402
import probe_failure                                                     # noqa: E402

SETTINGS = (4410, 0.05, 2400)
DB_FREE = SimpleNamespace(cue_marker_revision=0, cue_marker_state={}, **{name: None for name in cue_markers.MARKERS})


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


def payload(path, result, *, extra=None):
    built = waveform_cache.build_payload(
        7, identity=result.identity, source=audio_identity.stat_source(path), writer="analysis", started_ns=time.time_ns(),
        analysis={"sample_rate": 4410, "window_seconds": result.window_seconds, "waveform_points": 2400},
        analysis_duration=result.times[-1], times=result.times, envelope_db=result.envelope_db,
        samples_left=result.samples_left, samples_right=result.samples_right, envelope_method=sa.ENVELOPE_METHOD)
    built["tail"] = result.tail
    return {**built, **(extra or {}), "marker_revision": 0, "markers": {name: None for name in cue_markers.MARKERS}}


class Base(SimpleTestCase):
    def setUp(self):
        self.folder, self.cases = Corpus.get().folder, Corpus.cases
        self.scratch = Path(tempfile.mkdtemp(prefix="r10b-test-"))
        self.addCleanup(shutil.rmtree, self.scratch)

    def analyze(self, path, **kwargs):
        path = self.folder / path
        return fa.analyze(str(path), audio_identity.stat_source(path), *SETTINGS, **kwargs)

    def stub(self, **programs):
        folder = self.scratch / "bin"
        folder.mkdir(exist_ok=True)
        for name, body in programs.items():
            (folder / name).write_text(f"#!/bin/sh\n{body}\n")
            (folder / name).chmod(0o755)
        return mock.patch.dict(os.environ, PATH=f"{folder}:{os.environ['PATH']}")


class CorpusTests(Base):
    def test_every_fixture(self):
        clean = {s: measures(released(self.folder / n)) for s, n in ((".mp3", "base.mp3"), (".flac", "clean.flac"))}
        table = []
        for name, (_expected, _codes, truth) in self.cases.items():
            with self.subTest(name, truth=truth):
                path = self.folder / name
                before, counted = audio_identity.stat_source(path), fa.Counted()
                strict = released(path)
                result, v = self.analyze(name, counted=counted)
                accepted = mi.inspect(path)
                table.append([name, v.outcome, v.completeness, v.code, len([p for p in counted.programs if p == "ffmpeg"])])
                self.assertEqual(before, audio_identity.stat_source(path))
                self.assertEqual(strict is not None, accepted.strict["verified"])
                self.assertEqual(result is not None, v.outcome in (fa.STRICT_FILE, fa.STRICT_RANGE))
                json.dumps(v.as_dict())
                if strict is not None:
                    self.assertEqual((v.outcome, v.whole_file, v.completeness), (fa.STRICT_FILE, "passed", mi.NOT_ASSESSED))
                    self.assertEqual((measures(result), result.identity), (measures(strict), strict.identity))
                    continue
                # Refused: the accepted inspector's answers, never the word strict_file, and no analysis without a range.
                self.assertEqual((v.whole_file, v.method, v.completeness), ("refused", accepted.method, accepted.completeness))
                self.assertEqual(v.findings, [f["code"] for f in accepted.findings])
                if v.outcome == fa.STRICT_RANGE:
                    self.assertTrue(v.warning_candidate)
                    self.assertEqual(result.identity["sha256"], accepted.identity["sha256"])
                    self.assertNotEqual(result.identity["algorithm"], audio_identity.ALGORITHM)
                    if not any(word in truth for word in ("missing", "wrong extension")):
                        self.assertEqual(measures(result), clean[path.suffix])
                    data = path.read_bytes()[v.audio_range["offset"]:v.audio_range["end"]]
                    source = (self.folder / ("base.mp3" if path.suffix == ".mp3" else "clean.flac")).read_bytes()
                    self.assertIn(data, source)         # exactly the audio's bytes
                else:
                    self.assertFalse(v.warning_candidate)
                    self.assertIsNone(v.audio_range)
        print("\nR10B-TABLE " + json.dumps(table))

    def test_files_that_d4p_decodes_in_two_passes(self):
        """Mono or unusual rates (MP3), several channels (FLAC): identity and waveform are two decodes, both of the range."""
        multichannel = self.scratch / "six.flac"
        fixtures.ff("-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=0.3:duration=8:sample_rate=48000:seed=9",
                    "-af", "aeval=val(0)|val(0)/2|val(0)/3|val(0)/4|val(0)/5|val(0)/6:c=5.1", multichannel)
        for source, target in ((self.folder / "clean-mono-48k-vbr.mp3", "mono.mp3"), (self.folder / "clean-mpeg2-22k.mp3", "low.mp3"),
                               (multichannel, "six-wrapped.flac")):
            with self.subTest(target):
                path, counted = self.scratch / target, fa.Counted()
                path.write_bytes(source.read_bytes() + (b"" if path.suffix == ".flac" else fixtures.lyrics3v2()) + fixtures.id3v1())
                self.assertIsNone(released(path))
                intact = released(source)
                result, v = self.analyze(path, counted=counted)
                self.assertEqual(v.outcome, fa.STRICT_RANGE, (v.reason, v.findings))
                self.assertNotEqual(result.strategy, "single")
                self.assertEqual(measures(result), measures(intact))
                self.assertGreaterEqual(counted.programs.count("ffmpeg"), 2)

    def test_an_incomplete_last_frame_is_never_analyzed(self):
        for name in ("terminal-id3.mp3", "terminal-lyrics.mp3", "terminal-counted.mp3", "terminal-stub.mp3"):
            with self.subTest(name):
                result, v = self.analyze(name)
                self.assertIsNone(result)
                self.assertEqual((v.outcome, v.method), (fa.DAMAGED, mi.NO_METHOD))

    def test_a_length_that_disagrees_is_no_range_analysis(self):
        with mock.patch.object(audio_identity, "duration_matches", return_value=False):
            result, v = self.analyze("lyrics3v2.mp3")
        self.assertIsNone(result)
        self.assertNotIn(v.outcome, (fa.STRICT_FILE, fa.STRICT_RANGE))


class OperationalTests(Base):
    def unanswered(self, name, code, **kwargs):
        result, v = self.analyze(name, **kwargs)
        self.assertIsNone(result)
        self.assertEqual((v.outcome, v.code, v.method), (fa.OPERATIONAL, code, mi.NO_METHOD), v.reason)

    def test_a_killed_missing_or_hanging_decoder_says_nothing_about_the_file(self):
        with self.stub(ffmpeg="kill -9 $$"):
            for name in ("base.mp3", "lyrics3v2.mp3", "clean.flac"):
                self.unanswered(name, "decoder_killed")
        with self.stub(ffmpeg="exec sleep 30"):
            self.unanswered("base.mp3", "time_limit", timeout=1.5)
        with mock.patch.dict(os.environ, PATH=str(self.scratch)):
            self.unanswered("base.mp3", "operational")

    def test_a_decoder_killed_only_during_the_range_decode(self):
        real = shutil.which("ffmpeg")
        for name in ("lyrics3v2.mp3", "flac-id3-tail.flac"):
            with self.stub(ffmpeg=f'case "$*" in *subfile*) kill -9 $$;; esac\nexec {real} "$@"'):
                self.unanswered(name, "decoder_killed")

    def test_a_file_replaced_during_the_fallback(self):
        path, other = self.scratch / "a.mp3", self.scratch / "b.mp3"
        real = mi.structure
        for replace_in_place in (False, True):
            shutil.copy(self.folder / "lyrics3v2.mp3", path)
            shutil.copy(self.folder / "stacked-no-header.mp3", other)

            def change(*args):
                if replace_in_place:
                    path.write_bytes(other.read_bytes())
                elif other.exists():
                    os.replace(other, path)
                return real(*args)
            with self.subTest(in_place=replace_in_place), mock.patch.object(mi, "structure", change):
                self.unanswered(path, "source_changed")

    def test_the_hooks_leave_nothing_behind(self):
        before = (mi._strict, sa.subprocess, audio_identity.subprocess)
        for name in ("lyrics3v2.mp3", "hole.mp3", "not-audio.mp3"):
            self.analyze(name)
        self.assertEqual(before, (mi._strict, sa.subprocess, audio_identity.subprocess))


class CompatibilityTests(Base):
    """What this release's own reader (unchanged since r0181) makes of a cache with the proposed identity."""

    def verdict(self, name, **changes):
        path = self.folder / name
        result, _ = self.analyze(name)
        built = payload(path, result, **changes)
        cache = self.scratch / "7.json"
        cache.write_text(json.dumps(built))
        track = SimpleNamespace(**{**vars(DB_FREE), "pk": 7, "filepath": str(path), "waveform_path": str(cache),
                                   "duration_seconds": result.times[-1]})
        return built, waveform_cache.validate(track), waveform_cache.current_audio_revision(track)

    def test_an_older_reader_shows_a_range_cache_and_trusts_nothing_from_it(self):
        extra = {"verification": {"method": "strict_audio_range", "inspector": fa.INSPECTOR, "completeness": "complete"}}
        for name in ("lyrics3v2.mp3", "flac-id3-both.flac"):
            built, verdict, revision = self.verdict(name, extra=extra)
            self.assertIsNone(waveform_cache.check_payload(built, 7))              # can be installed and restored
            self.assertEqual((verdict.status, verdict.displayable, verdict.trusted, revision),
                             (waveform_cache.UNVERIFIED_AUDIO, True, False, None))

    def test_a_label_beside_the_v1_identity_would_be_trusted_as_strict(self):
        """Why the identity itself must carry the method: an extra key alone is invisible to an older process."""
        path = self.folder / "lyrics3v2.mp3"
        result, _ = self.analyze("lyrics3v2.mp3")
        result.identity["algorithm"] = audio_identity.ALGORITHM
        cache = self.scratch / "7.json"
        cache.write_text(json.dumps(payload(path, result, extra={"verification": {"method": "strict_audio_range"}})))
        track = SimpleNamespace(**{**vars(DB_FREE), "pk": 7, "filepath": str(path), "waveform_path": str(cache),
                                   "duration_seconds": result.times[-1]})
        self.assertTrue(waveform_cache.validate(track).trusted)

    def test_repick_from_a_range_cache_gives_the_analysis_values(self):
        for name in ("lyrics3v2.mp3", "flac-id3-both.flac"):
            result, _ = self.analyze(name)
            built, length = payload(self.folder / name, result), result.times[-1]
            for next_db, cue_db in ((-26.0, -45.0), (-14.0, -20.0)):
                self.assertEqual(at.repick_from_payload(built, next_db, cue_db, 0.1), (
                    at.detect_next_start(result.times, result.envelope_db, length, next_db),
                    at.detect_cue_in(result.times, result.envelope_db, length, cue_db, 0.1)))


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
                result, v = self.analyze(name)
                self.assertEqual(v.outcome, fa.STRICT_RANGE)
            self.assertEqual(result.strategy, "single")
            self.assertEqual(found[0], self.facts(self.folder / name)["md5"])


class ProbeFailureTests(Base):
    def probe(self, path):
        return subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "json", str(path)],
                              capture_output=True)

    def test_unreadable_contents_stay_unreadable(self):
        for name in ("not-audio.mp3", "empty.mp3", "aac-cut.m4a"):
            with self.subTest(name):
                probe = self.probe(self.folder / name)
                self.assertNotEqual(probe.returncode, 0)
                self.assertEqual(probe_failure.classify(probe.returncode, probe.stderr), "unreadable")

    def test_failures_of_the_host_or_the_tool(self):
        locked = self.scratch / "locked.flac"
        locked.write_bytes(b"x")
        locked.chmod(0)
        for path in (locked, self.scratch / "gone.flac"):
            probe = self.probe(path)
            self.assertEqual(probe_failure.classify(probe.returncode, probe.stderr), "operational", probe.stderr)
        self.assertEqual(probe_failure.classify(-9, b""), "decoder_killed")
        self.assertEqual(probe_failure.classify(127, b"ffprobe: error while loading shared libraries: x"), "operational")
        self.assertEqual(probe_failure.classify(1, f"a.flac: {os.strerror(errno.ENOMEM)}\n"), "operational")
        self.assertEqual(probe_failure.classify(1, b"a.mp3: Something new\n"), "unreadable")
        self.assertEqual(probe_failure.classify(0, b""), "")

    def test_what_the_released_code_says_today(self):
        """The documented limitation, shown: a probe that ran out of memory looks like an unreadable file."""
        with self.stub(ffprobe='echo "x: Cannot allocate memory" >&2; exit 1'):
            with self.assertRaises(audio_identity.IdentityUnavailable) as caught:
                audio_identity.compute(self.folder / "base.mp3")
        self.assertEqual(caught.exception.code, "unreadable")
