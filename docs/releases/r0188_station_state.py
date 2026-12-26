"""What the scan must not change: Tracks, cue points, analysis jobs, waveform files. Reads only, except for its own record files.

Takes one record a run and compares it with the one before. RECORD (environment) names the folder; see the station's guide.
Left out are play counts and play times, which playout writes, and nothing else of a Track."""
import hashlib
import json
import os
from pathlib import Path

from django.conf import settings
from library.models import MediaReview, Track, TrackAnalysisJob

folder = Path(os.environ["RECORD"]) / "state"
folder.mkdir(exist_ok=True)


def rows(model, leave_out=(), only=None):
    names = [f.attname for f in model._meta.concrete_fields if f.attname not in leave_out and (only is None or f.attname in only)]
    return {str(row[0]): hashlib.sha256(repr(row[1:]).encode()).hexdigest()[:16]
            for row in model.objects.order_by("pk").values_list("pk", *names).iterator(2000)}


playout = {"play_count", "last_played_at", "updated_at"}
cues = {f.attname for f in Track._meta.concrete_fields if f.attname.startswith("cue_") or f.attname in
        ("next_start_seconds", "intro_until_seconds", "sweep_start_seconds", "outro_starts_seconds", "hook_in_seconds", "hook_out_seconds")}
files = {}
with os.scandir(settings.WAVEFORMS_DIR) as entries:
    for entry in entries:
        info = entry.stat()
        files[entry.name] = [info.st_size, info.st_mtime_ns, info.st_ino]
now = {"Tracks": rows(Track, playout | cues), "cue points": rows(Track, only=cues), "analysis jobs": rows(TrackAnalysisJob),
       "review decisions": rows(MediaReview), "waveform files": files}
earlier = sorted(folder.glob("*.json"))
(folder / f"{len(earlier) + 1:02d}.json").write_text(json.dumps(now))
print(f"record {len(earlier) + 1}:", ", ".join(f"{len(value)} {name}" for name, value in now.items()),
      "| ready to air:", Track.objects.filter(ready2air=True).count())
if earlier:
    then = json.loads(earlier[-1].read_text())
    for name, value in now.items():
        changed = [key for key in {**then[name], **value} if then[name].get(key) != value.get(key)]
        print(f"{name}: {len(changed)} changed since record {len(earlier)}", *changed[:20])
