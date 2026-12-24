"""Read-only: choose KOGR Tracks. Run in the station's own Django shell; prints JSON for library.py (keep it private).

Every real mono Track; stereo Tracks to be reduced to temporary mono copies, because the real ones are so few; controls."""
import json, random
from pathlib import Path
from django.db.models import F, Q
from library.models import AnalysisConfig, Track

config, rng = AnalysisConfig.load(), random.Random(20261223)
base = Track.objects.select_related("category__kind").filter(filepath__isnull=False, duration_seconds__gt=1)


def row(track, group):
    c = track.category
    pick = lambda override, default: float(default if override is None else override)
    return dict(id=track.pk, path=track.filepath, group=group, kind=c.kind.code, thresholds=[
        pick(c.next_start_threshold_db_override, config.next_start_threshold_db),
        pick(c.cue_in_threshold_db_override, config.cue_in_threshold_db), float(config.cue_in_min_seconds)])


def some(query, count):
    ids = list(query.values_list("pk", flat=True))
    return list(base.filter(pk__in=rng.sample(ids, min(count, len(ids)))))


stereo = base.filter(channels=2)
music = stereo.filter(category__kind__code="music", duration_seconds__lt=900)
groups = {
    "quiet intro": some(music.filter(cue_in_seconds__gt=1), 12),
    "long fade": some(music.filter(next_start_seconds__lt=F("duration_seconds") - 9), 14),
    "older music": some(music.filter(year__lt=1965, year__gt=1900), 14),
    "spoken": some(stereo.filter(Q(category__kind__code__contains="news") | Q(category__kind__code__contains="syndicated"), duration_seconds__lt=700), 8),
    "short": some(stereo.exclude(category__kind__code="music").filter(duration_seconds__lt=20), 10),
    "long form": some(stereo.filter(duration_seconds__gt=2400, duration_seconds__lt=4000), 2),
}
rows = [row(t, "real mono") for t in base.filter(Q(channels=1) | Q(channels=None))]
rows += [row(t, "simulated: " + name) for name, tracks in groups.items() for t in tracks]
rows += [row(t, "stereo control") for t in some(music, 10)]
print(json.dumps([r for r in rows if Path(r["path"]).is_file()]))
