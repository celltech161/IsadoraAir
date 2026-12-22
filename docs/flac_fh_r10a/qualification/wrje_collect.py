"""PROTOTYPE.  One bounded, read-only sample of WRJE's strict failures (not a census).

Reads the finished census (latest-review.csv) and at most ``--limit`` media files, one at a time.  Writes one JSON
report to ``--output``: Track IDs, byte counts and finding codes; no titles, artists, paths, tags or audio.  Opens no
database and changes nothing.  It stops by itself at the limit or after ``--minutes``.
"""
import argparse
import collections
import csv
import json
import os
import random
import re
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
from media_inspect import audio_identity, inspect  # noqa: E402

FAMILIES = (("mpeg", re.compile(r"Header missing|backstep|Invalid data|overread|big_values", re.I), 0.70),
            ("text", re.compile(r"BOM", re.I), 0.08), ("artwork", re.compile(r"mjpeg|png|APP fields|EXIF|TIFF", re.I), 0.10),
            ("other", re.compile(""), 0.12))


def family(reason):
    if re.search(r"mjpeg|\[png|EXIF|TIFF", reason, re.I):
        return "artwork"
    return next(name for name, pattern, _share in FAMILIES if pattern.search(reason))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--census", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--minutes", type=float, default=30)
    parser.add_argument("--pause", type=float, default=1.0, help="seconds of rest after each file")
    args = parser.parse_args()
    if not 1 <= args.limit <= 400:
        parser.error("the limit must be from 1 to 400")
    os.umask(0o077)
    os.nice(19)
    pools = collections.defaultdict(list)
    with open(args.census, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            if row["strict_status"] not in ("pass", ""):
                pools[family(row["strict_reason"] or row["probe_reason"])].append(row)
    chosen, rng = [], random.Random(170)
    for name, _pattern, share in FAMILIES:
        chosen += [(name, row) for row in rng.sample(pools[name], min(len(pools[name]), max(1, round(args.limit * share))))]
    rng.shuffle(chosen)
    report = {"schema": 1, "decoder": audio_identity.decoder_version(), "failures_in_census": {k: len(v) for k, v in pools.items()},
              "files": []}
    end = time.monotonic() + args.minutes * 60
    for number, (name, row) in enumerate(chosen, 1):
        if time.monotonic() > end:
            report["stopped"] = "time limit"
            break
        witness, now = json.loads(row["source_witness"] or "{}"), audio_identity.stat_source(row["filepath"])
        entry = {"track": row["track_id"], "family": name, "codec": row["codec"], "reason": re.sub(r"0x[0-9a-f]+", "", row["strict_reason"])[-90:]}
        if now is None or any(witness.get(k) != now[k] for k in ("size", "mtime_ns")):
            entry["result"] = "changed or missing since the census"
        else:
            found = inspect(row["filepath"], timeout=600)
            shape = found.get("structure", {})
            entry.update(result=found["status"], findings=[f["code"] for f in found["findings"]], audio=found.get("audio"),
                         trailing=[[n, size] for n, _o, size in shape.get("trailing", ())],
                         leading=[[n, size] for n, _o, size in shape.get("leading", ())], size=now["size"], cost=found["cost"],
                         **{k: shape.get(k) for k in ("kind", "frames", "declared_frames", "partial_frame", "layer", "rate", "channels")},
                         gaps=len(shape.get("gaps") or ()))
            rest = [f["detail"] for f in found["findings"] if f["code"].startswith(("unrecognized", "unparsed", "padding"))]
            if rest:
                entry["rest"] = rest[0][:60]
            time.sleep(args.pause)
        report["files"].append(entry)
        if number % 20 == 0:
            print(f"{number} of {len(chosen)}", flush=True)
    report["summary"] = {k: collections.Counter(
        (e.get("audio") or {}).get("proof", e["result"]) + (":" + "+".join(e.get("findings", ())) if e.get("findings") else "")
        for e in report["files"] if e["family"] == k) for k in pools}
    args.output.write_text(json.dumps(report, indent=1) + "\n")
    print(json.dumps(report["summary"], indent=1))


if __name__ == "__main__":
    main()
