"""Would code that is still r0180 accept a corrected mono waveform? Compares the two ways to mark it."""
import copy, tempfile
from pathlib import Path
import numpy as np
from compare import POINTS, RATE, WINDOW, audio_identity, cue_out, sa, unity_mono
from fixtures import SR, quiet, tone, write
from library.services import cue_markers, waveform_cache as wc

with tempfile.TemporaryDirectory(prefix="mono-compat-") as folder:
    path = Path(folder) / "a.flac"
    write(path, np.concatenate([tone(6, -15), quiet(3)]), SR)
    witness = audio_identity.stat_source(path)
    with unity_mono.applied():
        r = sa.analyze(str(path), witness, RATE, WINDOW, POINTS)
base = wc.build_payload(1, identity=r.identity, source=witness, analysis={
    "sample_rate": RATE, "window_seconds": r.window_seconds, "waveform_points": POINTS}, writer="analysis", started_ns=1,
    analysis_duration=r.times[-1], times=r.times, envelope_db=r.envelope_db, samples_left=r.samples_left,
    samples_right=r.samples_right, envelope_method=sa.ENVELOPE_METHOD)
base |= {"tail": r.tail, "marker_revision": 0, "markers": dict.fromkeys(cue_markers.MARKERS)}
marked, renamed = copy.deepcopy(base), copy.deepcopy(base)
marked["tail"]["envelope_gain"] = "unity"
renamed["analysis"]["envelope_method"] = "stereo_m2_v2"
for name, payload in (("unmarked", base), ("mark in the tail table", marked), ("new envelope method name", renamed)):
    verdict = wc.check_payload(payload, 1)
    print(f"{name}: r0180 says {'well formed' if verdict is None else verdict.status + ': ' + verdict.reason};",
          "Cue Out", cue_out.propose(payload["tail"], r.identity, "threshold", -90) if cue_out.usable(payload["tail"], r.identity) else "unusable")
