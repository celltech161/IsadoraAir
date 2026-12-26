"""Hidden Track Detection: what a scan costs at this station, above all on a hard disk. Optional; see docs/HIDDEN_TRACK_DETECTION.md.

Reads the database (read-only) and up to 300 random waveform files, and looks up their audio files. Writes nothing, opens no
audio. The first pass shows the disk, unless the files are still in memory from an earlier scan; the second shows the processor.
Works on r0187 and on this release: on r0187 the check of the audio file is measured as the lookup alone."""
import os
import random
import statistics
import time

from library.models import Track
from library.services import hidden_track_detection as h

SETTINGS = h.DetectionSettings()
KW = dict(silence_threshold_db=SETTINGS.silence_threshold_db, min_silence_seconds=SETTINGS.min_silence_seconds,
          resumed_audio_threshold_db=SETTINGS.resumed_audio_threshold_db, min_resumed_audio_seconds=SETTINGS.min_resumed_audio_seconds,
          required_active_ratio=SETTINGS.required_active_ratio, min_position_seconds=SETTINGS.min_position_seconds)
tracks = list(Track.objects.filter(ready2air=True, category__kind__code="music").exclude(waveform_path="")
              .exclude(waveform_path=None).values_list("pk", "waveform_path", "filepath"))
sample = random.sample(tracks, min(300, len(tracks)))
took = {}
size = 0


def disk():
    with open("/proc/self/io") as handle:
        return int(next(line for line in handle if line.startswith("read_bytes")).split()[1])


def clock(name, function):
    began = time.perf_counter()
    try:
        return function()
    finally:
        took.setdefault(name, []).append((time.perf_counter() - began) * 1000)


def read(path):
    with open(path, "rb") as handle:
        return handle.read()


before = disk()
for _, waveform, audio in sample:
    try:
        size += len(clock("waveform, first read", lambda: read(waveform)))
        clock("audio lookup, first", lambda: os.stat(audio))
    except OSError:
        pass
from_disk = disk() - before
for pk, waveform, audio in sample:
    loaded = clock("load and check", lambda: h.load_envelope(waveform))
    if loaded.ok:
        clock("detect, no early rejection", lambda: h.detect_hidden_track_candidates(loaded.times, loaded.envelope_db, **KW))
print(f"{len(tracks)} Tracks with a waveform; sample {len(sample)}, {size / 1e6:.0f} MB, {from_disk / 1e6:.0f} MB of it from the disk")
for name, values in took.items():
    values.sort()
    print(f"{name:28} median {statistics.median(values):8.2f}  95% {values[int(len(values) * .95)]:8.2f}  longest {values[-1]:8.2f} ms")
if hasattr(h, "scan_for_hidden_tracks_batch"):
    began = time.perf_counter()
    _, summary, _, _ = h.scan_for_hidden_tracks_batch(Track.objects.filter(pk__in=[pk for pk, _, _ in sample]), SETTINGS)
    seconds = time.perf_counter() - began
    print(f"one batch of {summary['tracks_considered']} as the page asks for it, files in memory: {seconds:.2f} s "
          f"(the web server stops a request at 30 s); orjson: {'yes' if getattr(h, 'orjson', None) else 'no'}")
