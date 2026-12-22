"""The shared media integrity service, its staged FLAC repairs and their commands (roadmap 2.29, FLAC-F/H, R10-A).

Generated media only (``media_integrity_fixtures``), in disposable folders.
"""
import json
import os
import shutil
import tempfile
import time
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings

from library.management.commands import check_media_integrity
from library.models import Artist, Category, CategoryKind, Track
from library.services import audio_identity, media_integrity, media_repair, stereo_analysis
from library.services.media_structure import structure
from library.tests import media_integrity_fixtures as fixtures

_METHOD = {"strict_file": "file", "strict_audio_range": "range", "none": "none"}


class Corpus:
    """The fixtures, built once for the module and never changed by a test."""
    folder = cases = None

    @classmethod
    def get(cls):
        if cls.folder is None:
            cls.folder = Path(tempfile.mkdtemp(prefix="media-integrity-"))
            cls.cases = fixtures.build(cls.folder)
        return cls


def tearDownModule():
    if Corpus.folder:
        shutil.rmtree(Corpus.folder)
        Corpus.folder = None


class Base:
    def setUp(self):
        super().setUp()
        self.corpus, self.cases = Corpus.get().folder, Corpus.cases
        self.scratch = Path(tempfile.mkdtemp(prefix="media-integrity-test-"))
        self.addCleanup(shutil.rmtree, self.scratch)

    def copy(self, name, target=None):
        path = self.scratch / (target or name)
        path.write_bytes((self.corpus / name).read_bytes())
        return path

    def stub(self, **programs):
        """Put shell scripts in front of the real tools."""
        folder = self.scratch / "bin"
        folder.mkdir(exist_ok=True)
        for name, body in programs.items():
            (folder / name).write_text(f"#!/bin/sh\n{body}\n")
            (folder / name).chmod(0o755)
        return mock.patch.dict(os.environ, PATH=f"{folder}:{os.environ['PATH']}")


class CorpusTests(Base, SimpleTestCase):
    def test_every_fixture_has_its_known_condition(self):
        whole = {suffix: audio_identity.compute(self.corpus / name) for suffix, name in (
            (".mp3", "base.mp3"), (".flac", "clean.flac"))}
        changed = ("control", "NOT DETECTABLE", "missing", "removed", "wrong extension")
        for name, (expected, codes, truth) in self.cases.items():
            with self.subTest(name, truth=truth):
                path = self.corpus / name
                before = audio_identity.stat_source(path)
                report = media_integrity.inspect(path)
                self.assertEqual(report.status, media_integrity.INSPECTED, report.reason)
                self.assertEqual(f"{report.completeness}/{_METHOD[report.method]}", expected, report.findings)
                self.assertLessEqual(set(codes), report.codes)
                self.assertEqual(before, audio_identity.stat_source(path))
                json.dumps(report.as_dict())
                if report.kind == "mpeg":       # every byte is audio or in exactly one region
                    audio = report.facts["frames_end"] - report.facts["first_frame"]
                    self.assertEqual(audio + sum(r["bytes"] for r in report.regions), before["size"])
                if report.method == media_integrity.STRICT_RANGE:
                    self.assertFalse(report.codes & (media_integrity.AUDIO_FINDINGS | media_integrity.DOUBTS))
                    if not any(word in truth for word in changed):
                        self.assertTrue(audio_identity.same_audio(report.identity, whole[path.suffix]))
                if report.method == media_integrity.NO_METHOD:
                    self.assertIsNone(report.identity)

    def test_the_strict_identity_is_reported_unchanged(self):
        for name in self.cases:
            with self.subTest(name):
                identity, _reason = audio_identity.compute_or_none(self.corpus / name)
                report = media_integrity.inspect(self.corpus / name)
                self.assertEqual(report.strict["verified"], identity is not None)
                if identity:
                    self.assertEqual(report.identity, identity)

    def test_d4p_still_refuses_what_it_refused(self):
        def analyze(name):
            path = self.corpus / name
            return stereo_analysis.analyze(str(path), audio_identity.stat_source(path), 4410, 0.05, 1000)
        self.assertEqual(analyze("base.mp3").identity, audio_identity.compute(self.corpus / "base.mp3"))
        for name in ("lyrics3v2.mp3", "flac-id3-tail.flac", "flac-app-art.flac", "terminal-id3.mp3"):
            with self.subTest(name), self.assertRaises((stereo_analysis.AnalysisFailed, audio_identity.IdentityUnavailable)):
                analyze(name)


