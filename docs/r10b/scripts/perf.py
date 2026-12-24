"""One measurement per process: ``perf.py analyze|inspect FILE`` prints one JSON line. ``analyze`` is the worker's way."""
import json
import os
import resource
import sys
import time

from common import POINTS, RATE, ROOT, WINDOW, analyze, audio_identity, programs, sa
from library.services import media_integrity

what, path = sys.argv[1:]
sa._StereoWindows(RATE, WINDOW, POINTS)                                 # numpy is loaded before the clock starts
audio_identity.decoder_version()


def cpu():
    return sum(u.ru_utime + u.ru_stime for u in map(resource.getrusage, (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)))


began, used = time.monotonic(), cpu()
answer = media_integrity.inspect(path).method if what == "inspect" else analyze(path)[1]
print(json.dumps({"code": ROOT.name, "what": what, "file": os.path.basename(path), "answer": answer,
                  "wall": round(time.monotonic() - began, 3), "cpu": round(cpu() - used, 3), "programs": programs,
                  "peak_mb": [resource.getrusage(w).ru_maxrss // 1024 for w in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]}))
