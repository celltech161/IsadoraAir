"""R10-B: background D4-P of the audio inside a file that the strict decoder refuses (docs/RANGE_ANALYSIS.md).

Generated media in per-run temporary directories. No station media, database or service is touched."""
import copy
import json
import os
import shutil
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import User
from django.db import connection, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from library.management.commands import analyze_tracks
from library.models import AnalysisConfig, Artist, Track, TrackAnalysisJob, TrackIntegrityCheck
from library.services import analysis_jobs, audio_identity, cue_markers, cue_out, decoder_errors, integrity_checks, \
    media_integrity as integrity, media_publication, playout_end, range_analysis, stereo_analysis, waveform_cache
from library.tests import media_integrity_fixtures as fixtures
from library.tests.test_analysis_jobs_r7 import _Jobs

SETTINGS = (4410, 0.05, 2400)
NEXT, OUT = "next_start_seconds", "cue_out_seconds"


class Corpus:
    folder = cases = None

    @classmethod
    def get(cls):
        if cls.folder is None:
            cls.folder = Path(tempfile.mkdtemp(prefix="range-"))
            cls.cases = fixtures.build(cls.folder)
        return cls


def tearDownModule():
    if Corpus.folder:
        shutil.rmtree(Corpus.folder)
        Corpus.folder = None


def analyze(path, timeout=600):
    """As the worker does it: ``(result, Fallback or None, AnalysisFailed or None)``."""
    witness = audio_identity.stat_source(path)
    try:
        return stereo_analysis.analyze(str(path), witness, *SETTINGS, timeout=timeout), None, None
    except stereo_analysis.AnalysisFailed as exc:
        if exc.code not in stereo_analysis.CONTENT_CODES:
            return None, None, exc
        found = range_analysis.after_refusal(exc, str(path), witness, *SETTINGS, timeout=timeout)
        return found.result, found, exc


def measures(result):
    """Everything an analysis stores or calculates, except which method verified it."""
    length = result.times[-1]
    return {"identity": {k: v for k, v in result.identity.items() if k != "algorithm"}, "times": result.times,
            "envelope": result.envelope_db, "left": result.samples_left, "right": result.samples_right, "tail": result.tail,
            "next": analyze_tracks.detect_next_start(result.times, result.envelope_db, length, -26.0),
            "in": analyze_tracks.detect_cue_in(result.times, result.envelope_db, length, -45.0, 0.1),
            "out": cue_out.propose(result.tail, result.identity, "threshold", -90.0)}


class Programs:
    """Counts the programs that analysis and inspection start."""

    def __enter__(self):
        self.names, self.patches = [], []
        for owner in (stereo_analysis.subprocess,):
            real = owner.Popen
            names = self.names

            class Counted(real):
                def __init__(self, cmd, *args, **kwargs):
                    names.append(cmd[0])
                    super().__init__(cmd, *args, **kwargs)
            self.patches.append(mock.patch.object(owner, "Popen", Counted))
        audio_identity.decoder_version()
        for patch in self.patches:
            patch.start()
        return self.names

    def __exit__(self, *exc):
        for patch in self.patches:
            patch.stop()


class _Files:
    def files(self):
        self.folder, self.cases = Corpus.get().folder, Corpus.cases
        self.scratch = Path(tempfile.mkdtemp(prefix="range-test-"))
        self.addCleanup(shutil.rmtree, self.scratch)

    def stub(self, **programs):
        folder = self.scratch / "bin"
        folder.mkdir(exist_ok=True)
        for name, body in programs.items():
            (folder / name).write_text(f"#!/bin/sh\n{body}\n")
            (folder / name).chmod(0o755)
        return mock.patch.dict(os.environ, PATH=f"{folder}:{os.environ['PATH']}")