class TerminalFrameTests(Base, SimpleTestCase):
    def frame(self, name):
        report = media_integrity.inspect(self.corpus / name)
        return report, report.terminal_frame

    def test_an_isolated_incomplete_last_frame_is_named_but_not_verified(self):
        for name in ("terminal-id3.mp3", "terminal-apev2.mp3", "terminal-lyrics.mp3", "terminal-counted.mp3", "terminal-stub.mp3"):
            with self.subTest(name):
                report, frame = self.frame(name)
                self.assertTrue(frame["isolated"], frame)
                self.assertEqual(frame["blocked_by"], [])
                self.assertTrue(report.range_decodes)
                self.assertEqual(report.completeness, media_integrity.INCOMPLETE)
                self.assertNotEqual(report.method, media_integrity.STRICT_RANGE)
                self.assertIsNone(report.repair["operation"])
                self.assertLess(frame["present_bytes"], frame["expected_bytes"])
                self.assertEqual(frame["samples_per_frame"], 1152)

    def test_anything_else_wrong_is_not_isolated(self):
        for name, reason in (("terminal-and-hole.mp3", "audio_damaged"), ("terminal-and-junk.mp3", "unidentified_bytes"),
                             ("terminal-truncated.mp3", "frames_missing"), ("cut-mid-frame.mp3", "frames_missing"),
                             ("extra-partial-lyrics.mp3", "extra_partial_frame")):
            with self.subTest(name):
                _report, frame = self.frame(name)
                self.assertFalse(frame["isolated"])
                self.assertIn(reason, frame["blocked_by"])

    def test_the_whole_frames_before_it_must_decode(self):
        real = media_integrity._strict

        def refuse_range(source, fds, seconds):
            return (None, "damaged") if source.startswith("subfile") else real(source, fds, seconds)
        with mock.patch.object(media_integrity, "_strict", refuse_range):
            report, frame = self.frame("terminal-id3.mp3")
        self.assertFalse(frame["isolated"])
        self.assertIn("audio_damaged", frame["blocked_by"])

    def test_only_an_incomplete_last_frame_gets_an_assessment(self):
        for name in ("base.mp3", "frames-removed.mp3", "hole.mp3", "flac-cut.flac", "not-audio.mp3"):
            with self.subTest(name):
                self.assertIsNone(self.frame(name)[1])


class OperationalTests(Base, SimpleTestCase):
    def unanswered(self, report, status):
        self.assertEqual(report.status, status, report.reason)
        self.assertEqual((report.completeness, report.method, report.findings, report.identity), ("", "none", [], None))

    def test_a_file_that_cannot_be_opened(self):
        link = self.scratch / "link.mp3"
        link.symlink_to(self.corpus / "base.mp3")
        for path in (self.scratch / "missing.mp3", link, self.scratch):
            with self.subTest(path):
                self.unanswered(media_integrity.inspect(path), media_integrity.OPERATIONAL_FAILURE)

    def test_a_source_replaced_during_the_inspection(self):
        path, other = self.copy("lyrics3v2.mp3"), self.copy("hole.mp3")
        real = media_integrity._strict

        def replace(*args):
            if other.exists():
                os.replace(other, path)
            return real(*args)
        with mock.patch.object(media_integrity, "_strict", replace):
            self.unanswered(media_integrity.inspect(path), media_integrity.SOURCE_CHANGED)

    def test_a_decoder_that_hangs_is_stopped_and_gives_no_verdict(self):
        began = time.monotonic()
        for tool in ("ffmpeg", "ffprobe", "flac"):
            with self.subTest(tool), self.stub(**{tool: "exec sleep 30"}):
                self.unanswered(media_integrity.inspect(self.corpus / "clean.flac", timeout=1.5), media_integrity.TIME_LIMIT)
                (self.scratch / "bin" / tool).unlink()
        self.assertLess(time.monotonic() - began, 15)

    def test_a_decoder_that_is_killed_or_missing_is_not_damaged_audio(self):
        with self.stub(ffmpeg="kill -9 $$"):
            self.unanswered(media_integrity.inspect(self.corpus / "base.mp3"), media_integrity.OPERATIONAL_FAILURE)
        with mock.patch.dict(os.environ, PATH=str(self.scratch)):
            self.unanswered(media_integrity.inspect(self.corpus / "base.mp3"), media_integrity.OPERATIONAL_FAILURE)

    def test_a_fault_in_the_inspection_is_not_an_answer_about_the_file(self):
        with mock.patch.object(media_integrity, "structure", side_effect=IndexError("index out of range")):
            self.unanswered(media_integrity.inspect(self.corpus / "base.mp3"), media_integrity.OPERATIONAL_FAILURE)

    def test_reading_the_structure_obeys_the_deadline(self):
        with open(self.corpus / "base.mp3", "rb") as handle, self.assertRaises(TimeoutError):
            structure(handle.fileno(), time.monotonic() - 1)


