"""r0199: one reading of the ISRC for every import path, and no silent attribution (docs/ISRC.md). Real files of each format."""
import json
import shutil
import subprocess
import tempfile
import threading
import time
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import mutagen
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.db import OperationalError, connection, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from mutagen.id3 import TSRC
from mutagen.mp4 import MP4FreeForm

from library.management.commands import cd_rip_run
from library.management.commands.sync_track_file import AnalysisFailed, sync_track_file
from library.models import (Artist, Category, CategoryKind, CDRipJob, PlayEvent, Track, TrackAnalysisJob)
from library.services import audio_identity, isrc, library_audit, media_remediation, royalty_reports
from library.tests.test_media_workflow_corrections import idle_engine
from library.tests.test_upload_history import _History
from monitoring.models import SystemEvent

ONE, TWO = "USRC17607839", "GBAYE6800011"
ATOM = "----:com.apple.iTunes:ISRC"


def make(path, *tags, tone=440, seconds=1):
    """A short real file. ``tags``: ISRC values, as this format carries them."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine={tone}:duration={seconds}",
                    "-metadata", f"title={path.stem}", "-metadata", "artist=Somebody", str(path)], check=True, timeout=60)
    return tag(path, *tags)


def tag(path, *values, key=None):
    audio = mutagen.File(str(path))
    if audio.tags is None:
        audio.add_tags()
    if path.suffix in (".mp3", ".wav", ".aiff"):
        audio.tags.delall("TSRC")
        if values:
            audio.tags.add(TSRC(encoding=3, text=list(values)))
    elif path.suffix == ".m4a":
        for name in [n for n in audio.tags if n == "xid " or "isrc" in n.lower()]:
            del audio.tags[name]
        xid = [v for v in values if v.count(":") == 2]
        atoms = [MP4FreeForm(v.encode()) for v in values if v not in xid]
        if xid:
            audio.tags["xid "] = xid
        if atoms:
            audio.tags[key or ATOM] = atoms
    else:
        audio.pop("isrc", None)
        if values:
            audio["isrc"] = list(values)
    audio.save()
    return path


class Codes(SimpleTestCase):
    def test_only_a_whole_code_is_one(self):
        for given, code in ((ONE, ONE), ("us-rc1-76-07839", ONE), (" USRC1 7607839\n", ONE), ("USRC17607839\x00", ONE), ("QZ9A91812345",) * 2,
                            ("", ""), (None, ""), ("USRC1760783", ""), ("USRC176078390", ""), ("USEE10170188\n55B", ""),
                            ("1SRC17607839", ""), ("USRC1760783٩", ""), ("000000000000", ""), (f"{ONE}/{TWO}", "")):
            with self.subTest(given=given):
                self.assertEqual(isrc.normalize(given), code)

    def test_a_long_value_is_judged_whole_and_only_shown_short(self):
        for text in (ONE + " " * 90 + "and more", ONE + "-" * 70 + TWO, "x" * 500):
            with self.subTest(text=text):
                found = isrc.of(SimpleNamespace(tags={"ISRC": [text]}))
                self.assertEqual((found.status, found.code), (isrc.INVALID, ""))
                self.assertLessEqual(max(map(len, found.seen)), 80)
        # Equal when cut, different as a whole.
        self.assertEqual(isrc.of(SimpleNamespace(tags={"ISRC": [ONE, ONE + " " * 90 + "x"]})).status, isrc.AMBIGUOUS)

    def test_what_a_track_takes(self):
        same, other, unknown = isrc.SAME, isrc.OTHER, isrc.UNKNOWN
        for current, incoming, audio, result, told in (
                ("", ONE, same, ONE, ""), (ONE, "", same, ONE, ""), (ONE, ONE, other, ONE, ""), ("us-rc1-76-07839", ONE, same, "us-rc1-76-07839", ""),
                (ONE, TWO, same, ONE, "kept"), (ONE, TWO, other, TWO, "replaced"), (ONE, "", other, "", "removed"), ("", "", other, "", ""),
                (ONE, TWO, unknown, ONE, f"was kept, the file says {TWO}"), (ONE, "", unknown, ONE, "nothing on record"),
                (ONE, ONE, unknown, ONE, ""), ("", ONE, unknown, ONE, "")):
            with self.subTest(current=current, incoming=incoming, audio=audio):
                code, said = isrc.decide(current, incoming, audio)
                self.assertEqual(code, result)
                self.assertIn(told, said)
                self.assertEqual(bool(said), bool(told))


class Files(SimpleTestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def check(self, path, status, code=""):
        found = isrc.read(path)
        self.assertEqual((found.status, found.code), (status, code), found)

    def test_every_format_that_carries_one(self):
        for suffix in ("mp3", "flac", "ogg", "m4a", "wav", "aiff"):
            with self.subTest(suffix=suffix):
                path = make(self.dir / f"a.{suffix}")
                self.check(path, isrc.NONE)
                self.check(tag(path, "us-rc1-76-07839"), isrc.VALID, ONE)
                self.check(tag(path, ONE, "US-RC1-76-07839"), isrc.VALID, ONE)
                self.check(tag(path, ONE, TWO), isrc.AMBIGUOUS)
                self.check(tag(path, ONE, "junk"), isrc.AMBIGUOUS)
                self.check(tag(path, "junk"), isrc.INVALID)

    def test_apple_xid_only_where_it_names_an_isrc(self):
        path = make(self.dir / "a.m4a")
        for values, status, code in (((f"Vendor:isrc:{ONE}",), isrc.VALID, ONE), ((f"Vendor:ISRC:{ONE.lower()}",), isrc.VALID, ONE),
                                     ((f"Vendor:isrc:{ONE}", ONE), isrc.VALID, ONE), ((f"Vendor:isrc:{ONE}", TWO), isrc.AMBIGUOUS, ""),
                                     ((f"Vendor:upc:{ONE}",), isrc.NONE, ""), (("Vendor:vendor_id:123456789012",), isrc.NONE, ""),
                                     (("Vendor:isrc:12345",), isrc.INVALID, ""), ((f"Vendor:upc:1", ONE), isrc.VALID, ONE)):
            with self.subTest(values=values):
                self.check(tag(path, *values), status, code)
        audio = mutagen.File(str(tag(path)))
        for text in (ONE, f":isrc:{ONE}", f"a:b:isrc:{ONE}", f"Vendor:isrc:{ONE}:x"):
            audio.tags["xid "] = [text]
            audio.save()
            with self.subTest(xid=text):
                self.check(path, isrc.NONE)
        self.check(tag(path, ONE, key="----:org.example:isrc"), isrc.VALID, ONE)

    def test_files_that_are_not_read(self):
        (self.dir / "broken.mp3").write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x20" + b"\x00" * 64)
        (self.dir / "text.xyz").write_text("nothing")
        self.assertIn(isrc.read(self.dir / "broken.mp3").status, (isrc.UNREADABLE, isrc.UNSUPPORTED))
        self.check(self.dir / "text.xyz", isrc.UNSUPPORTED)
        self.check(self.dir / "missing.flac", isrc.UNREADABLE)


class _Library(TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.dir / "music"
        waveforms = self.dir / "waveforms"
        waveforms.mkdir()
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.root), WAVEFORMS_DIR=str(waveforms)))
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category, _ = Category.objects.get_or_create(code="ROCK", defaults={"name": "Rock", "kind": kind})
        self.path = self.root / "ROCK" / "song.flac"

    def events(self, action):
        return [e.detail for e in SystemEvent.objects.filter(category="library").order_by("pk") if e.detail.get("action") == action]

    def put(self, path, *tags, **audio):
        """Another file under the same name."""
        shutil.move(make(self.dir / "new" / path.name, *tags, **audio), path)


class Importing(_Library):
    def run_import(self):
        out, err = StringIO(), StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("import_songs", str(self.root), stdout=out, stderr=err)
        return err.getvalue()

    def track(self):
        return Track.objects.get(filepath=str(self.path))

    def test_m4a_and_flac(self):
        make(self.path, ONE)
        make(self.root / "ROCK" / "apple.m4a", f"Vendor:isrc:{TWO}")
        make(self.root / "ROCK" / "both.mp3", ONE, TWO)
        self.run_import()
        self.assertEqual(dict(Track.objects.values_list("filename", "isrc")), {"song.flac": ONE, "apple.m4a": TWO, "both.mp3": ""})

    def test_the_same_audio_keeps_the_track_s_code(self):
        make(self.path)
        self.run_import()
        Track.objects.update(isrc=ONE)
        self.assertNotIn("ISRC", self.run_import())
        self.assertEqual(self.track().isrc, ONE)
        tag(self.path, TWO)
        self.assertIn(f"the file says ISRC {TWO}, the Track has {ONE}; the Track's was kept", self.run_import())
        self.assertEqual(self.track().isrc, ONE)
        self.assertEqual([e["isrc"] for e in self.events("import_songs.isrc")], [{"before": ONE, "after": ONE}])

    def test_other_audio_does_not_keep_the_code_of_the_earlier_recording(self):
        for tags, expected, said in (((), "", "removed"), ((TWO,), TWO, f"replaced by the file's {TWO}")):
            with self.subTest(tags=tags):
                make(self.path, ONE)
                self.run_import()
                Track.objects.update(isrc=ONE)
                self.put(self.path, *tags, tone=700, seconds=2)
                self.assertIn(said, self.run_import())
                self.assertEqual(self.track().isrc, expected)
                self.assertEqual(self.events("import_songs.isrc")[-1]["isrc"], {"before": ONE, "after": expected})
                Track.objects.update(isrc="DEA123456789")          # the operator names the new recording
                self.run_import()
                self.assertEqual(self.track().isrc, "DEA123456789")
                Track.objects.all().delete()


    def test_an_import_without_evidence_keeps_the_code(self):
        """Another length is reason enough to take a Track off the air, and no proof for its ISRC."""
        for tags in ((), (TWO,)):
            with self.subTest(tags=tags):
                make(self.path, ONE)
                self.run_import()
                Path(self.track().waveform_path).unlink()
                self.put(self.path, *tags, tone=700, seconds=4)
                self.assertIn("nothing on record proves", self.run_import())
                self.assertEqual(self.track().isrc, ONE)
                event = self.events("import_songs.isrc")[-1]
                self.assertEqual((event["outcome"], event["isrc"]), ("uncertain", {"before": ONE, "after": ONE}))
                Track.objects.all().delete()


class Syncing(_Library):
    def sync(self, **options):
        with self.captureOnCommitCallbacks(execute=True):
            return sync_track_file(str(self.path), **options)[0]

    def test_a_new_file_and_an_empty_code(self):
        make(self.path, ONE)
        self.assertEqual(self.sync().isrc, ONE)
        Track.objects.update(isrc="")
        self.assertEqual(self.sync().isrc, ONE)
        self.assertEqual(Track.objects.get().isrc, ONE)

    def test_the_same_recording_keeps_the_track_s_code(self):
        for leave in (False, True):
            with self.subTest(leave_analysis=leave):
                make(self.path)
                self.sync()
                Track.objects.update(isrc=ONE)
                self.assertEqual(self.sync(leave_analysis=leave).isrc, ONE)      # the very same file
                tag(self.path, TWO)                                               # the same audio under other tags
                before = len(self.events("sync_track_file.isrc"))
                self.assertEqual(self.sync(leave_analysis=leave).isrc, ONE)
                self.assertEqual([e["outcome"] for e in self.events("sync_track_file.isrc")[before:]], ["conflict"])
                Track.objects.all().delete()

    def test_another_recording_does_not(self):
        for leave in (False, True):
            for tags, expected in (((), ""), ((TWO,), TWO)):
                with self.subTest(leave_analysis=leave, tags=tags):
                    make(self.path, ONE)
                    self.sync()
                    self.put(self.path, *tags, tone=700)
                    self.assertEqual(self.sync(leave_analysis=leave).isrc, expected)
                    self.assertEqual(Track.objects.get().isrc, expected)
                    self.assertEqual(self.events("sync_track_file.isrc")[-1]["isrc"], {"before": ONE, "after": expected})
                    Track.objects.all().delete()

    def test_a_file_that_cannot_be_analyzed_proves_nothing(self):
        make(self.path, ONE)
        self.sync()
        self.path.write_bytes(b"fLaC" + bytes(5000))
        with self.assertRaises(AnalysisFailed), self.captureOnCommitCallbacks(execute=True):
            sync_track_file(str(self.path), withdraw=True)
        self.assertEqual(Track.objects.get().isrc, ONE)
        self.uncertain(ONE)

    def uncertain(self, kept, said="nothing on record"):
        event = self.events("sync_track_file.isrc")[-1]
        self.assertEqual((event["outcome"], event["isrc"]), ("uncertain", {"before": kept, "after": kept}))
        self.assertIn(said, event["message"])

    def test_without_evidence_about_the_earlier_audio_the_code_stays(self):
        from library.services import analysis_jobs
        make(self.path, ONE)

        def no_waveform(track):
            Path(Track.objects.get(pk=track.pk).waveform_path).unlink()

        def other_decoder(track):
            waveform = Path(Track.objects.get(pk=track.pk).waveform_path)
            payload = json.loads(waveform.read_text())
            payload["audio_identity"]["decoder"] = "ffmpeg 1"
            waveform.write_text(json.dumps(payload))

        def not_analyzed(track):            # replaced before, and the waveform is still that of the audio before that
            analysis_jobs.note_other_audio(track.pk, "replaced", source=None, revision="a" * 64, was_ready=False, analyze=True)
        for lost in (no_waveform, other_decoder, not_analyzed):
            for leave in (False, True):
                for tags in ((), (TWO,)):
                    with self.subTest(lost=lost.__name__, leave_analysis=leave, tags=tags):
                        make(self.path, ONE)
                        lost(self.sync())
                        self.put(self.path, *tags, tone=700)
                        self.assertEqual(self.sync(leave_analysis=leave).isrc, ONE)
                        self.assertEqual(Track.objects.get().isrc, ONE)
                        self.uncertain(ONE)
                        Track.objects.all().delete()

    def during(self, action, **options):
        """Sync a file with other audio while ``action`` happens between its registration and the end of its analysis."""
        from library.management.commands import sync_track_file as module
        real = module.analyze_one_track

        def analysis(*args, **kw):
            done = real(*args, **kw)
            action()
            return done
        with patch.object(module, "analyze_one_track", analysis):
            return self.sync(**options)

    def test_a_code_removed_during_the_sync_stays_removed(self):
        make(self.path, ONE)
        self.sync()
        self.put(self.path, TWO, tone=700)
        self.during(lambda: Track.objects.update(isrc=""))
        self.assertEqual(Track.objects.get().isrc, "")

    def test_a_newer_delivery_is_not_judged_by_the_older_one(self):
        make(self.path, ONE)
        self.sync()
        self.put(self.path, TWO, tone=700)
        self.during(lambda: self.put(self.path, "DEA123456789", tone=900))
        self.assertEqual(Track.objects.get().isrc, ONE)
        self.uncertain(ONE, "changed again")
        # A Track without a code does not get that of a file which is gone.
        Track.objects.all().delete()
        make(self.path, TWO)
        self.during(lambda: self.put(self.path, tone=900))
        self.assertEqual(Track.objects.get().isrc, "")

    def test_a_track_that_was_moved_or_deleted_meanwhile(self):
        make(self.path, ONE)
        self.sync()
        elsewhere = self.path.with_name("elsewhere.flac")

        def move():
            shutil.move(self.path, elsewhere)
            Track.objects.update(filepath=str(elsewhere), filename=elsewhere.name)
        self.put(self.path, TWO, tone=700)
        self.during(move)
        self.assertEqual(Track.objects.get().isrc, ONE)
        self.uncertain(ONE, "changed again")
        Track.objects.all().delete()
        make(self.path, ONE)
        self.during(lambda: Track.objects.all().delete())
        self.assertFalse(Track.objects.exists())

    def test_the_path_is_locked_while_the_code_is_settled(self):
        """A delivery that has the path keeps the older sync out; the sync itself is done."""
        from library.services import source_paths
        make(self.path, ONE)
        self.sync()
        self.put(self.path, TWO, tone=700)
        real, busy = source_paths.acquire, []

        def acquire(path, *args, **kw):
            if busy:
                raise OperationalError("lock timeout")
            return real(path, *args, **kw)
        with patch.object(source_paths, "acquire", acquire):
            self.during(lambda: busy.append(1))
        self.assertEqual(Track.objects.get().isrc, ONE)
        self.uncertain(ONE, "being delivered or moved")

    def test_a_code_entered_during_the_sync_is_left_alone(self):
        from library.management.commands import sync_track_file as module
        make(self.path, ONE)
        self.sync()
        self.put(self.path, tone=700)
        real = module.analyze_one_track

        def operator(*args, **kw):
            Track.objects.update(isrc="DEA123456789")
            return real(*args, **kw)
        with patch.object(module, "analyze_one_track", operator):
            self.sync()
        self.assertEqual(Track.objects.get().isrc, "DEA123456789")


class SyncingWithRealTransactions(TransactionTestCase):
    setUp, put, events = _Library.setUp, _Library.put, _Library.events

    def sync(self, **options):
        return sync_track_file(str(self.path), **options)[0]

    def test_a_wav_keeps_its_code_through_its_conversion(self):
        self.path = self.path.with_suffix(".wav")
        make(self.path, ONE)
        with idle_engine():
            self.assertEqual(self.sync().isrc, ONE)
        track = Track.objects.get()
        self.assertEqual((track.isrc, Path(track.filepath).suffix), (ONE, ".flac"))

    def test_an_edit_that_is_being_saved_wins(self):
        """The operator's transaction is open when the sync settles the code: the sync waits for it and then sees it."""
        from library.management.commands import sync_track_file as module
        make(self.path, ONE)
        self.sync()
        self.put(self.path, TWO, tone=700)
        editing, real = threading.Event(), module._Isrc.settle

        def operator():
            with transaction.atomic():
                Track.objects.update(isrc="DEA123456789")
                editing.set()
                time.sleep(0.7)
            connection.close()
        thread = threading.Thread(target=operator)

        def settle(*args, **kw):
            thread.start()
            editing.wait(5)
            began = time.monotonic()
            done = real(*args, **kw)
            self.assertGreater(time.monotonic() - began, 0.3)
            return done
        with patch.object(module._Isrc, "settle", settle):
            self.assertEqual(self.sync().isrc, "DEA123456789")
        thread.join()
        self.assertEqual(Track.objects.get().isrc, "DEA123456789")
        self.assertEqual(self.events("sync_track_file.isrc")[-1]["outcome"], "conflict")


