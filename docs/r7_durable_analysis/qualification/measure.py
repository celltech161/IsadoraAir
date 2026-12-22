"""R7 performance: real `manage.py analyze_tracks` processes on generated audio and a disposable database.

    VALIDATION_SERVICE_PYTHON=<venv>/bin/python production/tests/run_with_validation_service.sh \
        <venv>/bin/python -B docs/r7_durable_analysis/qualification/measure.py

Works on r0171 too (it then uses the request column), so both can be compared on the same machine."""
import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path.cwd()
folder = Path(tempfile.mkdtemp())
os.environ |= {"WAVEFORMS_DIR": str(folder / "waves"), "LIBRARY_ROOT": str(folder / "music"),
               "TRACK_ANALYSIS_BACKEND": "d4p", "DJANGO_SETTINGS_MODULE": "isadoraair.settings"}
for name in ("waves", "music"):
    (folder / name).mkdir()
sys.path.insert(0, str(ROOT))


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)], check=True)


# manage.py itself, with the wake file inside this run's folder (the station's is out of reach here).
MANAGE = """
import sys, django
from pathlib import Path
django.setup()
try:
    from library.services import analysis_jobs
    analysis_jobs.WAKE_PATH = Path(sys.argv.pop(1)) / "analysis.wake"
except ImportError:
    sys.argv.pop(1)
from django.core.management import execute_from_command_line
execute_from_command_line(sys.argv)
"""


def manage(*args):
    before, started = resource.getrusage(resource.RUSAGE_CHILDREN), time.time()
    process = subprocess.Popen([sys.executable, "-B", "-c", MANAGE, str(folder), *args], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True)
    output = process.communicate()[0]
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    assert process.returncode == 0, output
    return {"wall": round(time.time() - started, 3), "started": started, "output": output,
            "cpu": round(after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime, 3)}


manage("migrate", "-v", "0")
import django  # noqa: E402

django.setup()
from django.db import connection  # noqa: E402
from django.utils import timezone  # noqa: E402
from library.models import Artist, Track  # noqa: E402

try:
    from library.models import TrackAnalysisJob
except ImportError:
    TrackAnalysisJob = None

song, ten = folder / "music/song.flac", folder / "ten.mp3"
tone = "aevalsrc=0.4*sin(2*PI*220*t)*(1+0.5*sin(2*PI*2*t))|0.3*sin(2*PI*331*t):s=44100"
ffmpeg("-f", "lavfi", "-i", tone, "-f", "lavfi", "-i", "anoisesrc=r=44100:a=0.05", "-filter_complex",
       "[0][1]amix=2", "-ac", 2, "-t", 240, song)
ffmpeg("-stream_loop", 2, "-i", song, "-t", 600, "-b:a", "192k", ten)
long = folder / "music/two-hours.mp3"
ffmpeg("-stream_loop", 11, "-i", ten, "-c", "copy", long)
artist = Artist.objects.create(name="Generated")
tracks = {path.name: Track.objects.create(filepath=str(path), filename=path.name, title=path.name, artist=artist,
                                          format=path.suffix[1:]) for path in (song, long)}


def ask(track):
    Track.objects.filter(pk=track.pk).update(analysis_requested_at=timezone.now())


report = {"version": "R7" if TrackAnalysisJob else "r0171"}
manage("analyze_tracks")
idle = [manage("analyze_tracks") for _ in range(6)][1:]
report["idle run"] = {key: sorted(run[key] for run in idle)[2] for key in ("wall", "cpu")}
for name, track in tracks.items():
    runs = []
    for _ in range(5 if name.startswith("song") else 6):
        ask(track)
        asked = time.time()
        run = manage("analyze_tracks")
        if TrackAnalysisJob:
            job = TrackAnalysisJob.objects.get(track=track)
            assert job.state == "completed" and job.result["outcome"] == "verified", job.result
            run["to start"] = round(job.started_at.timestamp() - asked, 3)
            run["analysis"] = round((job.finished_at - job.started_at).total_seconds(), 3)
        runs.append(run)
    keys = [key for key in ("wall", "cpu", "to start", "analysis") if key in runs[0]]
    report[name] = {key: sorted(run[key] for run in runs)[len(runs) // 2] for key in keys}
report["peak memory of any one process, MiB"] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024
if TrackAnalysisJob:
    from library.services import analysis_jobs
    Track.objects.bulk_create([Track(filepath=f"/nonexistent/{n}", filename=str(n), title=str(n), artist=artist,
                                     next_start_seconds=1.0) for n in range(5000)])
    begin = time.time()
    Track.objects.filter(title__regex=r"^\d+$").update(analysis_requested_at=timezone.now())
    analysis_jobs.intake()
    report["5000 requests become jobs, s"] = round(time.time() - begin, 2)
    from library.models import AnalysisConfig
    settings = analysis_jobs.configuration(analysis_jobs.analysis_values(AnalysisConfig.load(), None), None)
    bulk = TrackAnalysisJob.objects.exclude(track__in=tracks.values())
    for label, configuration in (("nothing changed", settings), ("settings changed for all", {})):
        bulk.update(state="failed", configuration=configuration)
        begin = time.time()
        analysis_jobs.sweep()
        report[f"sweep over 5000 failed jobs, {label}, s"] = round(time.time() - begin, 2)
print(json.dumps(report, indent=1))
connection.close()
