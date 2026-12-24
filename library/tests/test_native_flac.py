"""FLAC's own checksum and sample count, from the decode D4-P makes anyway (docs/FLAC_VERIFICATION.md). The reference is the
``flac`` program, and for the checksum also the samples the file was made from. Generated media only."""
import contextlib
import errno
import hashlib
import json
import os
import random
import selectors
import shutil
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, TransactionTestCase

from library.models import Track, TrackAnalysisJob, TrackIntegrityCheck
from library.services import analysis_jobs, audio_identity, media_integrity as integrity, media_publication, media_structure, \
    native_flac as nf, stereo_analysis as sa, waveform_cache
from library.tests import media_integrity_fixtures as fixtures
from library.tests.test_media_publication import Fixture, make
from library.tests.test_range_analysis import SETTINGS, Programs, _Files, _Station, analyze, measures
from library.tests import test_range_analysis
from monitoring.models import SystemEvent

GUID = bytes.fromhex("000000001000800000aa00389b71")


def tearDownModule():
    test_range_analysis.tearDownModule()


def flac(path, bits=16, channels=2, rate=44100, seconds=1.0):
    """A FLAC made by the reference encoder from random samples; returns the MD5 of those samples, computed here."""
    random.seed(bits * 10 + channels)
    count, container, half = int(rate * seconds) * channels, (bits + 7) // 8, 1 << (bits - 1)
    values = [max(-half, min(half - 1, int(random.gauss(0, half / 5)))) for _ in range(count)]
    values[:4] = [-half, half - 1, 0, -1]
    raw = b"".join(bytes([v + 128]) if container == 1 else (v << (container * 8 - bits)).to_bytes(container, "little", signed=True)
                   for v in values)
    align = container * channels
    form = struct.pack("<HHIIHHHHI", 0xFFFE, channels, rate, rate * align, align, container * 8, 22, bits,
                       {1: 4, 2: 3, 3: 7, 6: 0x3F}[channels]) + struct.pack("<H", 1) + GUID
    body = b"WAVEfmt " + struct.pack("<I", len(form)) + form + b"data" + struct.pack("<I", len(raw)) + raw
    wave = path.with_suffix(".wav")
    wave.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    subprocess.run(["flac", "-s", "-f", "--lax", wave, "-o", path], check=True, capture_output=True)
    wave.unlink()
    return hashlib.md5(b"".join(v.to_bytes(container, "little", signed=True) for v in values)).hexdigest()


def reference_accepts(path):
    return subprocess.run(["flac", "-t", "-s", path], capture_output=True).returncode == 0


def edit(path, *, md5=None, samples=None, start=0):
    """Change what STREAMINFO states; the audio stays."""
    data = bytearray(path.read_bytes())
    if md5 is not None:
        data[start + 26:start + 42] = md5
    if samples is not None:
        packed = int.from_bytes(data[start + 18:start + 26], "big")
        data[start + 18:start + 26] = (packed >> 36 << 36 | samples).to_bytes(8, "big")
    path.write_bytes(data)
    return path


def cut_between_frames(source, target):
    """The first half or so of a FLAC, ending exactly where a frame ends."""
    data = source.read_bytes()
    with open(source, "rb") as handle:
        first = media_structure.structure(handle.fileno()).facts["frames_start"]
    at = len(data) // 2
    while (at := data.find(data[first:first + 2], at)) > 0:
        target.write_bytes(data[:at])
        if analyze(target)[0]:
            return target
        at += 1
    raise AssertionError("no frame boundary found")


def unchecked(path):
    """The analysis as it is without the check: the commands and values of r0182."""
    with mock.patch.object(media_structure, "streaminfo", return_value=None):
        return analyze(path)[0]


@contextlib.contextmanager
def pipe_fails(raises=OSError(errno.EMFILE, os.strerror(errno.EMFILE))):
    """No second pipe for a decode, as at the limit of open files. Pipes made elsewhere, by the probe too, are not counted."""
    real_pipe, real_decode, made = os.pipe, sa._decode, []

    def pipe():
        made.append(real_pipe() if len(made) != 1 else None)
        if made[-1] is None:
            raise raises
        return made[-1]

    def decode(*args, **kwargs):
        with mock.patch("os.pipe", pipe):
            return real_decode(*args, **kwargs)
    with mock.patch.object(sa, "_decode", decode):
        yield