class CorpusTests(_Files, SimpleTestCase):
    def setUp(self):
        self.files()

    def test_every_generated_file(self):
        """Files that pass are analyzed once, as before. Refused ones get exactly the accepted inspector's answer."""
        intact = {suffix: measures(analyze(self.folder / name)[0]) for suffix, name in (
            (".mp3", "base.mp3"), (".flac", "clean.flac"))}
        ranged = 0
        for name, (_expected, _codes, truth) in self.cases.items():
            with self.subTest(name, truth=truth):
                path = self.folder / name
                before = audio_identity.stat_source(path)
                with Programs() as programs:
                    result, found, refused = analyze(path)
                accepted = integrity.inspect(path)
                self.assertEqual(before, audio_identity.stat_source(path))
                self.assertEqual(refused is None, accepted.strict["verified"])
                if refused is None:
                    self.assertEqual(result.identity["algorithm"], audio_identity.ALGORITHM)
                    self.assertLessEqual(programs.count("ffmpeg"), 1 if result.strategy == "single" else 2)
                    self.assertNotIn("flac", programs)
                    continue
                report = found.report
                self.assertEqual((report.method, report.completeness, report.codes),
                                 (accepted.method, accepted.completeness, accepted.codes))
                cut = range_analysis.only_the_last_frame(accepted)
                self.assertEqual(cut, name in ("terminal-id3.mp3", "terminal-lyrics.mp3", "terminal-counted.mp3", "terminal-stub.mp3"))
                self.assertEqual(result is not None, cut or accepted.method == integrity.STRICT_RANGE)
                self.assertEqual(result is None, found.verification is None)
                if result is None:
                    self.assertEqual(found.code, refused.code)
                    continue
                if cut:                                     # test_incomplete_last_frame
                    self.assertEqual(result.identity["algorithm"], audio_identity.CUT_ALGORITHM)
                    continue
                ranged += 1
                self.assertEqual(result.identity["sha256"], accepted.identity["sha256"])
                self.assertEqual(result.identity["algorithm"], audio_identity.RANGE_ALGORITHM)
                self.assertIsNone(audio_identity.revision(result.identity))
                self.assertFalse(audio_identity.same_audio(result.identity, accepted.identity))
                self.assertEqual(found.verification["range"], accepted.audio_range)
                if "missing" not in truth and "wrong extension" not in truth:
                    self.assertEqual(measures(result), intact[path.suffix])
                span = found.verification["range"]
                self.assertIn(path.read_bytes()[span["offset"]:span["end"]],
                              (self.folder / ("base.mp3" if path.suffix == ".mp3" else "clean.flac")).read_bytes())
        self.assertEqual(ranged, 18)

    def test_other_damage_and_unknown_bytes_are_refused(self):
        for name in ("terminal-and-hole.mp3", "terminal-and-junk.mp3", "junk-tail.mp3", "junk-lead.mp3",
                     "cut-lyrics.mp3", "joined.mp3"):
            with self.subTest(name):
                result, found, _ = analyze(self.folder / name)
                if found is not None:
                    self.assertIsNone(result)
                    self.assertIsNone(found.verification)

    def test_mono_unusual_rates_and_several_channels(self):
        six = self.scratch / "six.flac"
        fixtures.ff("-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=0.3:duration=8:sample_rate=48000:seed=9",
                    "-af", "aeval=val(0)|val(0)/2|val(0)/3|val(0)/4|val(0)/5|val(0)/6:c=5.1", six)
        for source, single in ((self.folder / "clean-mono-48k-vbr.mp3", False), (self.folder / "clean-mpeg2-22k.mp3", False),
                               (six, False), (self.folder / "clean-mono.flac", True)):
            with self.subTest(source.name):
                path = self.scratch / f"wrapped-{source.name}"
                path.write_bytes(source.read_bytes() + (b"" if source.suffix == ".flac" else fixtures.lyrics3v2()) + fixtures.id3v1())
                plain, _, _ = analyze(source)
                result, found, refused = analyze(path)
                self.assertIsNotNone(refused)
                self.assertIsNotNone(result, found.reason)
                self.assertEqual(result.strategy == "single", single)
                self.assertEqual(measures(result), measures(plain))

    def test_a_refused_file_costs_one_more_decode(self):
        for name in ("lyrics3v2.mp3", "flac-id3-both.flac", "junk-tail.mp3"):
            with self.subTest(name), Programs() as programs:
                _, found, refused = analyze(self.folder / name)
                self.assertTrue(refused.refuses_file)
                self.assertIsNotNone(found.report)
            self.assertEqual(programs.count("ffmpeg"), 2)

    def test_several_streams_are_outside_this(self):
        path = self.scratch / "two.mka"
        fixtures.ff("-i", self.folder / "clean.flac", "-i", self.folder / "clean-mono.flac", "-map", 0, "-map", 1, "-c", "copy", path)
        witness = audio_identity.stat_source(path)
        with open(path, "rb") as handle, self.assertRaises(stereo_analysis.AnalysisFailed) as caught:
            stereo_analysis.analyze_range(handle.fileno(), str(path), witness, f"/proc/self/fd/{handle.fileno()}",
                                          (handle.fileno(),), *SETTINGS, timeout=60)
        self.assertEqual(caught.exception.code, "unsupported_settings")


