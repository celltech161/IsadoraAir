"""FLAC's own checksum and sample count, from the decode D4-P makes anyway (docs/FLAC_VERIFICATION.md). The reference is the
``flac`` program, and for the checksum also the samples the file was made from. Generated media only."""
import hashlib
import json
import random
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
