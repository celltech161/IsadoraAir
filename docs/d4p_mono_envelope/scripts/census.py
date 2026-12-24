"""Read-only, no decoding: how many Tracks are mono, and which kind of envelope they have. Prints counts only.
Opens only the waveform files of Tracks recorded as mono or with no recorded channel count."""
import json
from collections import Counter
from library.models import Track

count = Counter()
print("tracks", Track.objects.count(), "stereo", Track.objects.filter(channels=2).count())
for path, channels, form, seconds, kind in Track.objects.exclude(channels__gte=2).values_list(
        "waveform_path", "channels", "format", "duration_seconds", "category__kind__code").iterator():
    try:
        with open(path) as handle:
            payload = json.load(handle)
        source = (payload.get("tail") or {}).get("source_channels", "not recorded")
        envelope = "D4-P" if "envelope_method" in (payload.get("analysis") or {}) else "legacy"
    except (OSError, TypeError, ValueError):
        source = envelope = "no waveform"
    size = "<20s" if (seconds or 0) < 20 else "20-50s" if seconds < 50 else ">=50s"
    count[f"channels={channels} analyzed_as={source} envelope={envelope} {form} {kind} {size}"] += 1
for name, number in sorted(count.items()):
    print(number, name)