class FailureTests(_Files, SimpleTestCase):
    def setUp(self):
        self.files()

    def test_a_decoder_that_fails_only_on_the_range(self):
        real = shutil.which("ffmpeg")
        for body, code in (("kill -9 $$", "operational"),
                           ('echo "[flac @ 0x1] Cannot allocate memory" >&2; exit 1', "operational"),
                           ('echo "[af#0:0 @ 0x1] Error reinitializing filters!" >&2; exit 1', "waveform_failed")):
            for name in ("lyrics3v2.mp3", "flac-id3-tail.flac"):
                with self.subTest(name, body=body), \
                        self.stub(ffmpeg=f'case "$*" in *subfile*) {body};; esac\nexec {real} "$@"'):
                    result, found, _ = analyze(self.folder / name)
                    self.assertIsNone(result)
                    self.assertIsNone(found.report)
                    self.assertIn(found.code, (code, "decoder_killed") if code == "operational" else (code,))

    def test_a_missing_or_stopped_flac_or_a_time_limit(self):
        with self.stub(flac="kill -9 $$"):
            self.assertEqual(analyze(self.folder / "flac-id3-tail.flac")[1].code, "operational")
        with self.stub(flac="exec sleep 30"):
            began = time.monotonic()
            _, found, _ = analyze(self.folder / "flac-id3-tail.flac", timeout=3)
            self.assertIn(found.code, ("time_limit", "operational"))
            self.assertLess(time.monotonic() - began, 12)
        refused = stereo_analysis.AnalysisFailed("x", "undecodable", True)
        found = range_analysis.after_refusal(refused, "x", {}, *SETTINGS, timeout=0)
        self.assertEqual((found.code, found.result), ("time_limit", None))

    def test_a_file_replaced_before_or_during_the_look(self):
        path, other = self.scratch / "a.mp3", self.scratch / "b.mp3"
        real = integrity.structure
        for in_place in (False, True):
            shutil.copy(self.folder / "lyrics3v2.mp3", path)
            shutil.copy(self.folder / "stacked-no-header.mp3", other)

            def change(*args):
                if in_place:
                    path.write_bytes(other.read_bytes())
                elif other.exists():
                    os.replace(other, path)
                return real(*args)
            with self.subTest(in_place=in_place), mock.patch.object(integrity, "structure", change):
                result, found, _ = analyze(path)
                self.assertEqual((result, found.code, found.report), (None, "source_changed", None))
        shutil.copy(self.folder / "lyrics3v2.mp3", path)
        old = {**audio_identity.stat_source(path), "ino": 1}
        found = range_analysis.after_refusal(stereo_analysis.AnalysisFailed("x", "undecodable", True), str(path), old,
                                             *SETTINGS, timeout=60)
        self.assertEqual((found.code, found.result), ("source_changed", None))

    def test_a_failed_waveform_branch_does_not_condemn_the_audio(self):
        """The combined decode fails outside the decoder. The strict identity is then asked itself, and passes."""
        real = shutil.which("ffmpeg")
        with self.stub(ffmpeg=f'case "$*" in *asplit*) echo "[af#0:0 @ 0x1] Error" >&2; exit 1;; esac\nexec {real} "$@"'):
            result, found, refused = analyze(self.folder / "clean.flac")
        self.assertFalse(refused.refuses_file)
        self.assertEqual((result, found.code, found.report.method, found.report.strict["verified"]),
                         (None, "waveform_failed", integrity.STRICT_FILE, True))
        self.assertEqual(analysis_jobs.CLASSES["waveform_failed"], "ambiguous")

    def test_words_of_the_tools(self):
        invalid = b"[aist#0:0/mp3 @ 0x1] [dec:mp3float @ 0x2] Error submitting packet to decoder: Invalid data found"
        for status, text, host, refuses in (
                (1, invalid, "", True), (0, b"[mp3float @ 0x1] Header missing", "", True),
                (1, b"[flac @ 0x5d] invalid residual", "", True), (1, b"[in#0/mp3 @ 0x1] Error opening input: End of file", "", True),
                (1, b"[af#0:0 @ 0x1] Error reinitializing filters!", "", False), (1, b"[out#0/s16le @ 0x1] Error writing", "", False),
                (1, b"", "", False), (1, b"x: Cannot allocate memory\n", "operational", False),
                (1, b"[flac @ 0x1] Task finished with error code: -12 (Cannot allocate memory)", "operational", False),
                (1, b"[in#0 @ 0x1] Error during demuxing: Input/output error", "", False),
                (127, b"ffprobe: error while loading shared libraries", "operational", False),
                (-9, invalid, "decoder_killed", False)):
            with self.subTest(text, status=status):
                self.assertEqual(decoder_errors.host_failure(status, text), host)
                self.assertEqual(decoder_errors.refuses_input(status, text), refuses)
        locked = self.scratch / "locked.flac"
        locked.write_bytes(b"x")
        locked.chmod(0)
        for body, code in (('echo "x: Cannot allocate memory" >&2; exit 1', "operational"), ("exit 127", "operational"),
                           ('echo "x: Invalid data found when processing input" >&2; exit 1', "unreadable")):
            with self.subTest(body), self.stub(ffprobe=body):
                with self.assertRaises(audio_identity.IdentityUnavailable) as strict:
                    audio_identity.compute(self.folder / "base.mp3")
                self.assertEqual((strict.exception.code, analyze(self.folder / "base.mp3")[2].code), (code, code))


class CacheTests(_Files, SimpleTestCase):
    """What a range cache is worth to the validator, and what may not pass for one."""

    def setUp(self):
        self.files()
        self.path = self.folder / "lyrics3v2.mp3"
        self.result, found, _ = analyze(self.path)
        self.payload = waveform_cache.build_payload(
            7, identity=self.result.identity, source=audio_identity.stat_source(self.path), writer="analysis",
            started_ns=time.time_ns(), analysis={"sample_rate": 4410, "window_seconds": self.result.window_seconds,
                                                 "waveform_points": 2400},
            analysis_duration=self.result.times[-1], times=self.result.times, envelope_db=self.result.envelope_db,
            samples_left=self.result.samples_left, samples_right=self.result.samples_right,
            envelope_method=stereo_analysis.ENVELOPE_METHOD) | {
            "tail": self.result.tail, "verification": found.verification,
            "marker_revision": 0, "markers": {name: None for name in cue_markers.MARKERS}}

    def verdict(self, change=None, **track):
        payload = copy.deepcopy(self.payload)
        if change:
            change(payload)
        cache = self.scratch / "7.json"
        cache.write_text(json.dumps(payload))
        self.fake = SimpleNamespace(**{"pk": 7, "filepath": str(self.path), "waveform_path": str(cache), "cue_marker_revision": 0,
                                       "duration_seconds": self.result.times[-1], "cue_marker_state": {},
                                       **{name: None for name in cue_markers.MARKERS}, **track})
        return waveform_cache.validate(self.fake)

    def test_it_is_measurable_and_never_trusted(self):
        for revision, status in ((0, waveform_cache.RANGE_VERIFIED), (3, waveform_cache.RANGE_VERIFIED_STALE_MARKERS)):
            verdict = self.verdict(cue_marker_revision=revision)
            self.assertEqual((verdict.status, verdict.trusted, verdict.measurable, verdict.displayable, verdict.markers_current),
                             (status, False, True, True, revision == 0))
            self.assertIsNone(waveform_cache.current_audio_revision(self.fake))
            self.assertEqual(waveform_cache.measured_audio_revision(self.fake), "range:" + self.result.identity["sha256"])

    def test_incomplete_or_contradictory_evidence_is_only_shown(self):
        def strict(p):
            p["audio_identity"]["algorithm"] = audio_identity.ALGORITHM

        def also(function):
            return lambda p: function(p["verification"])
        for name, change in {
                "a strict identity with a range claim": strict,
                "no evidence": lambda p: p.pop("verification"), "not an object": lambda p: p.update(verification="yes"),
                "another method": also(lambda v: v.update(method="strict_file")),
                "another inspector": also(lambda v: v.update(inspector="range/2")),
                "damaged": also(lambda v: v.update(completeness="incomplete_or_damaged")),
                "unproven": also(lambda v: v.update(completeness="unproven")), "no completeness": also(lambda v: v.pop("completeness")),
                "a doubt": also(lambda v: v.update(findings=["unidentified_bytes"])),
                "a last frame": also(lambda v: v.update(findings=["partial_final_frame"])),
                "an unknown finding": also(lambda v: v.update(findings=["new"])),
                "no range": also(lambda v: v.pop("range")), "an empty range": also(lambda v: v.update(range={"offset": 5, "end": 5})),
                "beyond the file": also(lambda v: v["range"].update(end=10**9)),
                "another file": lambda p: p["source"].update(ino=1)}.items():
            with self.subTest(name):
                verdict = self.verdict(change)
                self.assertEqual((verdict.status, verdict.trusted, verdict.measurable, verdict.displayable),
                                 (waveform_cache.UNVERIFIED_AUDIO, False, False, True))
                self.assertIsNone(waveform_cache.measured_audio_revision(self.fake))
                self.assertIsNone(waveform_cache.current_audio_revision(self.fake))

    def test_beside_an_earlier_audio_identity(self):
        """The engine is not restarted: it may load today's reader beside the audio_identity that it already has."""
        names = ("RANGE_ALGORITHM", "RANGE_PREFIX", "measured_revision", "is_range_revision")
        saved = {name: getattr(audio_identity, name) for name in names}
        self.addCleanup(lambda: [setattr(audio_identity, name, value) for name, value in saved.items()])
        for name in names:
            delattr(audio_identity, name)
        self.assertEqual(self.verdict().status, waveform_cache.UNVERIFIED_AUDIO)
        self.assertIsNone(waveform_cache.current_audio_revision(self.fake))

        def whole(payload):
            payload["audio_identity"]["algorithm"] = audio_identity.ALGORITHM
            del payload["verification"]
        self.assertTrue(self.verdict(whole).trusted)
        self.assertEqual(waveform_cache.current_audio_revision(self.fake), self.result.identity["sha256"])

    def test_repick_gives_what_the_analysis_gave(self):
        length = self.result.times[-1]
        for next_db, cue_db in ((-26.0, -45.0), (-14.0, -20.0)):
            self.assertEqual(analyze_tracks.repick_from_payload(self.payload, next_db, cue_db, 0.1), (
                analyze_tracks.detect_next_start(self.result.times, self.result.envelope_db, length, next_db),
                analyze_tracks.detect_cue_in(self.result.times, self.result.envelope_db, length, cue_db, 0.1)))


