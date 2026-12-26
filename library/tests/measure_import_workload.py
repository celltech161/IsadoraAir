"""One import-and-analysis workload on generated audio in the disposable test database, for comparing releases. The same
file runs on r0188 and on the candidate. Not collected with the tests:

    production/tests/run_with_validation_service.sh env BENCH_FILES=100 <venv>/bin/python manage.py test \
        library.tests.measure_import_workload

``BENCH_HIDDEN=off`` switches automatic Hidden Track Detection off and ``BENCH_SCREEN=off`` leaves out the check for
missing audio (both candidate only). The result is the ``BENCH`` line. Memory: the uploads run in this process too, so the
analyzer's peak is taken from a clean start after them.
Of every 50 files: 43 whole MP3s, 3 FLACs, 2 MP3s with a hidden track, 1 MP3 cut between two frames and 1 MP3 whose
last frame is incomplete. Each is 200 s of 44.1 kHz stereo."""
import ctypes
import gc
import io
import json
import os
import resource
import subprocess
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import TransactionTestCase, override_settings
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TIT2, TPE1

from library import models
from library.models import Track, TrackAnalysisJob, TrackIntegrityCheck
from library.services import analysis_jobs, media_integrity
from library.tests import media_integrity_fixtures as fixtures

FILES = int(os.environ.get("BENCH_FILES", "20"))
HIDDEN = os.environ.get("BENCH_HIDDEN", "on") != "off"
GROUP = 25
CANDIDATE = hasattr(models, "UploadSession")


