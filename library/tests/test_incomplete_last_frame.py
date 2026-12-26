"""Analysis of an MP3 whose last frame is incomplete and which has no other defect (docs/RANGE_ANALYSIS.md).

Everything is compared with the intact file it was cut from: what is measured, what is refused, what an operator sees, and what
GStreamer plays. All audio is generated."""
import copy
import hashlib
import os
import shutil
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import gi
from django.test import SimpleTestCase, TransactionTestCase

gi.require_version("Gst", "1.0")
from gi.repository import Gst                                                    # noqa: E402

from library.models import MediaReview, Track, TrackIntegrityCheck              # noqa: E402
from library.services import (audio_identity, media_integrity as integrity, media_review, playout_end,  # noqa: E402
                              range_analysis, stereo_analysis, waveform_cache)
from library.services.media_structure import mpeg_frame, structure              # noqa: E402
from library.tests import media_integrity_fixtures as fixtures                  # noqa: E402
from library.tests import test_media_holds_engine as decks                      # noqa: E402
from library.tests.test_cue_out import OUT, RATE, Station, np, silence, tone, write  # noqa: E402
from library.tests.test_range_analysis import NEXT, Corpus, _Station, analyze, measures, tearDownModule  # noqa: E402,F401

NOISE = "anoisesrc=r={}:d=8:a=0.3:seed=3,tremolo=f=3:d=0.8"
#: name: rate, channels, encoder options
FORMATS = {"cbr128": (44100, 2, "-b:a", "128k"), "cbr320-48k": (48000, 2, "-b:a", "320k"), "vbr": (44100, 2, "-q:a", "2"),
           "mono-22k": (22050, 1, "-b:a", "64k"), "mono-vbr-32k": (32000, 1, "-q:a", "5"),
           "no-reservoir": (44100, 2, "-b:a", "128k", "-reservoir", "0")}


def last_frame(path):
    """Offset and length of the last whole frame."""
    fd = os.open(path, os.O_RDONLY)
    try:
        s = structure(fd, time.monotonic() + 20)
    finally:
        os.close(fd)
    raw, at, found = path.read_bytes(), s.facts["first_frame"], None
    while at < s.facts["frames_end"]:
        found = (at, mpeg_frame(raw[at:at + 4])[0])
        at += found[1]
    return found


def cut(path, target, fraction=0.5, tail=None):
    """A copy that ends inside its last frame, followed by tags."""
    at, length = last_frame(path)
    target.write_bytes(path.read_bytes()[:at + max(5, int(length * fraction))] + (fixtures.lyrics3v2() + fixtures.id3v1() if tail is None else tail))
    return target


def refused_cut(path, target, tail=None):
    """Cut where the strict decoder minds, which it does not everywhere."""
    for fraction in (0.5, 0.97, 0.02, 0.8, 0.3, 0.1):
        cut(path, target, fraction, tail)
        try:
            audio_identity.compute(target)
        except audio_identity.IdentityUnavailable:
            return target
    raise AssertionError(f"no cut of {path} is refused")


