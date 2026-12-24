"""flac_real.py LIST.json OUT.jsonl LANE LANES: the worker's analysis of real FLACs, read-only. One line per file, by number only.
With CHECKOUT at the earlier release the same lines, without findings: compare "measures"."""
import json
import os
import subprocess
import sys

from common import analyze, audio_identity, measures, programs

listed, out, lane, lanes = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
with open(out, "a") as sink:
    for number, item in enumerate(json.load(open(listed))):
        if number % lanes != lane:
            continue
        before = audio_identity.stat_source(item["path"])
        result, outcome, _ = analyze(item["path"])
        line = {"n": number, "class": item["klass"], "outcome": outcome, "programs": list(programs),
                "measures": measures(result) if result else None}
        found = getattr(result, "native_flac", None)
        if found:
            line |= {name: found[name] for name in ("checksum", "samples", "reason", "bits")} | {"strategy": result.strategy}
            test = subprocess.run(["flac", "-t", "-s", item["path"]], capture_output=True, text=True)
            line |= {"flac_t": test.returncode, "flac_says": test.stderr.strip().splitlines()[-1].split(":", 1)[-1][-90:]
                     if test.returncode and test.stderr.strip() else ""}
        line["untouched"] = before == audio_identity.stat_source(item["path"])
        print(json.dumps(line), file=sink, flush=True)
