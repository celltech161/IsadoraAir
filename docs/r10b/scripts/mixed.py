"""Processes of two releases side by side, without a database.

``mixed.py write FOLDER STRICT RANGED``  this checkout analyzes both files and writes FOLDER/1.json and 2.json
``CHECKOUT=<r0181> mixed.py read FOLDER STRICT RANGED``  what the earlier release makes of them
``OLD=<r0181> mixed.py read ...``  this checkout's code in a process that had already loaded r0181's audio_identity, as the
engine has after an update that does not restart it"""
import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

if os.environ.get("OLD"):                       # before anything else imports it
    import library.services                     # noqa: F401 (PYTHONPATH names this checkout)
    spec = importlib.util.spec_from_file_location("library.services.audio_identity",
                                                  Path(os.environ["OLD"]) / "library/services/audio_identity.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["library.services.audio_identity"] = library.services.audio_identity = module
    spec.loader.exec_module(module)
from common import POINTS, RATE, analyze, audio_identity, sa             # noqa: E402
from library.services import cue_markers, playout_end, waveform_cache    # noqa: E402

what, folder, files = sys.argv[1], Path(sys.argv[2]), sys.argv[3:]
for number, path in enumerate(files, 1):
    cache = folder / f"{number}.json"
    if what == "write":
        witness = audio_identity.stat_source(path)
        from library.services import range_analysis
        evidence = {}
        try:
            result = sa.analyze(path, witness, RATE, 0.05, POINTS)
        except sa.AnalysisFailed as exc:
            found = range_analysis.after_refusal(exc, path, witness, RATE, 0.05, POINTS, timeout=600)
            result, evidence = found.result, {"verification": found.verification}
        cache.write_text(json.dumps({**waveform_cache.build_payload(
            number, identity=result.identity, source=witness, writer="analysis", started_ns=time.time_ns(),
            analysis={"sample_rate": RATE, "window_seconds": result.window_seconds, "waveform_points": POINTS},
            analysis_duration=result.times[-1], times=result.times, envelope_db=result.envelope_db,
            samples_left=result.samples_left, samples_right=result.samples_right, envelope_method=sa.ENVELOPE_METHOD),
            "tail": result.tail, "native_flac": getattr(result, "native_flac", None), **evidence, "marker_revision": 0,
            "markers": {name: {"cue_out_seconds": 5.0}.get(name) for name in cue_markers.MARKERS}}))
        continue
    payload = json.loads(cache.read_text())
    revision = ("" if number == 1 else "range:") + payload["audio_identity"]["sha256"]
    track = SimpleNamespace(**{**{name: None for name in cue_markers.MARKERS}, "pk": number, "id": number, "filepath": path,
                               "waveform_path": str(cache), "cue_marker_revision": 0, "cue_out_seconds": 5.0,
                               "duration_seconds": payload["analysis_duration"], "format": Path(path).suffix[1:],
                               "cue_marker_state": {"cue_out_seconds": {"source": "analysis", "protection": "locked",
                                                                        "audio_revision": revision, "approved_at": "x"}}})
    verdict = waveform_cache.validate(track)
    print(number, verdict.status, "trusted", verdict.trusted, "shown", verdict.displayable,
          "installable", waveform_cache.check_payload(payload, number) is None,
          "strict revision", waveform_cache.current_audio_revision(track) is not None, "Cue Out on air",
          playout_end.verdict(track, current_revision=lambda: waveform_cache.current_audio_revision(track)))