def play(path, *, seek=None, pause=False):
    """What GStreamer decodes: ``(samples as s32 stereo, first time, end time, reported duration)``."""
    Gst.init(None)
    pipeline = Gst.parse_launch("filesrc name=f ! decodebin ! audioconvert ! audio/x-raw,format=S32LE,channels=2 ! fakesink name=s sync=false")
    pipeline.get_by_name("f").set_property("location", str(path))
    data, times, segment = [], [], [None]

    def seen(_pad, info):
        if info.type & Gst.PadProbeType.BUFFER:
            buffer = info.get_buffer()
            data.append(buffer.extract_dup(0, buffer.get_size()))
            start = segment[0].to_stream_time(Gst.Format.TIME, buffer.pts)
            times.append((start / Gst.SECOND, (start + buffer.duration) / Gst.SECOND))
        elif info.get_event().type == Gst.EventType.SEGMENT:
            segment[0] = info.get_event().parse_segment().copy()
        return Gst.PadProbeReturn.OK
    try:
        if seek is not None or pause:
            pipeline.set_state(Gst.State.PAUSED)
            assert pipeline.get_state(20 * Gst.SECOND)[0] == Gst.StateChangeReturn.SUCCESS
        pipeline.get_by_name("s").get_static_pad("sink").add_probe(
            Gst.PadProbeType.BUFFER | Gst.PadProbeType.EVENT_DOWNSTREAM | Gst.PadProbeType.EVENT_FLUSH, seen)
        if seek is not None or pause:
            assert pipeline.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE, int((seek or 0) * Gst.SECOND))
        pipeline.set_state(Gst.State.PLAYING)
        if pause:
            pipeline.set_state(Gst.State.PAUSED)
            pipeline.get_state(20 * Gst.SECOND)
            pipeline.set_state(Gst.State.PLAYING)
        end = pipeline.get_bus().timed_pop_filtered(60 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        assert end is not None and end.type == Gst.MessageType.EOS, path
        return b"".join(data), times[0][0], times[-1][1], pipeline.query_duration(Gst.Format.TIME)[1] / Gst.SECOND
    finally:
        pipeline.set_state(Gst.State.NULL)


class _Folder(SimpleTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="last-frame-")
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name)

    def intact(self, name, *more):
        rate, channels, *options = FORMATS[name]
        path = self.scratch / f"{name}.mp3"
        fixtures.ff("-f", "lavfi", "-i", NOISE.format(rate), "-ac", channels, "-c:a", "libmp3lame", *options, *more, path)
        return path


class AnalysisTests(_Folder):
    def test_every_format_measures_what_the_intact_file_measures(self):
        """CBR and VBR, mono and stereo, several rates, with and without an encoder count (delay and padding) and reservoir."""
        for name in FORMATS:
            for count in ("1", "0"):
                whole = self.intact(name, "-write_xing", count)
                reference, _, refused = analyze(whole)
                self.assertIsNone(refused)
                frame = 1152 if reference.identity["sample_rate"] >= 32000 else 576
                for fraction in (0.02, 0.5, 0.97):
                    with self.subTest(name, count=count, fraction=fraction):
                        path = cut(whole, self.scratch / "cut.mp3", fraction)
                        before = (path.read_bytes(), audio_identity.stat_source(path))
                        result, found, refused = analyze(path)
                        self.assertEqual((path.read_bytes(), audio_identity.stat_source(path)), before)
                        self.assertIsNotNone(result, found and found.reason)
                        if refused is None:                      # the decoder did not mind: strict, as in every release
                            self.assertEqual(result.identity["algorithm"], audio_identity.ALGORITHM)
                            continue
                        self.assertEqual(result.identity["algorithm"], audio_identity.CUT_ALGORITHM)
                        self.assertEqual((found.verification["method"], found.verification["completeness"]),
                                         (integrity.STRICT_RANGE_CUT, integrity.INCOMPLETE))
                        self.assertIn("partial_final_frame", found.verification["findings"])
                        self.assertEqual(found.verification["last_frame"]["offset"], found.verification["range"]["end"])
                        # At most the cut frame and what the encoder's padding hid is missing.
                        missing = reference.identity["frames"] - result.identity["frames"]
                        self.assertTrue(0 <= missing <= 2 * frame, missing)
                        a, b = measures(reference), measures(result)
                        self.assertAlmostEqual(a["in"] or 0, b["in"] or 0, delta=0.06)
                        self.assertAlmostEqual(a["next"] or 0, b["next"] or 0, delta=0.12)
                        self.assertAlmostEqual(reference.times[-1], result.times[-1], delta=0.12)
                        same = len(result.envelope_db) * 9 // 10
                        self.assertLess(max(abs(x - y) for x, y in zip(a["envelope"][:same], b["envelope"][:same])), 0.05)

    def test_anything_else_wrong_is_refused(self):
        whole = self.intact("cbr128", "-write_xing", "0")
        at, length = last_frame(whole)
        raw = whole.read_bytes()
        tags = fixtures.lyrics3v2() + fixtures.id3v1()
        middle = at // 2
        cases = {"a hole": raw[:middle] + b"\0" * 2000 + raw[middle + 2000:at + 200] + tags,
                 "two cut frames": raw[:at - 3 * length + 100] + raw[at - 2 * length:at + 200] + tags,
                 "unknown bytes before": b"unknown leading words " * 9 + raw[:at + 200] + tags,
                 "unknown bytes behind": raw[:at + 200] + b"unknown trailing words " * 90 + tags,
                 "other audio joined": raw[:at + 200] + raw[:20000] + tags}
        for name, data in cases.items():
            with self.subTest(name):
                path = self.scratch / "case.mp3"
                path.write_bytes(data)
                result, found, refused = analyze(path)
                self.assertFalse(result is not None and result.identity["algorithm"] == audio_identity.CUT_ALGORITHM)
                if refused is not None:
                    self.assertIsNone(result, name)

    def test_a_file_replaced_during_the_analysis_gives_nothing(self):
        path = cut(self.intact("vbr"), self.scratch / "cut.mp3")
        real = integrity.inspect

        def inspect(*args, **kwargs):
            report = real(*args, **kwargs)
            os.utime(path, ns=(1, 1))
            return report
        witness = audio_identity.stat_source(path)
        with mock.patch.object(integrity, "inspect", side_effect=inspect):
            result, _found, _ = analyze(path)
        self.assertTrue(result is None or not audio_identity.same_witness(witness, audio_identity.stat_source(path)))

    def test_no_decoder_more_than_for_other_ranges(self):
        from library.tests.test_range_analysis import Programs
        counts = []
        for name in ("lyrics3v2.mp3", "terminal-lyrics.mp3"):
            with Programs() as programs:
                self.assertIsNotNone(analyze(Corpus.get().folder / name)[0])
            counts.append(programs.count("ffmpeg"))
        self.assertLessEqual(counts[1], counts[0] + 1, counts)


