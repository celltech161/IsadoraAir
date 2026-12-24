"""Real files, read-only: ``real.py OUT.json FILE...``, one line per file: outcome, programs and a digest of every stored
value. Run it with two CHECKOUTs, or on files and their intact counterparts, and compare with ``compare.py``."""
import json
import sys
from pathlib import Path

from common import analyze, audio_identity, measures, programs

rows = []
for number, name in enumerate(sys.argv[2:]):
    path = Path(name)
    before = audio_identity.stat_source(path)
    result, outcome, completeness = analyze(path)
    rows.append({"n": number, "suffix": path.suffix, "outcome": outcome, "completeness": completeness, "programs": list(programs),
                 "measures": result and measures(result), "algorithm": result and result.identity["algorithm"],
                 "untouched": before == audio_identity.stat_source(path)})
json.dump(rows, open(sys.argv[1], "w"), indent=1)
