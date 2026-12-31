"""Not a test: what the integrity evidence costs (docs/INTEGRITY_EVIDENCE.md). Run it only through the validation runner:

    manage.py test library.tests.measure_integrity_evidence

Generated files in the runner's own folder; ``SCALE`` Tracks with small waveform files for the cost per Track, ``FULL`` with files
of a real size (a 4 minute song) for the cost of reading them. "Cold" drops only these files from memory."""
import json
import os
import resource
import subprocess
import time
import tracemalloc
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from library.models import IntegrityCensus, Track, TrackIntegrityCheck
from library.services import (audio_identity, integrity_census as census, integrity_evidence as evidence,
                              library_reconciliation as reconciliation, waveform_cache)
from library.tests.test_integrity_evidence import _Evidence

SCALE = int(os.environ.get("ISA_EVIDENCE_SCALE", 31000))
FULL = 1000


class Measure(_Evidence):
    # Every Track takes a lock until its transaction ends: no transaction around the whole test. The database is thrown away.
    _enter_atomics = classmethod(lambda cls: {})
    _rollback_atomics = classmethod(lambda cls, atomics: None)

    def _should_check_constraints(self, connection):
        return False

    def library(self, number, stretch):
        """``number`` Tracks made of one real analysis; ``stretch`` repeats its envelope to the length of a song."""
        first = self.track("first.flac")
        self.reanalyze(first, backend="d4p")
        payload = json.loads(self.cache(first).read_text())
        first.refresh_from_db()
        first.delete()
        if stretch > 1:
            window, length = payload["analysis"]["window_seconds"], len(payload["envelope_db"])
            payload["envelope_db"] *= stretch
            payload["envelope_times"] = [round(payload["envelope_times"][0] + n * window, 4) for n in range(length * stretch)]
            payload["analysis_duration"] = payload["envelope_times"][-1] + window / 2
            payload["audio_identity"]["frames"] = round(payload["analysis_duration"] * payload["audio_identity"]["sample_rate"])
            payload.pop("native_flac", None)
        else:
            keep = max(2, len(payload["envelope_db"]))
            payload["samples_left"], payload["samples_right"] = payload["samples_left"][:keep], payload["samples_right"][:keep]
        rows = []
        for n in range(number):
            path = self.media / f"{n % 100:02d}"
            path.mkdir(exist_ok=True)
            path = path / f"{n}.flac"
            path.write_bytes(b"%d" % n * (n % 7 + 1))
            rows.append(Track(filepath=str(path), filename=path.name, title=f"Song {n}", artist=self.artist, category=self.category,
                              duration_seconds=payload["analysis_duration"], format="flac", ready2air=True))
        tracks = [track for start in range(0, number, 1000) for track in Track.objects.bulk_create(rows[start:start + 1000])]
        markers = payload["markers"]
        for track in tracks:
            source = audio_identity.stat_source(track.filepath)
            data = {**payload, "track_id": track.pk, "source": source, "marker_revision": track.cue_marker_revision,
                    "markers": {name: getattr(track, name) for name in markers}}
            self.cache(track).write_text(json.dumps(data))
            track.waveform_path = str(self.cache(track))
        for start in range(0, number, 1000):
            Track.objects.bulk_update(tracks[start:start + 1000], ["waveform_path"])
        return tracks

    def forget(self):
        for path in self.waves.glob("*.json"):
            fd = os.open(path, os.O_RDONLY)
            os.fsync(fd)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            os.close(fd)

    def timed(self, name, action):
        cpu, began = resource.getrusage(resource.RUSAGE_SELF), time.perf_counter()
        with CaptureQueriesContext(connection) as queries:
            answer = action()
        wall, now = time.perf_counter() - began, resource.getrusage(resource.RUSAGE_SELF)
        print(f"MEASURE {name}: {wall:.2f} s, CPU {now.ru_utime + now.ru_stime - cpu.ru_utime - cpu.ru_stime:.2f} s, {len(queries)} queries, "
              f"peak memory of the process {now.ru_maxrss // 1024} MB", flush=True)
        return answer

    def test_reading(self):
        self.library(FULL, 27)
        size = sum(p.stat().st_size for p in self.waves.glob("*.json")) / FULL / 1000
        print(f"MEASURE {FULL} waveform files of {size:.0f} kB")
        with patch.object(audio_identity, "compute", side_effect=AssertionError("decoded")):
            self.forget()
            for name, options in (("cold, all read", {}), ("warm, all read", {"all_evidence": True}), ("unchanged", {})):
                numbers = self.timed(f"scan, {name}", lambda: reconciliation.run_scan(max_hash_bytes=0, **options))
                print("MEASURE   of this the evidence:", {k: v for k, v in numbers["integrity"].items() if k != "conditions"}, numbers["integrity"]["conditions"])

    def test_scale(self):
        tracks = self.library(SCALE, 1)
        for name in ("first", "unchanged"):
            report = self.timed(f"{SCALE} Tracks, {name} scan", lambda: reconciliation.run_scan(max_hash_bytes=0))
            print("MEASURE   phases:", report["timings_seconds"])
        print(f"MEASURE stored rows: {(reconciliation.report_dir() / evidence.FILENAME).stat().st_size / 1e6:.1f} MB")
        evidence._CACHE.clear()
        tracemalloc.start()
        evidence._load()
        print(f"MEASURE rows in the memory of one web process: {tracemalloc.get_traced_memory()[0] / 1e6:.1f} MB")
        tracemalloc.stop()
        evidence._CACHE.clear()
        self.timed("list, first page after a scan", evidence.listing)
        self.timed("list, again", evidence.listing)
        now = timezone.now()
        TrackIntegrityCheck.objects.bulk_create([TrackIntegrityCheck(
            track=t, state="done", requested_at=now, finished_at=now, source=audio_identity.stat_source(t.filepath),
            report={"status": "inspected", "completeness": "complete", "method": "strict_file", "strict": True, "findings": [], "kind": "flac",
                    "only_last_frame": False, "repairable": False, "audio": {"rate": 44100, "seconds": 3.0}, "decoder": "x" * 60})
            for t in tracks], batch_size=2000)
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE library_trackintegritycheck")
        self.timed("list, every Track checked by a census", evidence.listing)
        self.timed("list, one condition, by title", lambda: evidence.listing(condition="check_current", sort="title", page=50))
        self.timed("Media review list", lambda: self.client.get("/api/tracks/media-review/"))
        self.timed("Tracks for a census", evidence.matching)
        self.assertEqual(waveform_cache.validate(Track.objects.first()).status, "trusted")

    def test_census(self):
        """Six songs of four minutes. Two runs: everything is read, then nothing."""
        for name, extra in (("a.flac", {}), ("b.flac", {}), ("c.mp3", {}), ("d.mp3", {}), ("e.m4a", {}), ("f.wav", {})):
            track = self.track(name, seconds=240.0, **extra)
            print("MEASURE", name, f"{Path(track.filepath).stat().st_size / 1e6:.1f} MB")
        self.scan()
        programs = []
        real = subprocess.Popen.__init__

        def counted(this, args, *rest, **kwargs):
            programs.append(Path(args[0]).name)
            return real(this, args, *rest, **kwargs)
        for run in ("every file", "again"):
            census.start(self.user, filters={})
            programs.clear()
            before = resource.getrusage(resource.RUSAGE_CHILDREN)
            with patch.object(subprocess.Popen, "__init__", counted):
                self.timed(f"census, {run}", self.run_worker)
            now = resource.getrusage(resource.RUSAGE_CHILDREN)
            print(f"MEASURE   decoders' CPU {now.ru_utime + now.ru_stime - before.ru_utime - before.ru_stime:.1f} s;",
                  dict(Counter(programs)), IntegrityCensus.objects.latest("pk").counts)