def answers(result):
    return result.native_flac["checksum"], result.native_flac["samples"]


class ReferenceTests(_Files, SimpleTestCase):
    def setUp(self):
        self.files()

    def test_every_precision_of_the_reference_encoder(self):
        for bits in (8, 12, 16, 20, 24, 32):
            for channels in (1, 2):
                with self.subTest(bits=bits, channels=channels):
                    path = self.scratch / f"{bits}-{channels}.flac"
                    truth = flac(path, bits, channels)
                    with Programs() as programs:
                        result = analyze(path)[0]
                    self.assertEqual(programs, ["ffprobe", "ffmpeg"])
                    self.assertEqual((result.strategy, *answers(result)), ("single", nf.VERIFIED, nf.MATCHES))
                    found = result.native_flac
                    self.assertEqual((found["decoded_md5"], found["stated_md5"], found["bits"]), (truth, truth, bits))
                    self.assertTrue(reference_accepts(path))
                    self.assertEqual(measures(result), measures(unchecked(path)))

    def test_every_rate_of_the_single_decode(self):
        for rate in (22050, 32000, 44100, 48000, 88200, 96000, 192000):
            for bits, channels in ((16, 2), (24, 1)):
                with self.subTest(rate=rate, bits=bits, channels=channels):
                    path = self.scratch / f"{rate}-{bits}.flac"
                    flac(path, bits, channels, rate, 0.5)
                    result = analyze(path)[0]
                    self.assertEqual((result.strategy, *answers(result)), ("single", nf.VERIFIED, nf.MATCHES))

    def test_layouts_and_rates_decoded_in_another_way_get_only_the_sample_count(self):
        for name, bits, channels, rate in (("three", 16, 3, 44100), ("surround", 24, 6, 48000), ("slow", 16, 2, 11025),
                                           ("odd", 16, 1, 44056)):
            with self.subTest(name):
                path = self.scratch / f"{name}.flac"
                flac(path, bits, channels, rate)
                with Programs() as programs:
                    result = analyze(path)[0]
                self.assertEqual(programs.count("ffmpeg"), 2)                      # as before; no decode for the checksum
                self.assertNotEqual(result.strategy, "single")
                self.assertEqual((*answers(result), result.native_flac["reason"]),
                                 (nf.NOT_VERIFIED, nf.MATCHES, nf.DECODE_PATH))
                self.assertEqual(answers(analyze(edit(path, md5=bytes(16)))[0]), (nf.UNAVAILABLE, nf.MATCHES))

    def test_what_the_header_states_wrongly_or_not_at_all(self):
        path = self.scratch / "a.flac"
        truth, right = flac(path), 44100
        intact = path.read_bytes()
        plain = measures(unchecked(path))
        for label, change, expected, accepted in (
                ("no checksum", {"md5": bytes(16)}, (nf.UNAVAILABLE, nf.MATCHES), True),
                ("no length", {"samples": 0}, (nf.VERIFIED, nf.UNAVAILABLE), True),
                ("neither", {"md5": bytes(16), "samples": 0}, (nf.UNAVAILABLE, nf.UNAVAILABLE), True),
                ("wrong checksum", {"md5": b"\x01" * 16}, (nf.MISMATCH, nf.MATCHES), False),
                ("one bit", {"md5": bytes([bytes.fromhex(truth)[0] ^ 1]) + bytes.fromhex(truth)[1:]},
                 (nf.MISMATCH, nf.MATCHES), False),
                ("states more", {"samples": right + 5}, (nf.VERIFIED, nf.SHORTER), False),
                ("states less", {"samples": right - 5}, (nf.VERIFIED, nf.LONGER), True),
                ("no checksum, states more", {"md5": bytes(16), "samples": right + 5}, (nf.UNAVAILABLE, nf.SHORTER), False)):
            with self.subTest(label):
                path.write_bytes(intact)
                result = analyze(edit(path, **change))[0]
                self.assertEqual(answers(result), expected)
                self.assertEqual(result.native_flac["decoded_samples"], right)
                self.assertEqual(measures(result), plain)                          # the finding changes nothing else
                self.assertEqual(reference_accepts(path), accepted)                # it does not report extra samples

    def test_a_file_cut_between_two_frames_passes_the_decoder_and_is_noticed_twice(self):
        whole = self.scratch / "whole.flac"
        flac(whole, seconds=3)
        cut = cut_between_frames(whole, self.scratch / "cut.flac")
        result = analyze(cut)[0]
        self.assertEqual(answers(result), (nf.MISMATCH, nf.SHORTER))
        self.assertFalse(reference_accepts(cut))

    def test_damage_is_refused_as_before(self):
        for name in ("flac-damaged.flac", "flac-cut.flac", "flac-damaged-wrapped.flac"):
            with self.subTest(name):
                result, _found, refused = analyze(self.folder / name)
                self.assertIsNone(result)
                with mock.patch.object(media_structure, "streaminfo", return_value=None):
                    before = analyze(self.folder / name)[2]
                self.assertEqual(refused.code, before.code)

    def test_through_the_audio_range(self):
        for name in ("flac-id3-both.flac", "flac-id3-bad-frame.flac", "flac-app-art.flac", "flac-noise-art.flac"):
            with self.subTest(name):
                result, found, refused = analyze(self.folder / name)
                self.assertIsNotNone(refused)
                self.assertEqual(found.verification["method"], integrity.STRICT_RANGE)
                self.assertEqual(answers(result), (nf.VERIFIED, nf.MATCHES))
        self.assertEqual(answers(analyze(self.folder / "flac-id3-lead.flac")[0]), (nf.VERIFIED, nf.MATCHES))
        self.assertEqual(answers(analyze(self.folder / "flac-id3-no-md5.flac")[0]), (nf.UNAVAILABLE, nf.MATCHES))

    def test_the_accepted_inspector_and_this_check_agree_on_every_generated_flac(self):
        for name in self.cases:
            if name.endswith(".flac") and name != "mp3-named.flac":
                result = analyze(self.folder / name)[0]
                if result is None:
                    continue
                with self.subTest(name):
                    report = integrity.inspect(self.folder / name)
                    self.assertEqual(result.native_flac["checksum"], nf.UNAVAILABLE if "no_streaminfo_md5" in report.codes
                                     else nf.MISMATCH if "flac_integrity_failed" in report.codes else nf.VERIFIED)

    def test_other_formats_are_not_touched(self):
        path = self.scratch / "a.flac"
        flac(path)
        fixtures.ff("-i", path, "-c:a", "copy", self.scratch / "in.oga")
        fixtures.ff("-i", path, self.scratch / "a.wav")
        fixtures.ff("-i", path, "-c:a", "aac", self.scratch / "a.m4a")
        fixtures.ff("-i", path, "-c:a", "mp2", self.scratch / "a.mp2")
        with mock.patch.object(nf, "Check") as check:
            for name in ("in.oga", "a.wav", "a.m4a", "a.mp2"):
                self.assertIsNone(analyze(self.scratch / name)[0].native_flac)
            for name in ("base.mp3", "mp3-named.flac"):
                self.assertIsNone(analyze(self.folder / name)[0].native_flac)
        check.assert_not_called()

    def test_stereo_and_a_flac_without_a_checksum_keep_the_command_of_r0182(self):
        commands = []
        real = sa._command
        with mock.patch.object(sa, "_command", side_effect=lambda *a: commands.append(real(*a)) or commands[-1]):
            for channels in (1, 2):
                path = self.scratch / f"{channels}.flac"
                flac(path, channels=channels)
                analyze(path)
                analyze(edit(path, md5=bytes(16)))
        outputs = [sum(part.startswith("pipe:") for part in command) for command in commands]
        self.assertEqual(outputs, [3, 2, 2, 2])