class _Station(_Files, _Jobs):
    def setUp(self):
        super().setUp()
        self.files()
        AnalysisConfig.objects.update_or_create(pk=1, defaults={"cue_out_mode": "threshold", "cue_out_threshold_db": -90})

    def refused(self, name="lyrics3v2.mp3", target=None):
        """A Track whose file is a copy of a fixture."""
        path = self.media / (target or name)
        shutil.copy(self.folder / name, path)
        return Track.objects.create(filepath=str(path), filename=path.name, title=name, artist=self.artist, duration_seconds=8.0,
                                    category=self.category, format=path.suffix.lstrip("."), ready2air=False)

    def quiet_end(self, name="tail.mp3"):
        """Six seconds of tone, then silence, and a Lyrics3 tag: it has an automatic Cue Out."""
        path = self.media / name
        fixtures.ff("-f", "lavfi", "-i", "sine=440:duration=6:sample_rate=44100", "-af", "apad=pad_dur=4", "-ac", 2,
                    "-c:a", "libmp3lame", "-b:a", "128k", path)
        path.write_bytes(path.read_bytes() + fixtures.lyrics3v2() + fixtures.id3v1())
        return Track.objects.create(filepath=str(path), filename=name, title=name, artist=self.artist, duration_seconds=10.0,
                                    category=self.category, format="mp3", ready2air=True)

    def page(self, track):
        return self.client.get(f"/api/tracks/{track.pk}/cue-markers/").json()

    def cues(self, track, **body):
        revision = Track.objects.get(pk=track.pk).cue_marker_revision
        return self.client.post(f"/api/tracks/{track.pk}/cue-markers/", data=json.dumps({"cue_marker_revision": revision, **body}),
                                content_type="application/json").json()

    def on_air(self, track):
        return playout_end.resolve(Track.objects.get(pk=track.pk))

    def looks(self):
        return mock.patch.object(range_analysis, "after_refusal", wraps=range_analysis.after_refusal)

    def queue(self, track):
        cue_markers.request_analysis(Track.objects.filter(pk=track.pk))


