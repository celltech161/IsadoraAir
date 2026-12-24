"""Real files, read-only: ``real.py OUT.json strict|range FILE...``

``range``: files that the released D4-P refuses. ``strict``: files that it accepts; the prototype must give the same result.
With REFERENCE=<folder>, FILE's intact counterpart of the same name there is analyzed, too, and compared."""
import json
import os
import sys
from collections import Counter
from pathlib import Path

from common import POINTS, RATE, WINDOW, audio_identity, measures, strict
import format_aware as fa

out, kind, reference, rows = sys.argv[1], sys.argv[2], os.environ.get("REFERENCE"), []
for number, name in enumerate(sys.argv[3:]):
    path = Path(name)
    before = audio_identity.stat_source(path)
    released, code = strict(path)
    counted = fa.Counted()
    result, v = fa.analyze(str(path), before, RATE, WINDOW, POINTS, counted=counted)
    row = {"n": number, "suffix": path.suffix, "released": code or "passed", "outcome": v.outcome, "completeness": v.completeness,
           "programs": dict(Counter(counted.programs)), "untouched": before == audio_identity.stat_source(path)}
    if kind == "strict":
        row["identical"] = result is not None and measures(result) == measures(released) and result.identity == released.identity
    elif reference and result:
        intact, _ = strict(Path(reference) / path.name)
        a, b = measures(result), measures(intact)
        row["different from the intact file"] = [key for key in a if a[key] != b[key]]
    rows.append(row)
json.dump(rows, open(out, "w"), indent=1)
print(len(rows), Counter((r["released"], r["outcome"], r["completeness"]) for r in rows),
      Counter(str(r.get("identical", r.get("different from the intact file"))) for r in rows), "untouched", all(r["untouched"] for r in rows))