class FaultTests(_Files, SimpleTestCase):
    """Whatever happens to the check, the analysis is the same; whatever happens to the decoder, the error is the same."""

    def setUp(self):
        self.files()
        self.path = self.scratch / "a.flac"
        flac(self.path, channels=1)
        self.plain = measures(unchecked(self.path))

    def test_a_fault_costs_only_the_finding(self):
        for label, patch, expected in (
                ("header", mock.patch.object(media_structure, "streaminfo", side_effect=OSError), (nf.FAILED, nf.FAILED)),
                ("digest", mock.patch.object(nf.Check, "_add", side_effect=MemoryError), (nf.FAILED, nf.MATCHES)),
                ("lost samples", mock.patch.object(nf.Check, "_add"), (nf.FAILED, nf.MATCHES)),
                ("no header", mock.patch.object(media_structure, "streaminfo", return_value=None),
                 (nf.NOT_VERIFIED, nf.NOT_VERIFIED))):
            with self.subTest(label), patch, self.assertNoLogs("django", "ERROR"):
                result = analyze(self.path)[0]
                self.assertEqual((answers(result), measures(result)), (expected, self.plain))
        with mock.patch.object(nf.Check, "_table", side_effect=ValueError):
            result = analyze(self.path)[0]
        self.assertEqual((result.native_flac, measures(result)), (None, self.plain))

    def test_samples_that_are_not_the_files_own_are_no_mismatch(self):
        """16 bits cannot have anything in the lower half. If a decoder ever gives such samples, nothing is said."""
        with open(self.path, "rb") as handle:
            check = nf.Check(handle.fileno(), {"sample_rate": "44100", "channels": 1}, True)
        check.add(struct.pack("<2i", 1 << 16, (1 << 16) + 1))
        self.assertEqual((check.checksum, check.reason, check.digest), (nf.NOT_VERIFIED, nf.PRECISION, None))

    def test_blocks_of_any_size(self):
        result = analyze(self.path)[0]
        pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", self.path, "-c:a", "pcm_s32le", "-f", "s32le", "-"],
                             capture_output=True, check=True).stdout
        for size in (1, 7, 65537):
            data = pcm if size > 100 else pcm[:4000]
            with open(self.path, "rb") as handle:
                check = nf.Check(handle.fileno(), {"sample_rate": "44100", "channels": 1}, True)
            for at in range(0, len(data), size):
                check.add(data[at:at + size])
            expected = hashlib.md5(b"".join(data[i + 2:i + 4] for i in range(0, len(data), 4))).hexdigest()
            self.assertEqual(check.digest.hexdigest(), expected)
        self.assertEqual(result.native_flac["decoded_md5"], expected)

    def test_a_header_about_other_audio_proves_nothing(self):
        with open(self.path, "rb") as handle:
            for stream in ({"sample_rate": "48000", "channels": 1}, {"sample_rate": "44100", "channels": 2}):
                check = nf.Check(handle.fileno(), stream, True)
                self.assertEqual((check.checksum, check.reason), (nf.NOT_VERIFIED, nf.STREAMINFO))

    def test_a_stopped_missing_or_slow_decoder(self):
        for label, stub, timeout, code in (("killed", "kill -9 $$", 60, "decoder_killed"),
                                           ("no library", "exit 127", 60, "operational"),
                                           ("slow", "exec sleep 30", 1, "time_limit")):
            with self.subTest(label), self.stub(ffmpeg=stub):
                self.assertEqual(analyze(self.path, timeout)[2].code, code)
        with mock.patch.dict("os.environ", PATH=str(self.scratch)):
            self.assertEqual(analyze(self.path)[2].code, "operational")

    def test_a_file_replaced_meanwhile(self):
        real = sa._decode

        def replaced(*args, **kwargs):
            real(*args, **kwargs)
            edit(self.path, md5=b"\x02" * 16)
        with mock.patch.object(sa, "_decode", replaced):
            self.assertEqual(analyze(self.path)[2].code, "source_changed")