class TrustTests(_Folder):
    """What the validator accepts as this evidence, and that no other class passes for it or it for another."""

    def setUp(self):
        super().setUp()
        self.path = cut(self.intact("vbr"), self.scratch / "cut.mp3")
        self.result, found, _ = analyze(self.path)
        self.payload = waveform_cache.build_payload(
            7, identity=self.result.identity, source=audio_identity.stat_source(self.path), writer="analysis",
            started_ns=time.time_ns(), analysis={"sample_rate": 4410, "window_seconds": self.result.window_seconds,
                                                 "waveform_points": 2400},
            analysis_duration=self.result.times[-1], times=self.result.times, envelope_db=self.result.envelope_db,
            samples_left=self.result.samples_left, samples_right=self.result.samples_right,
            envelope_method=stereo_analysis.ENVELOPE_METHOD)
        self.payload.update(verification=found.verification, marker_revision=0,
                            markers={name: None for name in waveform_cache_markers()})

    def verdict(self, change=None):
        import json
        payload = copy.deepcopy(self.payload)
        if change:
            change(payload)
        cache = self.scratch / "7.json"
        cache.write_text(json.dumps(payload))
        self.fake = SimpleNamespace(pk=7, filepath=str(self.path), waveform_path=str(cache), cue_marker_revision=0,
                                    duration_seconds=self.result.times[-1], cue_marker_state={},
                                    **{name: None for name in waveform_cache_markers()})
        return waveform_cache.validate(self.fake)

    def test_measurable_and_not_trusted(self):
        verdict = self.verdict()
        self.assertEqual((verdict.status, verdict.trusted, verdict.measurable, verdict.incomplete_end),
                         (waveform_cache.RANGE_VERIFIED, False, True, True), verdict.reason)
        self.assertIsNone(waveform_cache.current_audio_revision(self.fake))
        self.assertEqual(waveform_cache.measured_audio_revision(self.fake), "range:cut:" + self.result.identity["sha256"])
        self.assertIsNone(audio_identity.revision(self.result.identity))
        for algorithm in (audio_identity.ALGORITHM, audio_identity.RANGE_ALGORITHM):
            self.assertFalse(audio_identity.same_audio(self.result.identity, {**self.result.identity, "algorithm": algorithm}))

    def test_contradictory_evidence_is_only_shown(self):
        def also(function):
            return lambda p: function(p["verification"])
        for name, change in {
                "as a strict identity": lambda p: p["audio_identity"].update(algorithm=audio_identity.ALGORITHM),
                "as an ordinary range": lambda p: p["audio_identity"].update(algorithm=audio_identity.RANGE_ALGORITHM),
                "by the ordinary method": also(lambda v: v.update(method=integrity.STRICT_RANGE)),
                "complete": also(lambda v: v.update(completeness="complete")),
                "no loss": also(lambda v: v.update(completeness="no_loss_found")),
                "without its finding": also(lambda v: v.update(findings=[])),
                "with damage": also(lambda v: v["findings"].append("audio_damaged")),
                "with a doubt": also(lambda v: v["findings"].append("unidentified_bytes")),
                "without the frame": also(lambda v: v.pop("last_frame")),
                "a range that ends elsewhere": also(lambda v: v["range"].update(end=v["range"]["end"] - 1)),
                "other rules": also(lambda v: v.update(inspector="range/2")),
                "another file": lambda p: p["source"].update(ino=1)}.items():
            with self.subTest(name):
                verdict = self.verdict(change)
                self.assertEqual((verdict.status, verdict.measurable, verdict.incomplete_end),
                                 (waveform_cache.UNVERIFIED_AUDIO, False, False))

    def test_an_earlier_release_only_shows_it(self):
        """r0182 to r0186 know the ordinary range class alone; an engine started before the update holds such modules."""
        for module, names in ((audio_identity, ("CUT_ALGORITHM",)), (integrity, ("STRICT_RANGE_CUT",))):
            with self.subTest(module.__name__):
                kept = {name: getattr(module, name) for name in names}
                for name in names:
                    delattr(module, name)
                try:
                    self.assertFalse(self.verdict().measurable)
                finally:
                    for name, value in kept.items():
                        setattr(module, name, value)