class Uploading(_History):
    def test_a_browser_upload(self):
        for suffix, value, expected in (("mp3", ONE, ONE), ("m4a", f"Vendor:isrc:{TWO}", TWO), ("flac", "junk", "")):
            with self.subTest(suffix=suffix):
                body = make(self.dir / f"up.{suffix}", value).read_bytes()
                self.assertEqual(self.imported(f"up.{suffix}", body).isrc, expected)


class OtherPaths(_Library):
    def test_a_cd_rip(self):
        job = CDRipJob.objects.create(device="/dev/none", staging_dir=str(self.dir / "rip"), category=self.category, album_meta={
            "album_title": "Disc", "album_artist": "Somebody", "tracks": [{"position": 1, "title": "Renamed"}, {"position": 2, "title": "Two"}]})

        ripped = [make(self.dir / "disc" / "01. One.flac", ONE), make(self.dir / "disc" / "02. Two.flac")]

        def whipper(args, **_):
            for path in ripped:
                shutil.copy(path, args[args.index("-O") + 1])
            return SimpleNamespace(pid=1, returncode=0, stdout=StringIO(""), wait=lambda: 0)
        with patch.object(cd_rip_run.subprocess, "Popen", whipper):
            call_command("cd_rip_run", str(job.pk), stdout=StringIO())
        job.refresh_from_db()
        self.assertEqual(job.state, "done", job.status_message)
        self.assertEqual(dict(Track.objects.values_list("title", "isrc")), {"Renamed": ONE, "Two": ""})

    def test_the_note_before_a_replacement_is_approved(self):
        track = SimpleNamespace(isrc=ONE)
        self.assertEqual(media_remediation._isrc_note(track, TWO, True), [])
        self.assertEqual(media_remediation._isrc_note(track, ONE, False), [])
        self.assertIn("may be different recordings", media_remediation._isrc_note(track, TWO, None)[0])
        self.assertIn("keeps its ISRC", media_remediation._isrc_note(track, "", False)[0])
        self.assertEqual(media_remediation._isrc_note(SimpleNamespace(isrc=""), TWO, False), [])


