"""Measurements for Media Upload History, on generated data in the disposable test database.  Not collected with the tests:

    production/tests/run_with_validation_service.sh <venv>/bin/python manage.py test library.tests.measure_upload_history

Every line that starts with ``MEASURE`` is a result.  Times are of this host and of these generated files only."""
import base64
import json
import os
import resource
import statistics
import time
import tracemalloc
import uuid
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from library.models import Track, TrackAnalysisJob, UploadItem, UploadSession
from library.services import hidden_track_detection, media_integrity, upload_history, upload_report
from library.tests import media_integrity_fixtures as fixtures
from library.tests.test_media_review_browser import ReviewBrowser
from library.tests.test_upload_history import _History, _song_with_gap


#: (uploaded name, generated file it holds).
SAMPLES = (("Sample Artist - Whole Song.mp3", "base.mp3"), ("Sample Artist - Another Whole Song.flac", "clean.flac"),
           ("Sample Artist - Cut Ending.mp3", "terminal-lyrics.mp3"), ("Sample Artist - Half A Song.mp3", "cut-between-frames.mp3"),
           ("Sample Artist - Wrapped.flac", "flac-id3-both.flac"), ("Sample Artist - Broken.flac", "flac-damaged.flac"),
           ("Sample Artist - Long Goodbye.flac", "gap"), ("=Sample Artist - Formula.txt", None))


def say(name, **values):
    print("MEASURE " + name + " " + json.dumps(values), flush=True)


def clocked(run, times=5):
    seconds = []
    for _ in range(times):
        began = time.perf_counter()
        run()
        seconds.append(time.perf_counter() - began)
    return round(statistics.median(seconds) * 1000, 1)


def history(count, category, artist, user, per_session=350):
    """``count`` imported entries with their Tracks, in sessions of 350, a mix of what an import finds."""
    now = timezone.now()
    base = Track.objects.count()
    tracks = Track.objects.bulk_create([Track(
        filepath=f"/nowhere/{base + n}.mp3", filename=f"{base + n}.mp3", title=f"Title {n:05}", artist=artist,
        category=category, duration_seconds=200.0, format="mp3", ready2air=n % 3 == 0) for n in range(count)])
    mix = (("excellent", []),) * 16 + (("needs_review", ["foreign_metadata"]),) * 2 + (("damaged", ["frames_missing"]),
                                                                                      ("unknown", []))
    items = []
    for number in range(0, count, per_session):
        session = UploadSession.objects.create(key=uuid.uuid4(), source="browser", uploaded_by=user,
                                               uploaded_by_name=user.username, created_at=now, last_activity_at=now,
                                               closed_at=now, selected_count=min(per_session, count - number))
        for position, track in enumerate(tracks[number:number + per_session]):
            condition, codes = mix[(number + position) % len(mix)]
            hidden = (number + position) % 40 == 0
            items.append(UploadItem(
                session=session, position=position, created_at=now, imported_at=now, qualified_at=now, checked_at=now,
                original_filename=track.filename, size_bytes=8_000_000, sha256=f"{track.pk:064x}", result="imported",
                track_id=track.pk, title=track.title, artist_name=artist.name, category_code=category.code, format="mp3",
                duration_seconds=200.0, analysis="complete", analysis_outcome="verified", condition=condition,
                original_condition=condition, codes=codes, original_codes=codes,
                hidden_state="found" if hidden else "none", original_hidden_state="found" if hidden else "none",
                hidden={"version": 1, "spans": [{"gap_start": 150.0, "gap_seconds": 30.0, "resumed_at": 180.0,
                                                 "resumed_seconds": 40.0, "strength": "strong"}]} if hidden else {}))
    UploadItem.objects.bulk_create(items, batch_size=500)
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE library_uploaditem, library_uploadsession, library_track")