def waveform_cache_markers():
    from library.services import cue_markers
    return cue_markers.MARKERS


class StationTests(_Station):
    def cut_track(self, name="terminal-lyrics.mp3"):
        track = self.refused(name)
        Track.objects.filter(pk=track.pk).update(ready2air=True)
        return track

    def analyzed(self, track):
        self.post(track)
        self.run_worker()
        self.assertEqual(self.job(track).result.get("outcome"), "range_verified", self.job(track).reason)
        return Track.objects.get(pk=track.pk)

    def test_the_operator_gets_a_waveform_and_the_finding_stays(self):
        track = self.cut_track()
        before = Path(track.filepath).read_bytes()
        row = self.analyzed(track)
        self.assertEqual((Path(track.filepath).read_bytes(), row.ready2air), (before, True))
        self.assertIsNotNone(row.next_start_seconds)
        self.assertTrue(row.cue_marker_state[NEXT]["audio_revision"].startswith("range:cut:"))
        self.assertEqual(self.job(track).result["completeness"], "incomplete_or_damaged")
        said = media_review.describe(track.pk)["condition"]
        self.assertEqual(said["status"], "needs_review")
        self.assertIn("The preceding audio was verified and analyzed. The original file was not modified.", said["summary"])
        page = self.page(track)
        self.assertFalse(page["waveform"]["trusted"])
        self.assertTrue(page["repick_available"])

    def test_nothing_is_decided_and_an_acceptance_is_kept(self):
        user, track = self.user, self.cut_track()
        self.analyzed(track)
        self.assertFalse(MediaReview.objects.exists())
        media_review.decide(track.pk, "accept", user=user, reason="sounds fine", token=media_review.describe(track.pk)["token"])
        self.assertEqual(media_review.describe(track.pk)["state"], "accepted")
        self.analyzed(track)
        shown = media_review.describe(track.pk)
        self.assertEqual((shown["state"], shown["condition"]["status"]), ("accepted", "needs_review"))

    def test_an_acceptance_from_before_the_analysis_is_kept(self):
        track = self.cut_track()
        with mock.patch.object(range_analysis, "only_the_last_frame", return_value=False):       # as in r0186
            self.post(track)
            self.run_worker()
        self.assertEqual(self.job(track).state, "failed")
        media_review.decide(track.pk, "accept", user=self.user, token=media_review.describe(track.pk)["token"])
        self.analyzed(track)
        self.assertEqual(media_review.describe(track.pk)["state"], "accepted")

    def test_an_earlier_refusal_is_not_analyzed_again_by_itself(self):
        track = self.cut_track()
        with mock.patch.object(range_analysis, "only_the_last_frame", return_value=False):
            self.post(track)
            self.run_worker()
        job = self.job(track)
        for _ in range(3):
            self.run_worker()
        self.assertEqual((self.job(track).state, self.job(track).finished_at), ("failed", job.finished_at))
        self.assertEqual(Track.objects.get(pk=track.pk).waveform_path, "")

    def test_locked_markers_and_repick(self):
        track = self.analyzed(self.cut_track())
        self.assertTrue(self.cues(track, approve=[NEXT])["ok"])
        value = Track.objects.get(pk=track.pk).next_start_seconds
        self.category.next_start_threshold_db_override = -12.0
        self.category.save()
        row = self.analyzed(track)
        self.assertEqual((row.next_start_seconds, row.cue_marker_state[NEXT]["protection"]), (value, "locked"))
        self.assertTrue(self.cues(track, unlock=[NEXT])["ok"])
        self.assertEqual(self.client.post(f"/api/tracks/{track.pk}/repick-cue-points/", data="{}",
                                          content_type="application/json").status_code, 200)
        self.assertNotEqual(Track.objects.get(pk=track.pk).next_start_seconds, value)

    def test_every_marker_an_operator_set_stays(self):
        from library.services import cue_markers
        track = self.cut_track()
        values = dict(zip(("cue_in_seconds", "sweep_start_seconds", "intro_until_seconds", "hook_in_seconds", "hook_out_seconds",
                           "outro_starts_seconds", "next_start_seconds", "cue_out_seconds"), (0.5, 1, 1.5, 2, 2.5, 5, 6, 7)))
        self.assertEqual(set(values), set(cue_markers.MARKERS))
        done = cue_markers.operator_edit(track.pk, expected_revision=track.cue_marker_revision, user=self.user, values=values)
        self.assertTrue(done.ok, done)
        row = self.analyzed(track)
        self.assertEqual({name: getattr(row, name) for name in values}, values)

    def test_a_check_and_a_waveform_say_the_same_when_the_check_is_gone(self):
        track = self.analyzed(self.cut_track())
        TrackIntegrityCheck.objects.all().delete()
        self.assertIn("final MP3 frame", media_review.describe(track.pk)["condition"]["summary"])

    def test_after_the_file_is_exchanged_nothing_of_it_is_used(self):
        track = self.analyzed(self.cut_track())
        shutil.copy(self.folder / "terminal-id3.mp3", track.filepath)
        self.assertIsNone(waveform_cache.measured_audio_revision(Track.objects.get(pk=track.pk)))
        self.assertIsNone(self.on_air(track)[0])


