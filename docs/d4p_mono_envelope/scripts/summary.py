"""summary.py ROWS.jsonl: how far the correction moves Cue In and Next Start, and whether anything else changed."""
import json, sys
from statistics import median

rows = [json.loads(line) for line in open(sys.argv[1])]
good = [r for r in rows if "error" not in r]
print(len(rows), "rows;", len(rows) - len(good), "errors:", [(r["id"], r["error"]) for r in rows if "error" in r])


def spread(values):
    values = sorted(values)
    at = lambda q: values[min(len(values) - 1, round(q * (len(values) - 1)))]
    return f"median {median(values):.3f}  p90 {at(.9):.3f}  p95 {at(.95):.3f}  max {values[-1]:.3f}  changed {sum(v > 1e-9 for v in values)}/{len(values)}"


def block(title, chosen):
    if chosen:
        print(f"\n{title}: {len(chosen)}")
        print("  Next Start later by  ", spread([r["fixed"][0] - r["current"][0] for r in chosen]))
        print("  Cue In earlier by    ", spread([r["current"][1] - r["fixed"][1] for r in chosen]))
        print("  identity same", all(r["same_identity"] for r in chosen), " Cue Out table same", all(r["same_tail"] for r in chosen),
              " bit-identical to native", sum(r["fixed_is_native"] for r in chosen),
              " old envelope with shifted thresholds agrees", sum(r["shifted"] == r["fixed"] for r in chosen),
              " display change max", max(r["display_change"] for r in chosen))


mono = [r for r in good if r["channels"] == 1]
block("real mono", [r for r in mono if r["group"] == "real mono"])
block("simulated mono, all", [r for r in mono if r["group"].startswith("sim")])
for group in sorted({r["group"] for r in mono if r["group"].startswith("sim")}):
    block(group, [r for r in mono if r["group"] == group])
other = [r for r in good if r["channels"] != 1]
print("\nnot mono:", len(other), " result unchanged:", sum(r["same_result"] for r in other))
devs = [r["current_dev"] for r in mono if r["current_dev"]]
print("current deviation: medians", min(d[0] for d in devs), "to", max(d[0] for d in devs), " extremes", min(d[1] for d in devs), max(d[2] for d in devs))
print("strategies", {s: sum(r["strategy"] == s for r in mono) for s in {r["strategy"] for r in mono}}, " numeric peak max", max(r["numeric_peak"] for r in mono))
