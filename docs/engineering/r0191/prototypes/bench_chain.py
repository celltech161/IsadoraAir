"""Shipped against prototype on the real chain: equal results, cost of each.
bench_chain.py <checkout> <git-dir> <tip> <installed> <target> [--prototype-only]. Reads only."""
import collections, dataclasses, json, resource, sys, time
from pathlib import Path
checkout, gitdir, tip, installed, target = sys.argv[1:6]
sys.path[:0] = [checkout + "/deploy/updater_runtime", str(Path(__file__).parent)]
from isadoraair_updater import release
from isadoraair_updater.process import CommandRunner
from chain_single_pass import SinglePassRepository

class Counting(CommandRunner):
    n = 0
    def run(self, *a, **k):
        self.n += 1
        return super().run(*a, **k)
def cpu():
    return sum(getattr(resource.getrusage(w), f) for w in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN) for f in ("ru_utime", "ru_stime"))
out, plans, chains = {}, {}, {}
for name, cls in (("shipped", release.TrustedRepository), ("prototype", SinglePassRepository)):
    if name == "shipped" and "--prototype-only" in sys.argv: continue
    runner = Counting(); repo = cls(Path(gitdir), "unused", "main", runner)
    row = {}
    for step in ("load_chain", "derive_plan"):
        runner.n, c, s = 0, cpu(), time.perf_counter()
        if step == "load_chain": chains[name] = release.load_chain(repo, tip)
        else: plans[name] = release.derive_plan(repo, tip, installed, target)
        row[step] = {"wall_s": round(time.perf_counter() - s, 3), "cpu_s": round(cpu() - c, 3), "processes": runner.n}
    row["fallbacks"] = getattr(repo, "fallbacks", None)
    out[name] = row
out["releases"] = len(chains["prototype"]); out["fingerprint"] = plans["prototype"].fingerprint
if "shipped" in chains:
    out["same_chain"] = [dataclasses.astuple(e) for e in chains["shipped"]] == [dataclasses.astuple(e) for e in chains["prototype"]]
    out["same_plan"] = plans["shipped"] == plans["prototype"]
out["max_rss_mb"] = {"self": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024, "largest_child": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024}
print(json.dumps(out, indent=1))