class StagedRepairTests(Base, SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.scratch / "stages"

    def stage(self, name, operation, path=None, **options):
        path = path or self.corpus / name
        before = path.read_bytes() if path.exists() else None
        evidence = media_repair.stage(path, self.root, operation, **options)
        self.assertEqual(path.read_bytes() if path.exists() else None, before)
        json.dumps(evidence)
        return evidence

    def refused(self, evidence, words):
        self.assertEqual(evidence["result"], media_repair.REFUSED)
        self.assertIn(words, evidence["reason"])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()) if self.root.exists() else [], [])

    def test_unwrap_gives_back_the_native_file(self):
        for name in ("flac-id3-both.flac", "flac-id3-lead.flac", "flac-id3-tail.flac"):
            with self.subTest(name):
                evidence = self.stage(name, media_repair.UNWRAP_FLAC, accept_metadata_loss=True)
                self.assertEqual(evidence["result"], media_repair.STAGED, evidence)
                self.assertEqual(evidence["proofs"], dict.fromkeys(media_repair.PROOFS, True))
                staged = Path(evidence["staged"])
                self.assertEqual(staged.read_bytes(), (self.corpus / "clean.flac").read_bytes())
                self.assertEqual(json.loads((staged.parent / "evidence.json").read_text())["result"], media_repair.STAGED)
                original, kept = (self.corpus / name).read_bytes(), (staged.parent / "foreign-metadata.bin").read_bytes()
                self.assertEqual(len(kept) + len(staged.read_bytes()), len(original))
                self.assertTrue(original.startswith(kept[:20]) or original.endswith(kept[-20:]))
                self.assertEqual(staged.parent.stat().st_mode & 0o777, 0o700)

    def test_unwrap_without_a_recorded_md5(self):
        evidence = self.stage("flac-id3-no-md5.flac", media_repair.UNWRAP_FLAC, accept_metadata_loss=True)
        self.assertEqual((evidence["result"], evidence["md5_recorded"]), (media_repair.STAGED, False))

    def test_foreign_values_need_an_operators_decision(self):
        evidence = self.stage("flac-id3-both.flac", media_repair.UNWRAP_FLAC)
        self.refused(evidence, "operator must decide")
        self.assertEqual(evidence["foreign"]["unique"]["ID3v2:title"], "Fixture")

    def test_the_same_values_need_none_and_a_conflict_does(self):
        native = self.scratch / "tagged.flac"
        fixtures.with_pictures(self.corpus / "clean.flac", native)
        for title, result in ((b"Native title", media_repair.STAGED), (b"Another", media_repair.REFUSED)):
            wrapped = self.scratch / f"wrapped-{result}.flac"
            wrapped.write_bytes(fixtures.id3v2([(b"TIT2", b"\0" + title), (b"TLEN", b"\x00999")]) + native.read_bytes())
            evidence = self.stage(None, media_repair.UNWRAP_FLAC, wrapped)
            self.assertEqual(evidence["result"], result, evidence)
            self.assertNotIn("TLEN", json.dumps(evidence["foreign"]))
        self.assertEqual(evidence["foreign"]["conflicting"]["ID3v2:title"], {"foreign": "Another", "native": ["Native title"]})

    def test_artwork_becomes_a_png_and_nothing_else_changes(self):
        from mutagen.flac import FLAC
        evidence = self.stage("flac-app-art.flac", media_repair.REPLACE_ARTWORK)
        self.assertEqual(evidence["result"], media_repair.STAGED, evidence)
        old, new = FLAC(self.corpus / "flac-app-art.flac"), FLAC(evidence["staged"])
        self.assertEqual(dict(old.tags), dict(new.tags))
        self.assertEqual([(p.type, p.desc) for p in old.pictures], [(p.type, p.desc) for p in new.pictures])
        self.assertEqual(new.pictures[0].mime, "image/png")
        self.assertEqual(old.pictures[1].data, new.pictures[1].data)
        self.assertTrue(media_integrity.inspect(evidence["staged"]).strict["verified"])

    def test_what_is_refused(self):
        unwrap, artwork = media_repair.UNWRAP_FLAC, media_repair.REPLACE_ARTWORK
        for name, operation, words in (
                ("flac-cut-art.flac", artwork, "does not apply"), ("flac-noise-art.flac", artwork, "does not apply"),
                ("flac-good-art.flac", artwork, "does not apply"), ("clean.flac", unwrap, "does not apply"),
                ("lyrics3v2.mp3", unwrap, "does not apply"), ("terminal-id3.mp3", unwrap, "does not apply"),
                ("flac-damaged-wrapped.flac", unwrap, "flac_integrity_failed"),
                ("flac-wrong-md5-wrapped.flac", unwrap, "flac_integrity_failed"),
                ("flac-id3-bad-frame.flac", unwrap, "malformed_metadata_bounded"),
                ("missing.flac", unwrap, "cannot be opened"), ("clean.flac", "promote", "unknown operation")):
            with self.subTest(name, operation=operation):
                self.refused(self.stage(name, operation, accept_metadata_loss=True), words)

    def test_wrapped_and_malformed_artwork_together_are_refused(self):
        both = self.scratch / "both.flac"
        both.write_bytes(fixtures.id3v2([(b"TIT2", b"\0x")]) + (self.corpus / "flac-app-art.flac").read_bytes())
        self.refused(self.stage(None, media_repair.UNWRAP_FLAC, both, accept_metadata_loss=True), "artwork_defect_readable")

    def test_an_existing_stage_is_never_touched(self):
        first = self.stage("flac-id3-both.flac", media_repair.UNWRAP_FLAC, accept_metadata_loss=True)
        folder = Path(first["staged"]).parent
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
        second = self.stage("flac-id3-both.flac", media_repair.UNWRAP_FLAC, accept_metadata_loss=True)
        self.assertIn("exists already", second["reason"])
        self.assertEqual(before, {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()})

    def test_a_failure_leaves_nothing_behind(self):
        real = media_repair._write

        def spoil(path, chunks):
            real(path, chunks)
            if path.suffix == ".flac":
                data = bytearray(path.read_bytes())
                data[-500] ^= 1
                path.write_bytes(data)

        def full(path, chunks):
            raise OSError(28, "No space left on device")

        def interrupt(path, chunks):
            raise KeyboardInterrupt
        run = {"operation": media_repair.UNWRAP_FLAC, "accept_metadata_loss": True}
        with mock.patch.object(media_repair, "_write", spoil):
            evidence = self.stage("flac-id3-both.flac", **run)
            self.refused(evidence, "not proven")
            self.assertFalse(evidence["proofs"]["payload_identical"])
        with mock.patch.object(media_repair, "_write", full):
            self.refused(self.stage("flac-id3-both.flac", **run), "No space left")
        with mock.patch.object(media_repair, "RESERVE_BYTES", 1 << 60):
            self.refused(self.stage("flac-id3-both.flac", **run), "scratch space")
        with mock.patch.object(media_repair, "_write", interrupt), self.assertRaises(KeyboardInterrupt):
            self.stage("flac-id3-both.flac", **run)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_a_source_that_changes_during_staging(self):
        path = self.copy("flac-id3-both.flac")
        real = media_repair._write

        def touch(target, chunks):
            real(target, chunks)
            os.utime(path, (1, 1))
        with mock.patch.object(media_repair, "_write", touch):
            self.refused(self.stage(None, media_repair.UNWRAP_FLAC, path, accept_metadata_loss=True), "original_unchanged")

    def test_the_staging_folder_must_be_private_and_outside_station_media(self):
        library = self.scratch / "library"
        (library / "inside").mkdir(parents=True)
        (self.scratch / "way-in").symlink_to(library / "inside")
        shared = self.scratch / "shared"
        shared.mkdir()
        shared.chmod(0o755)
        with override_settings(LIBRARY_ROOT=str(library)):
            for folder, words in ((library / "inside", "outside LIBRARY_ROOT"), (self.scratch / "way-in", "outside LIBRARY_ROOT"),
                                  (shared, "closed to all others"), ("relative", "absolute")):
                with self.subTest(folder):
                    evidence = media_repair.stage(self.corpus / "flac-id3-both.flac", folder, media_repair.UNWRAP_FLAC,
                                                  accept_metadata_loss=True)
                    self.assertIn(words, evidence["reason"])
        self.assertEqual(list((library / "inside").iterdir()), [])