class PlaybackTests(_Folder):
    """GStreamer plays the original, cut file. Its samples and times against those of the intact one."""

    def test_samples_times_and_end(self):
        for name in FORMATS:
            for count in ("1", "0"):
                with self.subTest(name, count=count):
                    whole = self.intact(name, "-write_xing", count)
                    path = refused_cut(whole, self.scratch / "cut.mp3")
                    sound, first, end, duration = play(path)
                    intact, intact_first, intact_end, _ = play(whole)
                    self.assertEqual((first, intact_first), (0.0, 0.0))
                    result = analyze(path)[0]
                    rate, frames = result.identity["sample_rate"], len(sound) // 8
                    frame = 1152 if rate >= 32000 else 576
                    self.assertEqual(result.identity["algorithm"], audio_identity.CUT_ALGORITHM)
                    # FFmpeg leaves out the encoder's delay where the file states it, for an intact file just the same.
                    # GStreamer may also make a frame of the cut one and the bytes behind it: at most 26 ms at the very end.
                    delay = 1105 if count == "1" else 0
                    self.assertIn(frames - result.identity["frames"] - delay, (0, frame))
                    verified = (result.identity["frames"] + delay) * 8
                    self.assertEqual(sound[:verified], intact[:verified])
                    self.assertAlmostEqual(end, frames / rate, delta=0.001)
                    self.assertAlmostEqual(duration, end, delta=0.06)
                    self.assertAlmostEqual(end, result.times[-1], delta=0.15)

    def test_seek_and_pause(self):
        for name in ("cbr128", "vbr", "mono-22k"):
            with self.subTest(name):
                whole = self.intact(name)
                path = cut(whole, self.scratch / "cut.mp3")
                for seconds in (2.0, 5.5):
                    sound, first, end, _ = play(path, seek=seconds)
                    intact, intact_first, _, _ = play(whole, seek=seconds)
                    self.assertAlmostEqual(first, intact_first, delta=0.03)
                    self.assertAlmostEqual(first, seconds, delta=0.1)
                    self.assertGreater(len(sound), 0)
                self.assertEqual(hashlib.sha256(play(path, pause=True)[0]).digest(), hashlib.sha256(play(path)[0]).digest())

    def test_after_a_seek_or_restart_an_mp3_plays_to_its_end(self):
        self.assertIsNone(playout_end.after_seek(6.0, 2.0, "/x/cut.mp3")[0])