class ReportScale(_History):
    def test_report_export_and_idle_pass(self):
        made = 0
        for total in (100, 350, 1000, 5000, 10000):
            history(total - made, self.category, self.artist, self.user)
            made = total
            connection.queries_log.clear()              # it holds 9,000 and then counts nothing
            with CaptureQueriesContext(connection) as queries:
                answer = self.client.get("/api/reports/uploads/")
            page_queries = len(queries)             # read now: the next request empties the log it is read from
            page = clocked(lambda: self.client.get("/api/reports/uploads/"))
            options = clocked(lambda: self.client.get("/api/reports/uploads/", {"options": "1"}))
            filtered = clocked(lambda: self.client.get("/api/reports/uploads/", {"q": "Title 00", "condition": "damaged",
                                                                                 "sort": "title", "page": "2"}))
            by_title = clocked(lambda: self.client.get("/api/reports/uploads/", {"sort": "title"}))
            last = clocked(lambda: self.client.get("/api/reports/uploads/", {"page": str((total + 49) // 50)}))
            connection.queries_log.clear()
            with CaptureQueriesContext(connection) as exported:
                sum(map(len, self.client.get("/api/reports/uploads/export/full.csv").streaming_content))
            csv_queries = len(exported)
            size = {}
            csv_ms = {kind: clocked(lambda: size.__setitem__(kind, sum(map(len, self.client.get(
                f"/api/reports/uploads/export/{kind}.csv").streaming_content))), 3) for kind in ("full", "adds")}
            tracemalloc.start()
            sum(map(len, self.client.get("/api/reports/uploads/export/full.csv").streaming_content))
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            connection.queries_log.clear()
            with CaptureQueriesContext(connection) as idle:
                self.assertEqual(upload_history.reconcile(), 0)
            idle_queries = len(idle)
            say("report", entries=total, page_queries=page_queries, page_bytes=len(answer.content), page_ms=page,
                with_options_ms=options, filtered_sorted_ms=filtered, sort_title_ms=by_title, last_page_ms=last, full_csv_ms=csv_ms["full"], full_csv_queries=csv_queries,
                adds_csv_ms=csv_ms["adds"], full_csv_bytes=size["full"], full_csv_peak_python_mb=round(peak / 1e6, 1),
                idle_reconcile_ms=clocked(upload_history.reconcile), idle_reconcile_queries=idle_queries)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_total_relation_size('library_uploaditem'), pg_total_relation_size('library_uploadsession')")
            items, sessions = cursor.fetchone()
        say("disk", entries=made, item_table_bytes=items, session_table_bytes=sessions, bytes_per_entry=round(items / made))


class ImportAndQualification(_History):
    def test_upload_overhead(self):
        """What the history adds to the upload requests: the time spent in its own functions."""
        for count in (100, 350):
            Track.objects.all().delete()
            UploadSession.objects.all().delete()
            spent = {}

            def timed(name):
                real = getattr(upload_history, name)

                def run(*args, **kwargs):
                    began = time.perf_counter()
                    try:
                        return real(*args, **kwargs)
                    finally:
                        spent[name] = spent.get(name, 0.0) + time.perf_counter() - began
                return patch.object(upload_history, name, run)
            files = [(f"song {n:04}.mp3", b"\0" * 1000 + b"%d" % n) for n in range(count)]
            names = ("register", "session_of", "activity", "lock_item", "imported", "settle", "existing_copy")
            patches = [timed(name) for name in names]
            for item in patches:
                item.start()
            began = time.perf_counter()
            with CaptureQueriesContext(connection) as queries:
                session = self.register([name for name, _ in files])
                for start in range(0, count, 25):
                    part = files[start:start + 25]
                    self.send(part, session=session, positions=list(range(start, start + len(part))))
            whole = time.perf_counter() - began
            for item in patches:
                item.stop()
            say("upload", files=count, request_seconds=round(whole, 2), history_seconds=round(sum(spent.values()), 3),
                history_ms_per_file=round(sum(spent.values()) / count * 1000, 2), queries_per_file=round(len(queries) / count, 1))

    def test_qualification(self):
        source = self.dir / "long.mp3"
        _song_with_gap(source, lead=150, gap=30, tail=60)            # four minutes
        track = self.imported("long.mp3", source.read_bytes())
        real = upload_history.qualify
        seen = []
        began = time.perf_counter()
        with patch.object(upload_history, "qualify", lambda track_id, payload=None: seen.append(payload)):
            self.run_worker()
        analysis = time.perf_counter() - began
        payload = next(value for value in seen if value is not None)
        TrackAnalysisJob.objects.filter(track_id=track.pk).update(state="completed")
        waveform = Track.objects.get(pk=track.pk).waveform_path

        def again(with_payload, screen=False):
            def run():
                UploadItem.objects.update(checked_at=None, hidden_state="pending", hidden={},
                                          **({"qualified_at": None} if screen else {}))
                real(track.pk, payload if with_payload else None)
            return clocked(run, 9)
        reads = []
        load = hidden_track_detection.load_envelope
        with patch.object(hidden_track_detection, "load_envelope", lambda path: reads.append(path) or load(path)):
            real(track.pk, payload)
        say("qualification", audio_seconds=240, file_bytes=source.stat().st_size, waveform_bytes=os.path.getsize(waveform),
            analysis_run_seconds=round(analysis, 2), qualify_from_memory_ms=again(True), qualify_reading_waveform_ms=again(False),
            qualify_first_time_with_screen_ms=again(True, screen=True), waveform_reads_when_from_memory=len(reads))
        loaded = hidden_track_detection.load_envelope(waveform)
        settings = hidden_track_detection.DetectionSettings()
        from library.services import waveform_cache
        verdict = waveform_cache.validate_payload(Track.objects.get(pk=track.pk), loaded.payload)
        say("parts", load_envelope_ms=clocked(lambda: hidden_track_detection.load_envelope(waveform), 9),
            envelope_from_memory_ms=clocked(lambda: hidden_track_detection.envelope_from_payload(payload), 9),
            detector_ms=clocked(lambda: hidden_track_detection.scan_envelope(loaded, verdict, settings), 9),
            screen_ms=clocked(lambda: media_integrity.missing_audio(track.filepath), 9),
            found=UploadItem.objects.get().hidden_state, peak_rss_mb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)


class PageInABrowser(ReviewBrowser):
    def test_open_time(self):
        history(5000, self.category, self.artist, self.operator)
        seconds = []
        for _ in range(5):
            page = self.context.new_page()
            began = time.perf_counter()
            page.goto(self.live_server_url + "/reports/uploads/")
            page.wait_for_function("document.querySelectorAll('#uhRows tr.uh-file').length === 50")
            seconds.append(time.perf_counter() - began)
            page.close()
        say("browser", entries=5000, open_to_rows_ms=round(statistics.median(seconds) * 1000))


class SampleReports(_History):
    """Both exports and one page of the report, from real imports of generated files (printed as base64)."""

    def test_samples(self):
        folder = self.dir / "cases"
        folder.mkdir()
        fixtures.build(folder)
        _song_with_gap(self.dir / "gap.flac")
        session = self.register([name for name, _ in SAMPLES])
        for position, (name, source) in enumerate(SAMPLES):
            body = b"not audio" if source is None else (self.dir / "gap.flac" if source == "gap" else folder / source).read_bytes()
            self.send([(name, body)], session=session, positions=[position])
        self.run_worker()
        Track.objects.filter(title__in=("Whole Song", "Another Whole Song", "Long Goodbye")).update(ready2air=True)
        for label, data in (("full-report.csv", b"".join(self.client.get("/api/reports/uploads/export/full.csv").streaming_content)),
                            ("music-adds.csv", b"".join(self.client.get("/api/reports/uploads/export/adds.csv").streaming_content)),
                            ("report.json", json.dumps(self.history(), indent=1).encode())):
            encoded = base64.b64encode(data).decode()
            for start in range(0, len(encoded), 4000):
                print(f"SHOT {label} {encoded[start:start + 4000]}", flush=True)