class CommandTests(Base, TestCase):
    def setUp(self):
        super().setUp()
        self.category = Category.objects.create(code="IntegrityFixture", name="Integrity fixture",
                                                kind=CategoryKind.objects.create(code="integrity", name="Integrity"))
        artist = Artist.get_or_create_ci("Fixture Artist")[0]
        self.waveforms = self.scratch / "waveforms"
        self.waveforms.mkdir()
        self.tracks = []
        for name in ("lyrics3v2.mp3", "terminal-id3.mp3", "base.mp3", "flac-id3-both.flac"):
            path = self.copy(name)
            self.tracks.append(Track.objects.create(filepath=str(path), filename=name, title=name, artist=artist, ready2air=True,
                                                    category=self.category, duration_seconds=8, related_artists=""))
            (self.waveforms / f"{self.tracks[-1].id}.json").write_text("{}")
        patcher = mock.patch.object(check_media_integrity, "lower_priority")
        self.lowered = patcher.start()
        self.addCleanup(patcher.stop)

    def run_command(self, *args, name="check_media_integrity"):
        out = StringIO()
        call_command(name, *map(str, args), stdout=out)
        return out.getvalue()

    def json_lines(self, *args):
        rows = [json.loads(line) for line in self.run_command(*args, "--json").splitlines()]
        return [row["file"] for row in rows[:-1]], rows[-1]["summary"]

    def state(self):
        files = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in self.scratch.rglob("*") if p.is_file()}
        return files, list(Track.objects.order_by("id").values()), list(Category.objects.order_by("id").values())

    def test_inspection_changes_nothing(self):
        before = self.state()
        with override_settings(WAVEFORMS_DIR=str(self.waveforms)):
            for args in (("--track", self.tracks[0].id), ("--file", self.tracks[1].filepath),
                         ("--category", self.category.code, "--pause", 0)):
                self.run_command(*args)
                self.run_command(*args, "--json")
        self.assertEqual(before, self.state())

    def test_one_track_reads_only_its_row(self):
        with self.assertNumQueries(1):
            files, summary = self.json_lines("--track", self.tracks[0].id)
        self.assertEqual((files[0]["track"], files[0]["method"], summary["inspected"]),
                         (self.tracks[0].id, "strict_audio_range", 1))
        self.lowered.assert_not_called()

    def test_readable_output(self):
        text = self.run_command("--category", self.category.code, "--pause", 0)
        for words in ("passes the same strict decoder", "INCOMPLETE OR DAMAGED", "the only defect found",
                      "staged repair unwrap_flac: eligible", "4 of 4 file(s) inspected", "Nothing was changed"):
            self.assertIn(words, text)
        self.lowered.assert_called_once()

    def test_a_category_run_is_limited_and_can_go_on(self):
        files, summary = self.json_lines("--category", self.category.code, "--limit", 3, "--pause", 0)
        self.assertEqual([f["track"] for f in files], [t.id for t in self.tracks[:3]])
        files, summary = self.json_lines("--category", self.category.code, "--after-track", summary["last_track"], "--pause", 0)
        self.assertEqual([f["track"] for f in files], [self.tracks[3].id])
        self.assertFalse(summary["stopped_early"])

    def test_the_time_limit_stops_the_run_and_keeps_what_was_done(self):
        calls = self.scratch / "calls"
        real = shutil.which("ffmpeg")
        slow = (f'case "$*" in *-version*) exec {real} "$@";; esac\necho x >> {calls}\n'
                f'[ $(wc -l < {calls}) -gt 2 ] && exec sleep 30\nexec {real} "$@"')
        began = time.monotonic()
        with self.stub(ffmpeg=slow):
            files, summary = self.json_lines("--category", self.category.code, "--minutes", 0.05, "--pause", 0)
        self.assertLess(time.monotonic() - began, 10)
        self.assertEqual((len(files), summary["inspected"], summary["stopped_early"], summary["last_track"]),
                         (1, 1, True, self.tracks[0].id))

    def test_a_file_with_an_incomplete_trailing_header_does_not_end_the_run(self):
        for track, tail in zip(self.tracks, (b"ID3", b"ID3\x04\0")):
            Path(track.filepath).write_bytes((self.corpus / "base.mp3").read_bytes() + tail)
        files, summary = self.json_lines("--category", self.category.code, "--pause", 0)
        self.assertEqual((summary["inspected"], summary["stopped_early"]), (4, False))
        for row in files[:2]:
            self.assertEqual((row["status"], row["completeness"]), ("inspected", "unproven"))
            self.assertNotEqual(row["method"], "strict_audio_range")

    def test_a_fault_on_one_file_does_not_end_the_run(self):
        real = media_integrity.structure

        def fault(fd, deadline=None):
            if os.fstat(fd).st_ino == os.stat(self.tracks[0].filepath).st_ino:
                raise IndexError("index out of range")
            return real(fd, deadline)
        with mock.patch.object(media_integrity, "structure", fault):
            files, summary = self.json_lines("--category", self.category.code, "--pause", 0)
        self.assertEqual([f["status"] for f in files], ["operational_failure"] + ["inspected"] * 3)
        self.assertEqual(summary["inspected"], 4)

    def test_a_slow_file_does_not_end_the_run(self):
        with self.stub(ffmpeg="exec sleep 30"):
            files, summary = self.json_lines("--category", self.category.code, "--limit", 2, "--per-file", 0.5, "--pause", 0)
        self.assertEqual([f["status"] for f in files], ["time_limit"] * 2)
        self.assertFalse(summary["stopped_early"])

    def test_what_is_not_accepted(self):
        for args in ((), ("--category", "NoSuch"), ("--track", 0), ("--file", "relative.mp3"),
                     ("--category", self.category.code, "--limit", 0), ("--category", self.category.code, "--limit", 501),
                     ("--category", self.category.code, "--minutes", 121), ("--track", self.tracks[0].id, "--file", "/x.mp3")):
            with self.subTest(args), self.assertRaises(CommandError):
                self.run_command(*args)

    def test_low_priority_is_cpu_and_disk(self):
        mock.patch.stopall()
        with mock.patch.object(os, "nice") as nice, mock.patch.object(check_media_integrity.subprocess, "run") as run:
            check_media_integrity.lower_priority()
        nice.assert_called_once_with(19)
        self.assertEqual(run.call_args.args[0], ["/usr/bin/ionice", "-c", "3", "-p", str(os.getpid())])

    def test_staging_from_the_command(self):
        track, root = self.tracks[3], self.scratch / "stages"
        args = ("--track", track.id, "--operation", "unwrap_flac", "--staging-dir", root)
        before = Path(track.filepath).read_bytes(), Track.objects.filter(id=track.id).values().get()
        with self.assertRaisesMessage(CommandError, "operator must decide"):
            self.run_command(*args, name="stage_flac_repair")
        text = self.run_command(*args, "--accept-metadata-loss", name="stage_flac_repair")
        self.assertIn("proven: payload_identical", text)
        self.assertIn("This copy is not installed", text)
        self.assertEqual(before, (Path(track.filepath).read_bytes(), Track.objects.filter(id=track.id).values().get()))