class WorkerTests(_Station):
    def test_a_refused_file_is_analyzed_and_says_how(self):
        track = self.refused()
        before = audio_identity.stat_source(track.filepath)
        with mock.patch.object(integrity, "inspect", wraps=integrity.inspect) as inspect:
            self.post(track)
            self.run_worker()
            self.run_worker()
            inspect.assert_called_once()                          # the integrity check has its answer from here
        job, row = self.job(track), Track.objects.get(pk=track.pk)
        self.assertEqual((job.state, job.result["outcome"], job.result["completeness"], job.result["findings"]),
                         ("completed", "range_verified", "complete", ["valid_historical_metadata"]))
        self.assertEqual((row.ready2air, row.waveform_path != "", row.next_start_seconds is not None), (False, True, True))
        self.assertTrue(row.cue_marker_state[NEXT]["audio_revision"].startswith("range:"))
        self.assertEqual(audio_identity.stat_source(track.filepath), before)
        verdict = self.verdict(track)
        self.assertEqual((verdict.trusted, verdict.range_verified), (False, True))
        page = self.page(track)
        self.assertEqual((page["audio_verified"], page["audio_identified"], page["repick_available"]), (False, True, True))
        self.assertIn("The audio is complete.", page["waveform"]["explanation"])
        self.assertEqual(page["waveform"]["trusted"], False)
        check = self.status(track)["integrity"]
        self.assertEqual((check["state"], [a["tone"] for a in check["answers"]]), ("done", ["ok", "warn", "ok"]))
        shown = self.client.get(f"/api/waveform/{track.pk}/").json()
        self.assertEqual((shown["trust"]["trusted"], shown["trust"]["range_verified"]), (False, True))
        self.assertTrue(shown["trust"]["audio_revision"].startswith("range:"))

    def test_an_unknown_original_length_is_said_and_never_called_complete(self):
        track = self.refused("one-frame-less-lyrics.mp3")
        self.post(track)
        self.run_worker()
        self.assertEqual(self.job(track).result["completeness"], "no_loss_found")
        text = self.page(track)["waveform"]["explanation"]
        self.assertIn("does not state its original length", text)
        self.assertNotIn("is complete", text)

    def test_only_the_background_worker_does_this(self):
        track = self.refused()
        row = (track.pk, track.filepath, track.filename, 8.0, track.title, "A", "")
        with self.looks() as look:
            outcome = analyze_tracks.analyze_one_track(row, self.CFG, self.waves, True)
            self.assertEqual((bool(outcome), outcome.code), (False, "undecodable"))
            staged = self.scratch / "staged.mp3"
            shutil.copy(track.filepath, staged)
            with self.assertRaises(media_publication.PublicationFailed):
                media_publication._decode(staged, Path(track.filepath), SETTINGS, "d4p")
            with override_settings(TRACK_ANALYSIS_BACKEND="legacy"):
                self.post(track)
                self.run_worker()
            look.assert_not_called()

    def test_damage_is_final_and_looked_at_once(self):
        track = self.refused("cut-lyrics.mp3")
        with self.looks() as look:
            self.queue(track)
            self.run_worker()
            job = self.job(track)
            self.assertEqual((job.state, job.error_code, job.attempts), ("failed", "undecodable", 1))
            self.assertEqual(TrackIntegrityCheck.objects.get(track_id=track.pk).report["method"], "none")
            for _ in range(2):
                self.queue(track)
                self.run_worker()
                self.assertEqual(self.job(track).state, "failed")
            self.assertEqual(look.call_count, 1)
            self.post(track)                                     # an operator's request always looks again
            self.run_worker()
            self.assertEqual(look.call_count, 2)
        self.assertEqual(Track.objects.get(pk=track.pk).waveform_path, "")

    def test_an_operator_is_never_answered_from_a_check(self):
        """Even one that was completed between the click and the start of the analysis."""
        track = self.refused("cut-lyrics.mp3")
        self.post(track)
        TrackIntegrityCheck.objects.create(
            track_id=track.pk, state="done", priority=0, automatic=True, requested_at=timezone.now(), finished_at=timezone.now(),
            source=audio_identity.stat_source(track.filepath), report=integrity_checks._kept(integrity.inspect(track.filepath)))
        self.assertGreater(TrackIntegrityCheck.objects.get().finished_at, self.job(track).requested_at)
        with self.looks() as look:
            self.run_worker()
            self.assertEqual((look.call_count, self.job(track).state), (1, "failed"))
            self.queue(track)                                    # a background request may use it
            self.run_worker()
            self.assertEqual(look.call_count, 1)

    def test_an_old_answer_counts_only_for_the_same_file_rules_and_decoder(self):
        track = self.refused("cut-lyrics.mp3")
        self.queue(track)
        self.run_worker()
        check, source = TrackIntegrityCheck.objects.get(track_id=track.pk), audio_identity.stat_source(track.filepath)
        self.assertTrue(integrity_checks.known_refusal(track.pk, source))
        for change in ({"inspector": "range/0"}, {"decoder": "ffmpeg 1"}, {"method": "strict_audio_range"}, {"method": "strict_file"},
                       {"status": "time_limit"}, {"inspector": None}):
            TrackIntegrityCheck.objects.filter(pk=check.pk).update(report={**check.report, **change})
            self.assertFalse(integrity_checks.known_refusal(track.pk, source), change)
        TrackIntegrityCheck.objects.filter(pk=check.pk).update(report=check.report)
        self.assertFalse(integrity_checks.known_refusal(track.pk, {**source, "ctime_ns": 1}))

    def test_host_failures_are_retried_and_never_called_damage(self):
        track = self.refused()
        real = shutil.which("ffmpeg")
        self.post(track)
        with self.stub(ffmpeg=f'case "$*" in *subfile*) kill -9 $$;; esac\nexec {real} "$@"'):
            self.run_worker()
        job = self.job(track)
        self.assertEqual((job.state, job.error_class), ("retry", "operational"))
        self.assertFalse(TrackIntegrityCheck.objects.exists())
        self.due_now(track)
        self.run_worker()
        self.assertEqual((self.job(track).state, self.job(track).result["outcome"]), ("completed", "range_verified"))

    def test_a_failed_attempt_leaves_everything_earlier_alone(self):
        track = self.refused()
        self.post(track)
        self.run_worker()
        cache, row = self.cache(track).read_bytes(), self.full_row(track)
        path = Path(track.filepath)
        path.write_bytes((self.folder / "cut-lyrics.mp3").read_bytes())
        self.post(track)
        self.run_worker()
        self.assertEqual((self.job(track).state, self.cache(track).read_bytes()), ("failed", cache))
        self.assertEqual({**self.full_row(track), "updated_at": None}, {**row, "updated_at": None})
        self.assertEqual(self.verdict(track).status, waveform_cache.UNVERIFIED_AUDIO)

    def test_nothing_reopens_failed_jobs_after_the_update(self):
        """As the update finds them: failed under r0181, with its configuration and with or without its integrity row."""
        tracks = [self.refused(target=f"{n}.mp3") for n in range(3)]
        for track in tracks:
            self.queue(track)
        with mock.patch.object(range_analysis, "after_refusal", return_value=range_analysis.Fallback("undecodable", "x")):
            self.run_worker()
        self.assertEqual({self.job(t).state for t in tracks}, {"failed"})
        self.assertEqual(set(self.job(tracks[0]).configuration), {
            "backend", "sample_rate", "window_seconds", "waveform_points", "next_start_db", "cue_in_db", "cue_in_min_seconds",
            "cue_out", "cue_out_db", "cue_out_detector"})
        TrackIntegrityCheck.objects.filter(track_id=tracks[0].pk).delete()
        TrackIntegrityCheck.objects.filter(track_id=tracks[1].pk).update(state="done", report={"status": "inspected"})
        with self.analyses() as analyses, mock.patch.object(
                analysis_jobs.time, "time_ns", return_value=time.time_ns() + 10**13):
            for _ in range(2):
                analysis_jobs._touch()
                self.run_worker()
            analyses.assert_not_called()
        self.assertEqual({self.job(t).state for t in tracks}, {"failed"})
        self.queue(tracks[1])                                    # a request for one of them does, and only for that one
        self.run_worker()
        self.assertEqual([self.job(t).state for t in tracks], ["failed", "completed", "failed"])
        self.assertEqual(self.job(tracks[1]).result["outcome"], "range_verified")

    def test_a_request_already_answered_keeps_the_outcome(self):
        track = self.refused()
        self.post(track)
        self.run_worker()
        TrackAnalysisJob.objects.filter(track_id=track.pk).update(state="pending", origin="request", result={},
                                                                  requested_at=timezone.now() - timedelta(minutes=5))
        with self.analyses() as analyses:
            self.run_worker()
            analyses.assert_not_called()
        result = self.job(track).result
        self.assertEqual((result["already_analyzed"], result["outcome"], result["completeness"], result["findings"]),
                         (True, "range_verified", "complete", ["valid_historical_metadata"]))

    def test_the_file_repaired_later_is_verified_as_a_file(self):
        track = self.refused()
        self.post(track)
        self.run_worker()
        Path(track.filepath).write_bytes((self.folder / "base.mp3").read_bytes())
        self.post(track)
        self.run_worker()
        self.assertEqual((self.job(track).result["outcome"], self.verdict(track).trusted), ("verified", True))
        self.assertNotIn("verification", json.loads(self.cache(track).read_bytes()))