@decks.ON
class DeckTests(decks._Pipeline, Station, TransactionTestCase):
    """Two real decks: Cue Out, Next Start and the end of the file of cut MP3s."""
    analyzed, stored, play = (decks.RangeCueOutOnDecks.analyzed, decks.RangeCueOutOnDecks.stored, decks.RangeCueOutOnDecks.play)

    def quiet(self, name, *options):
        """Six seconds of tone and four of silence, cut in its last frame."""
        whole = write(self.path.with_name("whole.mp3"), np.concatenate([tone(6, -20), silence(4)]), RATE, 2, *options)
        path = refused_cut(whole, self.path.with_name(name))
        track = self.stored(path, 10.0)
        reference = analyze(whole)[0]
        return track, reference

    def test_cue_out_on_two_decks(self):
        from library.services import cue_out
        rows = []
        for name, options in (("cbr.mp3", ("-b:a", "192k")), ("vbr.mp3", ("-q:a", "2"))):
            track, reference = self.quiet(name, *options)
            row = self.analyzed(track)
            self.assertTrue(waveform_cache.validate(row).incomplete_end)
            self.assertAlmostEqual(row.cue_out_seconds, cue_out.propose(reference.tail, reference.identity, "threshold", -90.0), delta=0.03)
            rows.append(row)
        first, second = self.play(*rows)
        self.assertEqual((first[0], second[0]), ((1, ["cue_out"]), (1, ["cue_out"])))
        for played, row in zip((first, second), rows):
            self.assertAlmostEqual(played[1][0], row.cue_out_seconds, delta=0.4)
        self.assertGreater(self.sound.trace().present(1000, 0, 60), 11.8)               # nothing audible was cut

    def test_the_end_of_the_file_without_a_cue_out(self):
        self.setting("off")
        track = self.analyzed(self.quiet("end.mp3", "-b:a", "192k")[0])
        self.assertIsNone(track.cue_out_seconds)
        (events, reasons), seconds = self.play(track)[0]
        self.assertEqual((events, reasons), (1, ["eos"]))
        self.assertAlmostEqual(seconds[0], 10.0, delta=0.4)
