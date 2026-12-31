"""Measures the media workflows (r0196, r0197) on generated audio: full decodes, processor time, wall time, memory, bytes read. Run by hand,
through the validation service: ``manage.py test library.tests.measure_media_workflows`` (it also runs on r0195, which lacks some of the
workflows). ``MEASURE_LONG`` is the length of the long recording in minutes, ``MEASURE_FILES`` the size of the scanned Library."""
import os
import resource
import subprocess
import time
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from library.models import Artist, Track, TrackAnalysisJob
from library.services import guarded_deletion, library_reconciliation as reconciliation, media_remediation, track_deletion
from library.tests.engine_fixtures import fresh_engine
from library.tests.test_media_publication import Fixture

NOTES = hasattr(track_deletion, "run_due")                      # r0197 remembers the file of each deleted Track
DECODERS, REAL = ("ffmpeg", "flac"), subprocess.Popen.__init__


@override_settings(SECURE_SSL_REDIRECT=False)
class MeasureMediaWorkflows(Fixture, TransactionTestCase):
    def setUp(self):
        self.station()
        self.enterContext(patch.object(reconciliation, "FRESH_SECONDS", 0))
        self.enterContext(patch.object(media_remediation, "loaded", return_value=""))
        self.folder = self.lib / "Show"

    def audio(self, name, minutes, *options):
        path = self.folder / name
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        f"anoisesrc=d={minutes * 60}:a=0.3:seed=5:c=pink:r=44100", "-ac", "2", *options, "-metadata", "title=Measured",
                        "-metadata", "artist=Band", str(path)], check=True)
        return path

    def measured(self, what, call):
        """``call`` with every decoder process it starts on more than a header."""
        started = []

        def init(process, args, *a, **k):
            words = [str(w) for w in args] if isinstance(args, (list, tuple)) else [str(args)]
            if any(Path(w).name in DECODERS for w in words) and "-version" not in words and "-decoders" not in words:
                started.append(words)
            return REAL(process, args, *a, **k)

        def read():
            return int(dict(line.split(": ") for line in Path("/proc/self/io").read_text().splitlines())["rchar"])

        def cpu():
            return sum(getattr(resource.getrusage(who), f) for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)
                       for f in ("ru_utime", "ru_stime"))
        before = read(), cpu(), time.perf_counter()
        with patch.object(subprocess.Popen, "__init__", init):
            result = call()
        wall, used, came = time.perf_counter() - before[2], cpu() - before[1], read() - before[0]
        memory = [resource.getrusage(who).ru_maxrss // 1024 for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
        print(f"MEASURED {what}: decoder runs {len(started)}, processor {used:.1f} s, wall {wall:.1f} s, read {came / 1e6:.0f} MB, "
              f"peak {memory[0]}/{memory[1]} MB (this process/largest child)", flush=True)
        if os.environ.get("MEASURE_COMMANDS"):
            for words in started:
                print("   ", " ".join(words)[:300])
        return result

    def imports(self):
        call_command("import_songs", str(self.lib), stdout=StringIO(), stderr=StringIO())
        call_command("analyze_tracks", stdout=StringIO())

    def test_import(self):
        long = int(os.environ.get("MEASURE_LONG", "60"))
        for what, name, minutes, options in (
                ("FLAC 4 min", "a.flac", 4, ("-sample_fmt", "s16")), ("MP3 4 min", "b.mp3", 4, ("-b:a", "320k")), ("WAV 4 min", "c.wav", 4, ()),
                (f"FLAC {long} min", "d.flac", long, ("-sample_fmt", "s16"))):
            path = self.audio(name, minutes, *options)
            self.measured(f"import, {what}", self.imports)
            Track.objects.filter(filepath__startswith=str(path.with_suffix(""))).get()
            self.measured(f"import again, unchanged, {what}", self.imports)
            if name == "a.flac":
                self.audio(name, 3, *options)
                self.measured("import, replaced by other audio, FLAC 3 min", self.imports)
            for file in self.folder.iterdir():
                file.unlink()
            Track.objects.all().delete()

    def test_refresh_and_registration(self):
        try:
            from library.services import analysis_jobs, library_registration
        except ImportError:
            return
        user = get_user_model().objects.create_superuser("measure")
        paths = [self.audio(f"{n:02}.flac", 1 if n else 4, "-sample_fmt", "s16") for n in range(50)]
        report = self.measured("scan of 50 unregistered files", reconciliation.run_scan)
        ids = [f["id"] for f in report["findings"] if f["type"] == "unregistered"]
        shown = self.measured("registration preview, 50 files", lambda: library_registration.preview(report, ids, user=user))
        values = {f["finding"]: {k: f[k] for k in ("title", "artist", "album", "genre", "year", "category")} for f in shown["files"]}
        done = self.measured("registration, 50 files", lambda: library_registration.apply(shown["token"], values, user=user))
        self.assertEqual(done["registered"], 50)
        self.measured("their analysis, 53 min of audio", lambda: call_command("analyze_tracks", stdout=StringIO()))
        track = Track.objects.get(filepath=str(paths[0]))
        with transaction.atomic():
            analysis_jobs.request_refresh(track, user)
        self.measured("waveform refresh, FLAC 4 min", lambda: call_command("analyze_tracks", stdout=StringIO()))
        self.assertEqual(TrackAnalysisJob.objects.get(track=track).state, "completed")
        TrackAnalysisJob.objects.all().delete()
        with transaction.atomic():
            analysis_jobs.request_by_operator(track, user)
        self.measured("full analysis, FLAC 4 min", lambda: call_command("analyze_tracks", stdout=StringIO()))
        self.assertEqual(TrackAnalysisJob.objects.get(track=track).state, "completed")

    def test_conversion(self):
        path = self.audio("Band - Tune.wav", 4)
        artist, _ = Artist.get_or_create_ci("Unknown Artist")
        Track.objects.create(filepath=str(path), filename=path.name, format="wav", title="Band - Tune", artist=artist, category=self.category,
                             duration_seconds=240, sample_rate=44100, channels=2, ready2air=True)

        def convert():
            call_command("fix_unknown_artists", "--apply", stdout=StringIO())
            call_command("analyze_tracks", stdout=StringIO())
        self.measured("WAV to FLAC with its analysis, 4 min", convert)
        self.assertTrue(Track.objects.filter(format="flac").exists())

    def test_sync(self):
        path = self.audio("e.mp3", 4, "-b:a", "320k")
        self.measured("sync_track_file, MP3 4 min", lambda: call_command("sync_track_file", str(path), stdout=StringIO()))

    def test_deletion(self):
        """What the Library page asks for, with the files older than a minute."""
        fresh_engine(self)
        user = get_user_model().objects.create_superuser("measure")
        artist, _ = Artist.get_or_create_ci("Someone")
        self.enterContext(patch.object(track_deletion, "_now_ns", lambda: time.time_ns() + 300 * 10 ** 9))
        for count in (1, 10, 200):
            ids = []
            for number in range(count):
                path = self.folder / f"{number}.flac"
                path.write_bytes(b"x" * 5000)
                ids.append(Track.objects.create(filepath=str(path), filename=path.name, format="flac", title=f"Song {number}", artist=artist,
                                                category=self.category, duration_seconds=10).pk)

            def delete():
                for pk in ids:
                    guarded_deletion.delete(pk, check=guarded_deletion.operator_check(), **({"user": user} if NOTES else {}))
            with CaptureQueriesContext(connection) as asked:
                self.measured(f"deletion of {count} Track(s)", delete)
            print(f"MEASURED   database statements per Track: {len(asked) / count:.1f}", flush=True)
            self.assertFalse(any(self.folder.iterdir()) or Track.objects.exists())

    def test_scan(self):
        count = int(os.environ.get("MEASURE_FILES", "20000"))
        artist, _ = Artist.get_or_create_ci("Someone")
        rows = []
        for number in range(count):
            path = self.folder / f"{number}.flac"
            path.write_bytes(b"%010d" % number + b"x" * (200 + number % 4000))
            if number % 10:
                rows.append(Track(filepath=str(path), filename=path.name, format="flac", title=f"Song {number}", artist=artist,
                                  category=self.category, duration_seconds=number))
        for start in range(0, len(rows), 1000):          # every path takes a lock until its transaction ends
            Track.objects.bulk_create(rows[start:start + 1000])
        written, real = [], reconciliation._write_json_atomic

        def write(path, data):
            written.append(path.name)
            return real(path, data)
        with patch.object(reconciliation, "_write_json_atomic", write):
            self.measured(f"scan of {count} files, a tenth of them unregistered", reconciliation.run_scan)
        print(f"MEASURED progress file written {written.count('running.json')} times")
        user = get_user_model().objects.create_superuser("scan")
        self.client.force_login(user)
        for address in ("/api/tracks/reconciliation/", "/api/tracks/reconciliation/findings/?type=unregistered"):
            self.client.get(address)
            with CaptureQueriesContext(connection) as queries:
                began = time.perf_counter()
                self.assertEqual(self.client.get(address).status_code, 200)
            print(f"MEASURED {address.split('?')[0]}: {1000 * (time.perf_counter() - began):.0f} ms, {len(queries)} queries")