def sources(folder) -> dict:
    """Generated once per run."""
    def noise(path, seed, seconds=200):
        fixtures.ff("-f", "lavfi", "-i", f"anoisesrc=r=44100:c=pink:a=0.3:d={seconds}:seed={seed}", "-ac", 2,
                    "-b:a", "128k", path)
        return path.read_bytes()

    def tone(path, *extra, frequency=330):
        fixtures.ff("-f", "lavfi", "-i", f"sine=frequency={frequency}:duration=200:sample_rate=44100", "-ac", 2,
                    *extra, path)
        return path.read_bytes()
    made = {f"mp3-{n}": noise(folder / f"{n}.mp3", n) for n in range(4)}
    made["flac"] = tone(folder / "tone.flac")
    fixtures.ff("-f", "lavfi", "-i", "anoisesrc=r=44100:c=pink:a=0.3:d=150:seed=7",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=30",
                "-f", "lavfi", "-i", "anoisesrc=r=44100:c=pink:a=0.3:d=20:seed=8",
                "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1", "-ac", 2, "-b:a", "128k", folder / "gap.mp3")
    made["hidden"] = (folder / "gap.mp3").read_bytes()
    whole = made["mp3-0"]
    made["cut"] = whole[:whole.rfind(b"\xff\xfb", 0, len(whole) * 9 // 10)]
    made["partial"] = whole[:-200]
    return made


def kind_of(number) -> str:
    return {5: "cut", 15: "partial", 10: "hidden", 35: "hidden", 20: "flac", 30: "flac", 45: "flac"}.get(
        number % 50, f"mp3-{number % 4}")


def one_file(made, number):
    kind, title = kind_of(number), f"Title {number:04}"
    buffer = io.BytesIO()
    buffer.write(made[kind])
    buffer.seek(0)
    if kind == "flac":
        tags = FLAC(buffer)
        tags["title"], tags["artist"] = title, "Bench Artist"
        buffer.seek(0)
        tags.save(buffer)
    else:
        tags = ID3()
        tags.add(TIT2(encoding=3, text=title))
        tags.add(TPE1(encoding=3, text="Bench Artist"))
        tags.save(buffer, v2_version=3)
    return f"Bench Artist - {title}.{'flac' if kind == 'flac' else 'mp3'}", buffer.getvalue()


def cpu():
    own, children = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
    return own.ru_utime + own.ru_stime, children.ru_utime + children.ru_stime


def memory(key="VmRSS") -> int:
    """MB of this process; ``VmHWM`` is its peak since the last ``reset_peak``."""
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(key + ":"):
            return int(line.split()[1]) // 1024
    return 0


def reset_peak():
    Path("/proc/self/clear_refs").write_text("5")


def disk() -> dict:
    """Of this process and the finished processes it started. ``rchar``: bytes read, from disk or cache."""
    return {key: int(value) for key, value in
            (line.split(": ") for line in Path("/proc/self/io").read_text().splitlines())}


class Phase:
    """Wall and CPU time, queries, started programs and bytes moved while inside."""
    def __enter__(self):
        self.queries, self.programs, self.seconds = 0, Counter(), 0.0

        def count(execute, sql, params, many, context):
            self.queries += 1
            return execute(sql, params, many, context)
        real = subprocess.Popen.__init__

        def started(popen, args, *rest, **kwargs):
            argv = [str(a) for a in args] if isinstance(args, (list, tuple)) else [str(args)]
            name = os.path.basename(argv[0])
            if name == "ffmpeg":
                name += " -f " + ([b for a, b in zip(argv, argv[1:]) if a == "-f"] or ["?"])[-1]
            self.programs[name] += 1
            real(popen, args, *rest, **kwargs)
        self.patch = patch.object(subprocess.Popen, "__init__", started)
        self.wrapper = connection.execute_wrapper(count)
        self.patch.start()
        self.wrapper.__enter__()
        self.cpu, self.io, self.began = cpu(), disk(), time.perf_counter()
        return self

    def __exit__(self, *error):
        self.seconds = time.perf_counter() - self.began
        own, children = cpu()
        after = disk()
        self.result = {"seconds": round(self.seconds, 2), "cpu_own_s": round(own - self.cpu[0], 2),
                       "cpu_children_s": round(children - self.cpu[1], 2), "queries": self.queries,
                       "programs": dict(self.programs),
                       "read_mb": round((after["rchar"] - self.io["rchar"]) / 1e6, 1),
                       "written_mb": round((after["wchar"] - self.io["wchar"]) / 1e6, 1)}
        self.wrapper.__exit__(*error)
        self.patch.stop()


class Workload(TransactionTestCase):
    """Real transactions and commits, as a station has, rather than one transaction around the whole run."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        (self.dir / "waveforms").mkdir()
        self.enterContext(override_settings(WAVEFORMS_DIR=str(self.dir / "waveforms"), SECURE_SSL_REDIRECT=False,
                                            TRACK_ANALYSIS_BACKEND="d4p", LIBRARY_ROOT=str(self.dir / "library")))
        self.enterContext(patch.object(analysis_jobs, "WAKE_PATH", self.dir / "analysis.wake"))
        self.user = User.objects.create_superuser("bench-op", "bench-op@example.invalid", "pw")
        kind, _ = models.CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category = models.Category.objects.create(code="BENCH", name="Benchmark", kind=kind)
        self.client.force_login(self.user)

    def test_workload(self):
        library, folder = self.dir / "library", self.dir / "sources"
        library.mkdir()
        folder.mkdir()
        made = sources(folder)
        if CANDIDATE and os.environ.get("BENCH_SCREEN") == "off":            # to tell its cost apart
            from library.services import upload_history
            self.enterContext(patch.object(upload_history, "_screen", lambda track: False))
        if CANDIDATE and not HIDDEN:
            config = models.UploadConfig.load()
            config.hidden_track_detection = False
            config.save()
        spent, calls = Counter(), Counter()
        self.time_functions(spent, calls)
        database = self.database_bytes()

        session, upload = None, Counter()
        if CANDIDATE:
            with Phase() as phase:
                answer = self.client.post("/api/library/upload/session/", data=json.dumps({"key": str(uuid.uuid4()), "files": [
                    {"name": one_file(made, n)[0], "size": len(made[kind_of(n)])} for n in range(FILES)]}),
                    content_type="application/json")
            self.assertEqual(answer.status_code, 200, answer.content)
            session = answer.json()["upload_session"]
            self.add(upload, phase.result)
        for start in range(0, FILES, GROUP):
            numbers = range(start, min(start + GROUP, FILES))
            data = {"category_id": self.category.pk,
                    "files": [SimpleUploadedFile(*one_file(made, n)) for n in numbers]}
            if session:
                data |= {"upload_session": session, "positions": list(numbers)}
            with Phase() as phase:
                answer = self.client.post("/api/library/upload/", data)
            self.assertEqual([r["ok"] for r in answer.json()["results"]], [True] * len(numbers))
            self.add(upload, phase.result)
        self.assertEqual(Track.objects.count(), FILES)

        # The upload here runs in this process, holding whole request bodies; a station does it in Gunicorn. So the
        # analyzer's memory is measured from a clean start of its own.
        held = {"upload_peak": memory("VmHWM")}
        answer = data = None
        gc.collect()
        ctypes.CDLL(None).malloc_trim(0)
        held["before_analysis"] = memory()
        reset_peak()
        with Phase() as analysis:
            call_command("analyze_tracks", stdout=io.StringIO())
            for _ in range(20):
                if not (TrackAnalysisJob.objects.filter(state__in=("pending", "running")).exists()
                        or TrackIntegrityCheck.objects.filter(state__in=("pending", "running")).exists()):
                    break
                call_command("analyze_tracks", stdout=io.StringIO())
        held["analysis_peak"] = memory("VmHWM")
        gc.collect()
        held["after_analysis"] = memory()
        waveforms = sum(os.path.getsize(path) for path in Track.objects.values_list("waveform_path", flat=True)
                        if path and os.path.exists(path))
        result = {
            "release": "candidate" if CANDIDATE else "r0188", "files": FILES, "hidden_detection": HIDDEN and CANDIDATE,
            "upload": {key: round(value, 2) if key != "programs" else value for key, value in upload.items()},
            "analysis": analysis.result,
            "analysis_states": dict(Counter(TrackAnalysisJob.objects.values_list("state", flat=True))),
            "integrity_checks": TrackIntegrityCheck.objects.count(),
            "functions_seconds": {name: round(value, 3) for name, value in spent.items()}, "function_calls": dict(calls),
            "memory_mb": held,
            "library_mb": round(sum(p.stat().st_size for p in library.rglob("*") if p.is_file()) / 1e6, 1),
            "waveforms_mb": round(waveforms / 1e6, 1),
            "database_growth_mb": round((self.database_bytes() - database) / 1e6, 2), "load": os.getloadavg(),
        }
        if CANDIDATE:
            result |= self.report()
        print("BENCH " + json.dumps(result), flush=True)

    @staticmethod
    def add(total, result):
        for key, value in result.items():
            if key == "programs":
                total[key] = {**(total[key] or {}), **value}
            else:
                total[key] += value

    def time_functions(self, spent, calls):
        targets = [(media_integrity, "inspect")]
        if CANDIDATE:
            from library.services import hidden_track_detection, upload_history
            targets += [(upload_history, n) for n in ("register", "lock_item", "imported", "settle", "existing_copy",
                                                      "qualify", "reconcile", "_screen", "_hidden")]
            targets.append((hidden_track_detection, "envelope_from_payload"))
        for module, name in targets:
            if not hasattr(module, name):
                continue

            def timed(*args, _real=getattr(module, name), _name=name, **kwargs):
                began = time.perf_counter()
                try:
                    return _real(*args, **kwargs)
                finally:
                    spent[_name] += time.perf_counter() - began
                    calls[_name] += 1
            self.enterContext(patch.object(module, name, timed))

    @staticmethod
    def database_bytes():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_database_size(current_database())")
            return cursor.fetchone()[0]

    def report(self) -> dict:
        """The report over what was just imported."""
        timings = {}
        for label, url, query in (("page", "", {}), ("last_page", "", {"page": str((FILES + 49) // 50)}),
                                  ("filtered", "", {"condition": "damaged", "sort": "title"}),
                                  ("full_csv", "export/full.csv", {}), ("adds_csv", "export/adds.csv", {})):
            with Phase() as phase:
                answer = self.client.get("/api/reports/uploads/" + url, query)
                body = b"".join(answer.streaming_content) if answer.streaming else answer.content
            self.assertEqual(answer.status_code, 200)
            timings[label] = {"ms": round(phase.seconds * 1000, 1), "queries": phase.queries, "bytes": len(body),
                              "programs": dict(phase.programs)}
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_total_relation_size('library_uploaditem') + "
                           "pg_total_relation_size('library_uploadsession')")
            tables = cursor.fetchone()[0]
        items = models.UploadItem.objects
        return {"report": timings, "history_tables_kb": tables // 1024,
                "conditions": dict(Counter(items.values_list("condition", flat=True))),
                "hidden_found": items.filter(hidden_state="found").count()}