class IntegrityRecordTests(_Station):
    def setUp(self):
        super().setUp()
        self.one = self.refused("cut-lyrics.mp3")
        self.report = integrity.inspect(self.one.filepath)

    def test_an_operators_question_and_a_newer_answer_stay(self):
        S, began = TrackIntegrityCheck.State, timezone.now()
        make = TrackIntegrityCheck.objects.update_or_create
        for state, automatic, finished, kept in (
                (S.PENDING, False, None, True), (S.RUNNING, False, None, True), (S.RUNNING, True, None, True),
                (S.DONE, False, began + timedelta(seconds=1), True), (S.DONE, False, began - timedelta(days=1), False),
                (S.PENDING, True, None, False)):
            with self.subTest(state=state, automatic=automatic, finished=finished):
                make(track_id=self.one.pk, defaults=dict(state=state, automatic=automatic, finished_at=finished,
                                                         requested_at=began, requested_by=self.user, report={"old": True}))
                self.assertEqual(integrity_checks.record(self.one.pk, self.report, began), not kept)
                row = TrackIntegrityCheck.objects.get(track_id=self.one.pk)
                self.assertEqual((row.state, row.report.get("old", False)), (state, True) if kept else (S.DONE, False))

    def test_an_operators_check_asked_for_during_the_analysis_is_still_run(self):
        real = range_analysis.after_refusal

        def ask(*args, **kwargs):
            integrity_checks.request_by_operator(self.one, self.user)
            return real(*args, **kwargs)
        self.queue(self.one)
        with mock.patch.object(range_analysis, "after_refusal", side_effect=ask), \
                mock.patch.object(integrity, "inspect", wraps=integrity.inspect) as inspect:
            self.run_worker()
        self.assertEqual(inspect.call_count, 2)
        row = TrackIntegrityCheck.objects.get(track_id=self.one.pk)
        self.assertEqual((row.state, row.automatic, row.requested_by), ("done", False, self.user))

    def test_an_operator_takes_over_a_waiting_automatic_check(self):
        """Asked for during the analysis, whatever the waiting check's priority: it is no longer an automatic one."""
        real = range_analysis.after_refusal
        for priority in (integrity_checks.AUTOMATIC, integrity_checks.OPERATOR):
            with self.subTest(priority=priority):
                TrackIntegrityCheck.objects.all().delete()
                integrity_checks._ask(self.one.pk, priority=priority, automatic=True)
                asked = []

                def ask(*args, **kwargs):
                    asked.append(timezone.now())
                    integrity_checks.request_by_operator(self.one, self.user)
                    return real(*args, **kwargs)
                self.post(self.one)
                with mock.patch.object(range_analysis, "after_refusal", side_effect=ask), \
                        mock.patch.object(integrity, "inspect", wraps=integrity.inspect) as inspect:
                    self.run_worker()
                self.assertEqual(inspect.call_count, 2)          # the analysis' own look, and then the operator's
                row = TrackIntegrityCheck.objects.get(track_id=self.one.pk)
                self.assertEqual((row.state, row.automatic, row.requested_by, row.attempts), ("done", False, self.user, 1))
                self.assertGreaterEqual(row.requested_at, asked[0])
                self.assertGreater(row.started_at, self.job(self.one).finished_at)

    def test_who_asked_first_and_a_running_check_stay(self):
        other = type(self.user).objects.create_superuser("second", "second@example.invalid", "pw")
        integrity_checks.request_by_operator(self.one, self.user)
        first = TrackIntegrityCheck.objects.values().get()
        integrity_checks.request_by_operator(self.one, other)
        integrity_checks._ask(self.one.pk, priority=integrity_checks.OPERATOR, automatic=True)
        self.assertEqual(TrackIntegrityCheck.objects.values().get(), first)
        TrackIntegrityCheck.objects.update(state="running", automatic=True, requested_by=None)
        running = TrackIntegrityCheck.objects.values().get()
        integrity_checks.request_by_operator(self.one, self.user)
        self.assertEqual(TrackIntegrityCheck.objects.values().get(), running)

    def test_no_answer_is_not_recorded(self):
        for status in (integrity.TIME_LIMIT, integrity.SOURCE_CHANGED, integrity.OPERATIONAL_FAILURE):
            self.assertFalse(integrity_checks.record(self.one.pk, integrity.Report("x", status), timezone.now()))
        self.assertFalse(integrity_checks.record(self.one.pk, None, timezone.now()))
        self.assertFalse(TrackIntegrityCheck.objects.exists())


