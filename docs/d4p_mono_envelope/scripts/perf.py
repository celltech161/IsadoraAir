"""perf.py FILE...: r0180 against the prototype, alternating, one at a time. Wall and CPU seconds (with ffmpeg) are medians."""
import resource, sys, time
from statistics import median
from unittest import mock
from compare import POINTS, RATE, WINDOW, audio_identity, sa, unity_mono
from contextlib import nullcontext


def cpu():
    return sum(u.ru_utime + u.ru_stime for u in map(resource.getrusage, (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)))


for number, path in enumerate(sys.argv[1:], 1):
    taken = {"r0180": [], "prototype": []}
    launches = {}
    for turn in range(8):
        for name in (list(taken) if turn % 2 else list(taken)[::-1]):
            popen = mock.Mock(side_effect=sa.subprocess.Popen)
            with unity_mono.applied() if name == "prototype" else nullcontext(), mock.patch.object(sa.subprocess, "Popen", popen):
                wall, used = time.perf_counter(), cpu()
                result = sa.analyze(path, audio_identity.stat_source(path), RATE, WINDOW, POINTS)
                taken[name].append((time.perf_counter() - wall, cpu() - used))
            launches[name] = popen.call_count
    print(f"file {number}: {sa.audio_seconds(result.identity):.0f} s, {result.tail['source_channels']} ch, {result.strategy}: " + "; ".join(
        f"{name} wall {median(w for w, _ in t):.3f} cpu {median(c for _, c in t):.3f} launches {launches[name]}" for name, t in taken.items()))
print("peak MB: this process", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024, " largest child", resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024)