class Backfill(_Library):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("library.management.commands.backfill_isrc.lower_priority"))
        artist = Artist.objects.create(name="Somebody")
        self.tracks = {}
        for name, stored, tags in (("fill.flac", "", (ONE,)), ("apple.m4a", "", (f"Vendor:isrc:{TWO}",)), ("same.mp3", "us-rc1-76-07839", (ONE,)),
                                   ("other.flac", ONE, (TWO,)), ("library.flac", ONE, ()), ("none.mp3", "", ()), ("junk.flac", "", ("junk",)),
                                   ("two.mp3", "", (ONE, TWO)), ("gone.flac", "", None)):
            path = self.root / "ROCK" / name
            if tags is not None:
                make(path, *tags)
            self.tracks[name] = Track.objects.create(filepath=str(path), filename=name, title=name, artist=artist, category=self.category, isrc=stored)

    def rows(self):
        return list(Track.objects.order_by("pk").values())

    def run_it(self, *args):
        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("backfill_isrc", "--pause", "0", "--json", *args, stdout=out)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        return {line["track"]: line for line in lines[:-1]}, lines[-1]["summary"]

    def test_the_preview_changes_nothing_and_the_application_only_what_is_empty(self):
        before, files = self.rows(), {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        expected = {"fillable": 2, "matching": 1, "conflict": 1, "only_in_library": 1, "none": 1, "invalid": 1, "ambiguous": 1, "missing": 1}
        with patch.object(audio_identity, "compute_fd", side_effect=AssertionError("audio was decoded")):
            for options in ((), ("--dry-run",)):
                listed, summary = self.run_it(*options)
                self.assertEqual({k: summary[k] for k in expected}, expected)
                self.assertEqual((summary["examined"], summary["applied"], summary["filled"]), (9, False, 0))
                self.assertEqual(self.rows(), before)
            self.assertEqual(listed[self.tracks["other.flac"].pk], {"track": self.tracks["other.flac"].pk, "outcome": "conflict", "library": ONE, "file": TWO})
            listed, summary = self.run_it("--apply")
            self.assertEqual((summary["filled"], summary["conflict"], summary["fillable"]), (2, 1, 0))
            after = self.rows()
            for old, new in zip(before, after):
                code = {"fill.flac": ONE, "apple.m4a": TWO}.get(old["filename"], old["isrc"])
                self.assertEqual(new, {**old, "isrc": code})
            listed, summary = self.run_it("--apply")
            self.assertEqual((summary["filled"], summary["matching"]), (0, 3))
        self.assertEqual(self.rows(), after)
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}, files)
        self.assertEqual(TrackAnalysisJob.objects.count(), 0)
        self.assertEqual([e["counts"]["filled"] for e in self.events("backfill_isrc")], [2])

    def test_it_goes_on_where_it_stopped(self):
        seen, after = [], 0
        while after is not None:
            listed, summary = self.run_it("--limit", "4", "--after-track", str(after))
            seen.append(summary["examined"])
            after = summary["after_track"]
        self.assertEqual(seen, [4, 4, 1])
        self.assertEqual(self.run_it("--missing-only")[1]["examined"], 6)
        self.assertEqual(len(self.run_it("--list", "1")[0]), 1)
        with self.assertRaises(CommandError):
            self.run_it("--apply", "--dry-run")

    def test_what_changes_meanwhile_is_not_written_over(self):
        fill, real = self.tracks["fill.flac"], isrc.read

        def during(action):
            def read(path):
                found = real(path)
                if path == fill.filepath:
                    action()
                return found
            return patch.object(isrc, "read", read)
        for action, left in ((lambda: Track.objects.filter(pk=fill.pk).update(isrc="DEA123456789"), "DEA123456789"),
                             (lambda: tag(Path(fill.filepath), TWO), ""),
                             (lambda: Track.objects.filter(pk=fill.pk).update(filepath="/elsewhere.flac"), "")):
            Track.objects.filter(pk=fill.pk).update(isrc="", filepath=fill.filepath)
            tag(Path(fill.filepath), ONE)
            with during(action):
                listed, summary = self.run_it("--apply")
            self.assertEqual(listed[fill.pk]["outcome"], "changed")
            self.assertEqual(Track.objects.get(pk=fill.pk).isrc, left)
        Track.objects.filter(pk=fill.pk).update(isrc="", filepath=fill.filepath)
        with during(lambda: Track.objects.filter(pk=fill.pk).delete()):
            self.assertEqual(self.run_it("--apply")[0][fill.pk]["outcome"], "changed")

    def test_the_text_for_a_person(self):
        out = StringIO()
        call_command("backfill_isrc", "--pause", "0", stdout=out)
        self.assertIn("2 have no ISRC and could take the file's", out.getvalue())
        self.assertIn("Nothing was changed. --apply", out.getvalue())
        self.assertIn(f"file {TWO}, Library {ONE}", out.getvalue())

    def test_the_royalty_report_counts_the_plays_after_it(self):
        fill, now = self.tracks["fill.flac"], timezone.now()

        def play():                                          # as the engine logs one
            track = Track.objects.get(pk=fill.pk)
            PlayEvent.objects.create(track=track, track_title=track.title, track_artist="Somebody", isrc=track.isrc, category_kind="Music",
                                     started_at=now, duration_played_seconds=200)
        play()
        self.run_it("--apply")
        play()
        day = timezone.localdate(now)
        self.assertEqual(royalty_reports.compute_stats(day, day)["plays_with_isrc"], 1)
        report = royalty_reports.generate_soundexchange_nce(day, day)[0]
        self.assertIn(f"Somebody,fill.flac,{ONE},,,1", report)