class RaceTests(TransactionTestCase):
    def test_a_request_while_an_analysis_stores_its_answer(self):
        """Two real connections. The request must not fall between "is done" and "is waiting"."""
        user = User.objects.create_superuser("operator", "o@example.invalid", "pw")
        track = Track.objects.create(filepath="/nonexistent/a.mp3", filename="a.mp3", title="A",
                                     artist=Artist.objects.create(name="Race"))
        integrity_checks._ask(track.pk, priority=integrity_checks.AUTOMATIC, automatic=True)

        def body():
            try:
                integrity_checks.request_by_operator(track, user)
            finally:
                connection.close()
        asking = threading.Thread(target=body)
        with mock.patch.object(analysis_jobs, "WAKE_PATH", Path("/nonexistent/wake")):
            with transaction.atomic():
                self.assertTrue(integrity_checks.record(
                    track.pk, integrity.Report("a.mp3", integrity.INSPECTED, witness={}), timezone.now()))
                asking.start()
                asking.join(1)
                self.assertTrue(asking.is_alive())               # it waits for this transaction
            asking.join(20)
        row = TrackIntegrityCheck.objects.get()
        self.assertEqual((row.state, row.automatic, row.requested_by), ("pending", False, user))


class MarkerTests(_Station):
    def analyzed(self, track):
        self.post(track)
        self.run_worker()
        self.assertEqual(self.job(track).result.get("outcome"), "range_verified", self.job(track).reason)
        return Track.objects.get(pk=track.pk)

    def test_repick_for_one_track_and_a_category(self):
        track = self.analyzed(self.refused())
        first = track.next_start_seconds
        self.category.next_start_threshold_db_override = -12.0
        self.category.save()
        with Programs() as programs:
            self.assertEqual(self.client.post(f"/api/tracks/{track.pk}/repick-cue-points/", data="{}",
                                              content_type="application/json").status_code, 200)
            answer = self.client.post(f"/api/categories/{self.category.pk}/repick-cue-points/").json()
        self.assertEqual((programs, answer["skipped"]), ([], 0))
        row = Track.objects.get(pk=track.pk)
        self.assertNotEqual(row.next_start_seconds, first)
        self.assertTrue(row.cue_marker_state[NEXT]["audio_revision"].startswith("range:"))

    def test_locked_markers_survive_and_approvals_name_the_range(self):
        track = self.analyzed(self.refused())
        self.assertTrue(self.cues(track, approve=[NEXT])["ok"])
        page = self.page(track)
        self.assertEqual(page["cue_marker_review"][NEXT]["display"], "approved")
        value = Track.objects.get(pk=track.pk).next_start_seconds
        self.category.next_start_threshold_db_override = -12.0
        self.category.save()
        row = self.analyzed(track)
        self.assertEqual((row.next_start_seconds, row.cue_marker_state[NEXT]["protection"]), (value, "locked"))
        # The same sound in a file that passes as a whole is not what was approved.
        Path(track.filepath).write_bytes((self.folder / "base.mp3").read_bytes())
        self.post(track)
        self.run_worker()
        page = self.page(track)
        self.assertEqual((page["audio_verified"], page["cue_marker_review"][NEXT]["display"]), (True, "locked_other_audio"))
        self.assertEqual(Track.objects.get(pk=track.pk).next_start_seconds, value)

    def test_a_cue_out_is_used_on_air_whoever_decided_it(self):
        track = self.analyzed(self.quiet_end())
        value = track.cue_out_seconds
        self.assertAlmostEqual(value, 6.05, delta=0.1)
        self.assertEqual(self.on_air(track)[0], value)
        self.assertTrue(self.cues(track, approve=[OUT])["ok"])                 # approved
        self.assertEqual(self.on_air(track)[0], value)
        self.assertTrue(self.cues(track, unlock=[OUT])["ok"])                  # and released again
        self.assertEqual(self.on_air(track)[0], value)

    def test_and_not_once_the_audio_is_another(self):
        for approved in (False, True):
            track = self.analyzed(self.quiet_end(f"{approved}.mp3"))
            if approved:
                self.assertTrue(self.cues(track, approve=[OUT])["ok"])
            path = Path(track.filepath)
            self.assertIsNotNone(self.on_air(track)[0])
            path.write_bytes((self.folder / "lyrics3v2.mp3").read_bytes())         # range-verified audio, too, but another
            self.assertIsNone(self.on_air(track)[0])
            self.post(track)
            self.run_worker()
            self.assertIsNone(self.on_air(track)[0])

    def test_taking_it_over_while_nothing_identifies_the_audio_does_not_put_it_on_air(self):
        """Without the range revision such a lock would count as an operator's decision for unknown audio."""
        for value in (False, True):
            track = self.analyzed(self.quiet_end(f"{value}.mp3"))
            os.utime(track.filepath, ns=(1, 1))                                # e.g. a tag edit
            self.assertIsNone(waveform_cache.measured_audio_revision(track))
            if value:
                result = cue_markers.operator_edit(track.pk, expected_revision=track.cue_marker_revision, user=self.user,
                                                   values={OUT: track.cue_out_seconds})
            else:
                result = cue_markers.operator_edit(track.pk, expected_revision=track.cue_marker_revision, user=self.user,
                                                   approve=[OUT])
            self.assertEqual(result.approved, [OUT])
            entry = Track.objects.get(pk=track.pk).cue_marker_state[OUT]
            self.assertTrue(entry["protection"] == "locked" and entry["audio_revision"].startswith("range:"))
            self.assertIsNone(self.on_air(track)[0])

    def test_an_operators_earlier_cue_out_keeps_its_behavior(self):
        """Locked before the audio was ever identified: in use on air under r0181, and still. An approval ties it to the audio."""
        track = self.quiet_end()
        cue_markers.operator_edit(track.pk, expected_revision=track.cue_marker_revision, user=self.user, values={OUT: 6.5})
        self.assertEqual(self.on_air(track)[0], 6.5)
        row = self.analyzed(track)
        entry = row.cue_marker_state[OUT]
        self.assertEqual((row.cue_out_seconds, self.on_air(track)[0], entry["audio_revision"]), (6.5, 6.5, None))
        self.cues(track, approve=[OUT])
        self.assertTrue(Track.objects.get(pk=track.pk).cue_marker_state[OUT]["audio_revision"].startswith("range:"))
        self.assertEqual(self.on_air(track)[0], 6.5)
        revision = Track.objects.get(pk=track.pk).cue_marker_revision          # a new value is a new decision
        cue_markers.operator_edit(track.pk, expected_revision=revision, user=self.user, values={OUT: 7.0},
                                  audio_revision=waveform_cache.measured_audio_revision(row))
        self.assertEqual(self.on_air(track)[0], 7.0)

    def test_play_to_the_end_still_means_that(self):
        track = self.quiet_end()
        cue_markers.operator_edit(track.pk, expected_revision=track.cue_marker_revision, user=self.user, approve=[OUT])
        row = self.analyzed(track)
        self.assertIsNone(row.cue_out_seconds)
        self.assertEqual(self.page(track)["cue_marker_review"][OUT]["display"], "plays_to_end")


