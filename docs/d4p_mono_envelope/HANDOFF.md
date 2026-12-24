# Mono envelope correction: implementation handoff

Implementation commit `5497fffb951dfbe58c2276b49e0fb10c55533613`, tree `505ede17604ff19c07acfc5d399de10c723551e0`, on the accepted
investigation `c38275a2aa7f146e2c4a7cc62bdd04cbb94d7e6f` and r0180 `6662acb3126b53cbda0abfb5aad20e94ec917da1`.
How it works, and its numerical limits: "Mono" in [ANALYSIS_WINDOWS.md](../ANALYSIS_WINDOWS.md).

## Changes

- `library/services/stereo_analysis.py`: the `pan` copy on the envelope branch when every audio stream is mono, the
  `envelope_gain: "unity"` mark in the tail table, and `threshold_shift`, which recognizes an older attenuated envelope.
- `library/management/commands/analyze_tracks.py`: `repick_from_payload` applies that shift. Track Detail and category Repick and
  the check for already answered requests all use this function.
- Tests: new `test_mono_envelope.py` (17). In `test_stereo_analysis_d4p.py`, the mono case now expects the file's own samples
  instead of ffmpeg's lowered ones; its other cases are unchanged.

## Qualification (KOGR, generated media and read-only station files)

| Check | Result |
|---|---|
| New tests, D4-P, windows, hidden tracks | 128 of 128 |
| Cue Out, waveform trust display | 57 of 57 |
| Analysis jobs, backend and configuration, move recovery | 87 of 87 |
| Marker authority, waveform integrity | 71 of 71 |
| Guarded publication | 86 of 86 |
| Cue Out playout, Weather publication, Aircheck acknowledgment | 93 of 93 |
| Track Detail browser test (Chromium), includes the Repick button | 3 of 3 |
| 71 stereo station files, real r0180 against this code | identical in every value |
| 24 mono station files, the same comparison | same identity and tail table; Repick of r0180's envelope gave the new cue points in all |
| Accepted 95-file sample repeated | 94 as accepted; the other file had been replaced by a new delivery in between |
| r0180's own code reading a corrected cache | trusted; correct Repick; its Cue Out is played |

Performance, median of 7, two alternating rounds: mono FLAC of 19 min 1.28 to 1.31 s before and 1.28 to 1.36 s now; mono MP3 of
5 min 0.76 to 0.78 s both; stereo FLAC of 4 min 0.36 to 0.37 s and 0.37 to 0.38 s, with an unchanged command. Peak memory of the
analyzer process was the same. The number of decodes is the same.

Not run: the full suite. The Active Message publication tests cannot run in the test sandbox (known); that worker calls the same
`analyze_one_track` as the tested callers.

## Expected release

No migration, static files, dependencies, systemd, timer or protected updater change. Restart Gunicorn and the Active Message
worker; the operator restarts the Aircheck recorder when it is idle. The engine only reads caches, so it needs no restart.
Until a service is restarted it stores attenuated, unmarked envelopes, which Repick then recognizes.

## Existing Tracks

Nothing is reanalyzed or queued. Repick corrects an affected Track that has a tail table; Reanalyze Track corrects any.

## WRJE inventory (optional, read-only, decodes nothing, prints counts only)

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' nice -n 19 ./venv/bin/python -B manage.py shell -v 0 <<'EOF'
import json
from collections import Counter
from library.models import Track
count = Counter()
print("tracks", Track.objects.count(), "| recorded as stereo", Track.objects.filter(channels=2).count())
for path, channels, form, kind in Track.objects.exclude(channels__gte=2).values_list("waveform_path", "channels", "format", "category__kind__code"):
    try:
        payload = json.load(open(path))
        tail = payload.get("tail") or {}
        source = tail.get("source_channels", "unknown")
        envelope = "D4-P" if "envelope_method" in (payload.get("analysis") or {}) else "legacy"
        if "envelope_gain" in tail: envelope += " corrected"
    except Exception:
        source = envelope = "no waveform"
    count[f"recorded channels {channels}, analyzed as {source}, {envelope} envelope, {form}, {kind}"] += 1
for name, number in sorted(count.items()): print(number, name)
EOF
```
