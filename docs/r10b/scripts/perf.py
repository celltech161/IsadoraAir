"""One measurement per process: ``perf.py released|prototype|inspect|md5|flac FILE``. Prints one JSON line."""
import json
import os
import resource
import subprocess
import sys
import time

from common import POINTS, RATE, WINDOW, audio_identity, sa
import format_aware as fa
import native_md5
from library.services import media_integrity as mi

what, path = sys.argv[1:]
sa._StereoWindows(RATE, WINDOW, POINTS)                                 # numpy is loaded before the clock starts
audio_identity.decoder_version()
witness, counted = audio_identity.stat_source(path), fa.Counted()


def cpu():
    return sum(u.ru_utime + u.ru_stime for u in map(resource.getrusage, (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)))


def released():
    try:
        return "passed" if sa.analyze(path, witness, RATE, WINDOW, POINTS) else ""
    except sa.AnalysisFailed as exc:
        return exc.code


began, used, answer = time.monotonic(), cpu(), ""
if what == "released":
    with fa._tools(counted=counted):
        answer = released()
elif what == "prototype":
    answer = fa.analyze(path, witness, RATE, WINDOW, POINTS, counted=counted)[1].outcome
elif what == "inspect":
    answer = mi.inspect(path).method
elif what == "md5":
    with open(path, "rb") as handle:
        bits = mi.structure(handle.fileno()).facts["bits"]
    with native_md5.applied(bits):
        answer = released()
elif what == "flac":
    answer = subprocess.run(["flac", "-t", "-s", path]).returncode
print(json.dumps({"what": what, "file": os.path.basename(path), "answer": answer, "wall": round(time.monotonic() - began, 3),
                  "cpu": round(cpu() - used, 3), "programs": counted.programs,
                  "peak_mb": [resource.getrusage(w).ru_maxrss // 1024 for w in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]}))