class OwnOutputTests(_Files, SimpleTestCase):
    """The additional output for a mono FLAC. If it may be what failed, the established command, strict as ever, decides."""

    def setUp(self):
        self.files()
        self.path = self.scratch / "mono.flac"
        flac(self.path, channels=1, seconds=3)
        self.plain = measures(unchecked(self.path))
        self.real = shutil.which("ffmpeg")

    def run_it(self, path=None, timeout=60):
        commands, real = [], sa._command
        with mock.patch.object(sa, "_command", side_effect=lambda *a: commands.append(real(*a)) or commands[-1]):
            result, found, refused = analyze(path or self.path, timeout)
        return result, found, refused, ["[samples]" in " ".join(command) for command in commands]

    def recovered(self, started):
        with self.assertLogs("library.services.native_flac", "WARNING"):
            result, _found, refused, commands = self.run_it()
        self.assertIsNone(refused)
        self.assertEqual((answers(result), measures(result)), ((nf.FAILED, nf.MATCHES), self.plain))
        self.assertEqual(commands, started)

    def failing_pipe(self):
        """The second pipe of a decode is the additional output's."""
        return pipe_fails()

    def only_with_samples(self, body):
        """An FFmpeg that does ``body`` if it was asked for the additional output, and is the real one otherwise."""
        return self.stub(ffmpeg=f'case "$*" in *"[samples]"*) {body} ;; esac\nexec {self.real} "$@"')

    def test_no_pipe_for_it(self):
        with self.failing_pipe():
            self.recovered([False])                                # nothing was started in vain

    def test_no_descriptor_left_to_start_the_decoder(self):
        real = subprocess.Popen

        def start(cmd, *args, **kwargs):
            if "[samples]" in " ".join(map(str, cmd)):
                raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
            return real(cmd, *args, **kwargs)
        with mock.patch.object(sa.subprocess, "Popen", start):
            self.recovered([True, False])

    def test_the_decoder_refuses_it(self):
        with self.only_with_samples("echo '[out#2/s32le @ 0x55d0] Error opening output pipe:9: Bad file descriptor' >&2; exit 1"):
            self.recovered([True, False])

    def test_it_fails_after_everything_was_read(self):
        """What the first attempt had measured must not be counted twice."""
        with self.only_with_samples(f"{self.real} \"$@\"; echo '[aost#2:0/pcm_s32le @ 0x55d0] Error submitting a packet' >&2; exit 1"):
            self.recovered([True, False])

    def test_reading_it_fails(self):
        real_register, real_read, broken = selectors.DefaultSelector.register, os.read, []

        def register(pipes, fd, events, data=None):
            if getattr(data, "__self__", None).__class__ is nf.Check:
                broken.append(fd)
            return real_register(pipes, fd, events, data)

        def read(fd, size):
            if fd in broken:
                broken.remove(fd)
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real_read(fd, size)
        with mock.patch.object(selectors.DefaultSelector, "register", register), mock.patch("os.read", read):
            self.recovered([True, False])

    def test_a_refused_file_stays_refused_and_is_not_tried_again(self):
        data = bytearray(self.path.read_bytes())
        data[len(data) // 2:len(data) // 2 + 64] = bytes(64)
        self.path.write_bytes(data)
        result, _found, refused, commands = self.run_it()
        self.assertIsNone(result)
        self.assertEqual((refused.code, refused.refuses_file, commands[0], commands.count(False)), ("undecodable", True, True, 0))
        for patch in (self.failing_pipe(), self.only_with_samples("echo '[out#2/s32le] no' >&2; exit 1")):
            with patch, self.assertLogs("library.services.native_flac", "WARNING"):    # the strict command refuses it, too
                result, _found, refused, commands = self.run_it()
            self.assertIsNone(result)
            self.assertEqual((refused.code, refused.refuses_file), ("undecodable", True))

    def test_a_decoder_that_always_fails_is_started_twice_at_most(self):
        with self.stub(ffmpeg="echo 'something unknown' >&2; exit 1"), mock.patch.object(
                test_range_analysis.range_analysis, "after_refusal") as look:
            look.return_value = SimpleNamespace(result=None)
            self.assertEqual(self.run_it()[3], [True, False])

    def test_no_second_attempt_for_a_killed_or_slow_decoder(self):
        for body, timeout, code in (("kill -9 $$", 60, "decoder_killed"), ("exec sleep 30", 1, "time_limit")):
            with self.subTest(code), self.only_with_samples(body):
                _result, _found, refused, commands = self.run_it(timeout=timeout)
                self.assertEqual((refused.code, commands), (code, [True]))

    def test_a_file_replaced_before_the_second_attempt(self):
        with self.only_with_samples(f"touch -d 2001-01-01 {self.path}; echo '[out#2/s32le] no' >&2; exit 1"):
            _result, _found, refused, commands = self.run_it()
        self.assertEqual((refused.code, commands), ("source_changed", [True]))

    def test_through_the_audio_range(self):
        whole = self.path.read_bytes()
        self.path.write_bytes(whole + fixtures.id3v1())
        with self.only_with_samples("echo '[out#2/s32le] no' >&2; exit 1"):
            result, found, _refused, _commands = self.run_it()
        self.assertEqual(found.verification["method"], integrity.STRICT_RANGE)
        self.assertEqual((answers(result), measures(result)), ((nf.FAILED, nf.MATCHES), self.plain))


class HeaderReadTests(_Files, SimpleTestCase):
    def setUp(self):
        self.files()

    def test_only_the_first_block_is_read_whatever_follows(self):
        path = self.scratch / "a.flac"
        flac(path)
        whole = path.read_bytes()
        with open(path, "rb") as handle:
            expected = media_structure.structure(handle.fileno()).facts
        blocks = (b"\x01\0\0\0" * 60000)                          # empty padding blocks, before the file's own others
        for label, data in (("as it is", whole), ("many blocks", whole[:42] + blocks + whole[42:]),
                            ("ID3 before it", b"ID3\x04\0\0\0\0\0\x0a" + bytes(10) + whole),
                            ("no end of the metadata", whole[:42] + blocks)):
            with self.subTest(label):
                path.write_bytes(data)
                real = os.pread
                with open(path, "rb") as handle, mock.patch("os.pread", side_effect=real) as reads:
                    found = media_structure.streaminfo(handle.fileno())
                self.assertEqual({k: found[k] for k in ("rate", "channels", "bits", "total_samples", "md5")},
                                 {k: expected[k] for k in ("rate", "channels", "bits", "total_samples", "md5")})
                self.assertLessEqual(reads.call_count, 12)
                self.assertLessEqual(sum(call.args[1] for call in reads.call_args_list), 200)

    def test_what_is_no_streaminfo(self):
        path = self.scratch / "a.flac"
        flac(path)
        whole = path.read_bytes()
        for label, data in (("another first block", whole[:4] + b"\x01" + whole[5:]), ("another length", whole[:7] + b"\x21" + whole[8:]),
                            ("cut", whole[:30]), ("empty", b""), ("tag longer than the file", b"ID3\x04\0\0\x7f\x7f\x7f\x7f" + whole),
                            ("many tags", b"ID3\x04\0\0\0\0\0\0" * 5000 + whole)):
            with self.subTest(label):
                path.write_bytes(data)
                with open(path, "rb") as handle:
                    self.assertIsNone(media_structure.streaminfo(handle.fileno()))


class StationTests(_Station):
    def flac_track(self, name="a.flac", **change):
        path = self.media / name
        fixtures.ff("-f", "lavfi", "-i", "sine=440:duration=5:sample_rate=44100", "-af", "apad=pad_dur=3", "-ac", 2, path)
        if change:
            edit(path, **change)
        return Track.objects.create(filepath=str(path), filename=name, title=name, artist=self.artist, duration_seconds=8.0,
                                    category=self.category, format="flac", ready2air=True)

    def state(self, track):
        track.refresh_from_db()
        verdict = waveform_cache.validate(track)
        return (track.ready2air, track.cue_in_seconds, track.next_start_seconds, track.cue_out_seconds, track.duration_seconds,
                verdict.status, waveform_cache.current_audio_revision(track), self.on_air(track))

    def test_a_mismatch_changes_nothing_but_the_finding(self):
        good = self.flac_track("good.flac")
        bad = self.flac_track("bad.flac", md5=b"\x01" * 16, samples=44100 * 8 + 9)
        for track in (good, bad):
            self.queue(track)
        events = SystemEvent.objects.count()
        self.run_worker()
        self.assertEqual(answers_of(good), (nf.VERIFIED, nf.MATCHES))
        self.assertEqual(answers_of(bad), (nf.MISMATCH, nf.SHORTER))
        self.assertEqual(self.state(good), self.state(bad))
        self.assertEqual(self.state(bad)[5], waveform_cache.TRUSTED)
        for track in (good, bad):
            job = self.job(track)
            self.assertEqual((job.state, job.result["outcome"], job.attempts), ("completed", "verified", 1))
        self.assertEqual(self.job(good).result.keys(), self.job(bad).result.keys())
        self.assertFalse(TrackIntegrityCheck.objects.exists())                     # no check is started because of it
        self.assertEqual(SystemEvent.objects.count(), events)                      # and nobody is notified
        with self.analyses() as again:
            self.run_worker()
        again.assert_not_called()

    def test_protected_markers_stay(self):
        track = self.flac_track(md5=b"\x01" * 16)
        self.queue(track)
        self.run_worker()
        self.assertTrue(self.cues(track, approve=["next_start_seconds"])["ok"])
        before = Track.objects.get(pk=track.pk)
        self.post(track)
        self.run_worker()
        after = Track.objects.get(pk=track.pk)
        self.assertEqual((after.next_start_seconds, after.cue_marker_state["next_start_seconds"]),
                         (before.next_start_seconds, before.cue_marker_state["next_start_seconds"]))
        self.assertEqual(answers_of(track), (nf.MISMATCH, nf.MATCHES))

    def test_replaced_audio_does_not_inherit_the_findings(self):
        track = self.flac_track()
        self.queue(track)
        self.run_worker()
        self.assertEqual([a["tone"] for a in self.status(track)["native_flac"]], ["ok", "ok"])
        edit(Path(track.filepath), md5=b"\x01" * 16)
        self.assertIsNone(nf.current(Track.objects.get(pk=track.pk)))
        shown = self.status(track)["native_flac"]
        self.assertTrue(all(a["text"].startswith("Not verified.") for a in shown))
        self.post(track)
        self.assertNotIn("native_flac", self.status(track))                        # not read while the page polls
        self.run_worker()
        self.assertEqual(answers_of(track), (nf.MISMATCH, nf.MATCHES))

    def test_waveforms_without_findings_or_with_unusable_ones(self):
        track = self.flac_track()
        self.queue(track)
        self.run_worker()
        track.refresh_from_db()
        path = Path(track.waveform_path)
        payload, _ = waveform_cache.read(path)
        with_findings = waveform_cache.validate(track)
        table = payload[nf.KEY]
        for label, value in (("r0182's", None), ("later version", {**table, "version": 2}), ("other audio", {**table, "audio_sha256": "0" * 64}),
                             ("unknown word", {**table, "checksum": "fine"}), ("not a table", "verified")):
            with self.subTest(label):
                changed = {k: v for k, v in payload.items() if k != nf.KEY} | ({} if value is None else {nf.KEY: value})
                path.write_text(json.dumps(changed))
                verdict = waveform_cache.validate(track)
                self.assertEqual((verdict.status, verdict.trusted), (with_findings.status, True))
                self.assertIsNone(nf.current(track))
                self.assertEqual(self.status(track)["native_flac"][0]["text"][:13], "Not verified.")

    def test_malformed_findings_are_no_findings(self):
        """Each kind of value in each field: the page answers, and the waveform stays what it is."""
        track = self.flac_track()
        self.queue(track)
        self.run_worker()
        track.refresh_from_db()
        path = Path(track.waveform_path)
        payload, _ = waveform_cache.read(path)
        table, status = payload[nf.KEY], waveform_cache.validate(track).status
        self.assertTrue(nf.usable(table, payload["audio_identity"]))
        wrong = [(name, value) for name in table for value in ([], {}, ["verified"], None, True, 1.5, -1, "x", 10 ** 30)]
        wrong += [("samples", nf.SHORTER), ("samples", nf.LONGER), ("samples", nf.UNAVAILABLE), ("checksum", nf.MISMATCH),
                  ("decoded_samples", table["decoded_samples"] + 1), ("stated_samples", 0), ("decoded_md5", "0" * 32)]
        for name, value in wrong:
            with self.subTest(field=name, value=value):
                path.write_text(json.dumps({**payload, nf.KEY: {**table, name: value}}))
                self.assertEqual(waveform_cache.validate(track).status, status)
                answer = self.client.get(f"/api/tracks/{track.pk}/analysis/")
                self.assertEqual(answer.status_code, 200)
                self.assertTrue(all(row["text"].startswith("Not verified.") for row in answer.json()["native_flac"]))
        for name in table:
            path.write_text(json.dumps({**payload, nf.KEY: {k: v for k, v in table.items() if k != name}}))
            self.assertIsNone(nf.current(track))
        path.write_text(json.dumps(payload))
        self.assertEqual(answers_of(track), (nf.VERIFIED, nf.MATCHES))

    def test_failed_jobs_stay_closed_and_a_flac_in_a_range_gets_findings(self):
        damaged, wrapped = self.refused("flac-damaged.flac"), self.refused("flac-id3-both.flac")
        for track in (damaged, wrapped):
            self.queue(track)
        self.run_worker()
        self.assertEqual((self.job(damaged).state, self.job(wrapped).result["outcome"]), ("failed", "range_verified"))
        self.assertEqual(answers_of(wrapped), (nf.VERIFIED, nf.MATCHES))
        self.assertIsNone(nf.current(damaged))
        before = TrackAnalysisJob.objects.get(track_id=damaged.pk).finished_at
        with self.analyses() as again:
            self.run_worker()
        again.assert_not_called()
        self.assertEqual(self.job(damaged).finished_at, before)
        self.assertFalse(Track.objects.get(pk=wrapped.pk).ready2air)
        self.assertEqual(analysis_jobs.status(damaged)["state"], "failed")

    def test_an_mp3_has_no_such_field(self):
        track = self.refused("base.mp3")
        self.queue(track)
        self.run_worker()
        self.assertNotIn("native_flac", self.status(track))


def answers_of(track):
    found = nf.current(Track.objects.get(pk=track.pk))
    return found["checksum"], found["samples"]


class PublicationTests(Fixture, TransactionTestCase):
    def setUp(self):
        self.station()

    def test_a_delivery_with_a_wrong_checksum_is_published_as_before(self):
        for label, change, expected in (("right", {}, (nf.VERIFIED, nf.MATCHES)),
                                        ("wrong", {"md5": b"\x03" * 16}, (nf.MISMATCH, nf.MATCHES))):
            with self.subTest(label):
                source = make(self.src / f"{label}.flac", "-sample_fmt", "s16")
                media_publication.publish([(edit(source, **change), self.dest("show.flac"))])
                track = Track.objects.get(filepath=str(self.dest("show.flac")))
                self.assertEqual(answers_of(track), expected)
                self.assertTrue(track.ready2air)
                self.consistent("show.flac")
        self.settled()
        self.assertEqual(self.sent, [])

    def test_a_mono_delivery_without_a_pipe_for_the_checksum_is_published(self):
        source = make(self.src / "mono.flac", "-ac", "1", "-sample_fmt", "s16")
        with pipe_fails():
            media_publication.publish([(source, self.dest("show.flac"))])
        self.assertEqual(answers_of(Track.objects.get(filepath=str(self.dest("show.flac")))), (nf.FAILED, nf.MATCHES))
        self.consistent("show.flac")
        self.settled()

    def test_an_analyzer_without_findings_still_publishes(self):
        """A service that was not restarted may still have the older analyzer."""
        real = sa.analyze

        def older(*args, **kwargs):
            return SimpleNamespace(**{k: v for k, v in vars(real(*args, **kwargs)).items() if k != "native_flac"})
        with mock.patch.object(sa, "analyze", older):
            media_publication.publish([(make(self.src / "a.flac"), self.dest("show.flac"))])
        track = Track.objects.get(filepath=str(self.dest("show.flac")))
        self.assertIsNone(nf.current(track))
        self.consistent("show.flac")


class DescriptionTests(SimpleTestCase):
    def test_every_answer_has_words(self):
        for checksum in nf.CHECKSUMS:
            for samples in nf.SAMPLES:
                rows = nf.describe({"checksum": checksum, "samples": samples, "reason": nf.DECODE_PATH, "stated_samples": 9,
                                    "decoded_samples": 8})
                self.assertEqual([r["label"] for r in rows], ["Checksum", "Sample count"])
                self.assertEqual((rows[0]["tone"] == "warn", rows[1]["tone"] == "warn"),
                                 (checksum == nf.MISMATCH, samples in (nf.SHORTER, nf.LONGER)))
        self.assertTrue(all(r["text"].startswith("Not verified.") for r in nf.describe(None)))