class StrictConsumerTests(_Station):
    """Consumers that must go on treating such a Track as one without a verified file."""

    def test_backup_restore_and_reconciliation(self):
        track = self.refused()
        self.post(track)
        self.run_worker()
        data = self.cache(track).read_bytes()
        backup = self.scratch / "backup.json"
        backup.write_bytes(data)
        self.cache(track).unlink()
        waveform_cache.restore_file(track.pk, backup, self.waves)
        self.assertEqual((self.cache(track).read_bytes(), self.verdict(track).trusted, self.verdict(track).measurable),
                         (data, False, True))
        copy_to = self.scratch / "other"
        copy_to.mkdir()
        waveform_cache.install_file(track.pk, backup, copy_to)
        self.assertEqual((copy_to / f"{track.pk}.json").read_bytes(), data)
        identity = json.loads(data)["audio_identity"]
        strict = {**identity, "algorithm": audio_identity.ALGORITHM}
        self.assertIsNone(audio_identity.revision(identity))
        self.assertFalse(audio_identity.same_audio(identity, strict) or audio_identity.same_audio(identity, identity))

    def test_markers_are_not_carried_to_equivalent_media_as_proven(self):
        source = self.refused()
        self.post(source)
        self.run_worker()
        target = self.refused("base.mp3", "target.mp3")
        identity = json.loads(self.cache(source).read_bytes())["audio_identity"]
        result = cue_markers.copy_for_equivalent_media(
            source.pk, target.pk, (NEXT,), source_identity=identity, target_identity=audio_identity.compute(target.filepath))
        self.assertFalse(result.ok)

    def test_a_delivery_over_such_a_track_is_verified_as_a_file(self):
        """The publisher does not take the earlier range cache for the identity of the file it replaces."""
        track = self.refused()
        self.post(track)
        self.run_worker()
        prepared = media_publication._decode(self.folder / "base.mp3", Path(track.filepath), SETTINGS, "d4p")
        self.assertEqual(prepared.identity["algorithm"], audio_identity.ALGORITHM)
        self.assertNotIn("Verdict.measurable", Path(media_publication.__file__).read_text())

    def test_nobody_else_uses_the_new_capability(self):
        root = Path(analyze_tracks.__file__).resolve().parents[3]
        users = set()
        for folder in ("library", "active_messages", "aircheck", "isadoraair", "road_conditions", "spoken", "webrequests",
                       "weather_ingest", "monitoring", "production"):
            for path in (root / folder).rglob("*.py"):
                text = path.read_text(encoding="utf-8")
                if "tests" not in path.parts and any(word in text for word in (
                        ".measurable", ".range_verified", "measured_revision", "measured_audio_revision", "RANGE_ALGORITHM",
                        "range_fallback", "is_range_revision", ".incomplete_end", "CUT_ALGORITHM")):
                    users.add(str(path.relative_to(root)))
        self.assertEqual(users, {f"library/services/{name}.py" for name in (
            "analysis_jobs", "analysis_worker", "audio_identity", "cue_markers", "hidden_track_detection",
            "integrity_evidence",                                    # only to show it, and as what it is
            "media_publication", "media_remediation", "media_review", "native_flac",
            "media_import", "waveform_refresh",                      # only to tell whether a file needs a new measurement
            "playout_end", "range_analysis", "tag_edits", "waveform_cache")} | {
            "library/views.py", "library/management/commands/analyze_tracks.py"})
