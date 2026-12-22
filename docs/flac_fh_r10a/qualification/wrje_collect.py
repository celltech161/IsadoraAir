"""PROTOTYPE.  One bounded, read-only sample of WRJE's strict failures (not a census).

Reads the finished census (latest-review.csv).  To tell Lyrics3, APEv2 and ID3-only files apart it reads the last 8 KB
of at most ``--screen`` failing MPEG files, in random order, and only until each group is full.  At most ``--limit``
files are then inspected, one at a time, the groups taking turns, so that a stopped run is still balanced.

``--minutes`` covers everything.  Each file's subprocesses get only the time that is left (at most ``--per-file``
seconds) and are killed at the end of it.  The report is saved after every file.

The report holds Track IDs, group names, format names, sizes, counts and finding codes.  No path, title, artist, tag
content, checksum or audio: every value is written by ``entry_of`` or ``message``.  No database is opened.
"""
import argparse
import collections
import csv
import json
import os
import random
import re
import signal
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
from media_inspect import audio_identity, inspect  # noqa: E402

#: group: share of the sample
SHARES = {"id3_only": 0.35, "lyrics3": 0.20, "apev2": 0.15, "text": 0.10, "artwork": 0.10, "other": 0.10}
TAIL = 8192
WORDS = set("""a after and allocation at audio backstep before big_values bits block bom buffer channel channels coding codec
config configuration contains corrupt could data decode decoded decoder decoding detected does element end error exhausted
failed field fields file for format found frame frames from getbits has header huffman id3 id3v2 in incomplete incorrect index
input inside invalid is layer layout length map mismatch missing more new no not of only output overread packet partition
processing read reading reserved residual sample samples scale scalefactor seek size skipped stream sync tag text than the
time timestamp timestamps to too truncated type unable unexpected unknown unspecified unsupported value values version
when while with wrong zero comment app exif tiff huff table overflow underflow side info mode part2_3 region cleanly""".split())
COMPONENTS = {"mp3float", "mp3", "mp2", "mp2float", "mp1", "aac", "flac", "mjpeg", "png", "mov", "wav", "alac", "vorbis", "in", "aist"}


def message(text):
    """A decoder message with every word that is not a known decoder word replaced by "_"."""
    out = re.sub(r"0x[0-9a-fA-F]+", "", str(text))[:400]
    out = re.sub(r"(['\"]).*", "_", out, flags=re.S)
    out = re.sub(r"\S*/\S*", "_", out)
    words = re.findall(r"[A-Za-z][A-Za-z0-9_]*|\[|\]", out)
    kept = [w if w in "[]" or w.lower() in WORDS or w.lower() in COMPONENTS else "_" for w in words]
    return re.sub(r"(_ ?)+", "_ ", " ".join(kept)).strip()[:160]


def family(row):
    reason = row["strict_reason"] or row["probe_reason"]
    if re.search(r"mjpeg|\[png|EXIF|TIFF|APP fields", reason, re.I):
        return "artwork"
    if "BOM" in reason:
        return "text"
    return "mpeg" if row["codec"] in ("mp1", "mp2", "mp3") else "other"


def signature(path):
    """Which old tag a file seems to carry, from its last 8 KB: a way to choose files, not a finding."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        size = os.fstat(fd).st_size
        tail, head = os.pread(fd, TAIL, max(0, size - TAIL)), os.pread(fd, 3, 0)
    except OSError:
        return None
    finally:
        os.close(fd)
    if b"LYRICS200" in tail or b"LYRICSEND" in tail or b"LYRICSBEGIN" in tail:
        return "lyrics3"
    if b"APETAGEX" in tail:
        return "apev2"
    return "id3_only" if head == b"ID3" or tail[-128:-125] == b"TAG" else "other"


def number(value):
    return value if type(value) in (int, float) else None


def entry_of(track, group, row, found):
    """Only listed fields, each one a number, a word of our own, or a cleaned decoder message."""
    shape, partial = found.get("structure", {}), found.get("structure", {}).get("partial_frame") or {}
    regions = shape.get("regions", ())
    return {"track": track, "stratum": group, "result": found["status"],
            "codec": row["codec"] if re.fullmatch(r"[a-z0-9_]{1,16}", row["codec"]) else "",
            "census_message": message(row["strict_reason"] or row["probe_reason"]),
            "message_now": message(found.get("strict", {}).get("reason", "")),
            "strict_now": found.get("strict", {}).get("verified"), "kind": shape.get("kind"),
            "completeness": found.get("completeness", {}).get("status"), "basis": found.get("completeness", {}).get("basis"),
            "method": found.get("verification", {}).get("method"), "range_decodes": found.get("range_decodes"),
            "findings": [f["code"] for f in found["findings"]],
            "regions": [["before" if offset < shape.get("first_frame", shape.get("frames_start", 0)) else "after", name, number(size), status]
                        for name, offset, size, status in regions],
            "gaps": len(shape.get("gaps") or ()), "partial_frame": [number(partial.get("has")), number(partial.get("needs"))] if partial else None,
            **{k: number(shape.get(k)) for k in ("frames", "declared_frames", "layer", "rate", "channels")},
            "seconds": {k: number(v) for k, v in found["cost"].items()}}


def save(path, report):
    """Whole or not at all."""
    summary = {}
    for name in SHARES:
        summary[name] = collections.Counter(
            f"{e.get('completeness')}/{e.get('method')}" if e["result"] == "inspected" else e["result"]
            for e in report["files"] if e["stratum"] == name)
    report["summary"] = summary
    temporary = path.with_name(path.name + ".part")
    temporary.write_text(json.dumps(report, indent=1) + "\n")
    os.replace(temporary, path)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--census", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="must not exist yet")
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--screen", type=int, default=1500, help="most files whose last 8 KB are read")
    parser.add_argument("--minutes", type=float, default=30)
    parser.add_argument("--per-file", type=float, default=180, help="seconds")
    parser.add_argument("--pause", type=float, default=1.0, help="seconds of rest after each file")
    args = parser.parse_args()
    end = time.monotonic() + args.minutes * 60
    if not 1 <= args.limit <= 400 or not 0 <= args.screen <= 2000 or not 0 < args.minutes <= 60:
        parser.error("limit 1 to 400, screen 0 to 2000, minutes up to 60")
    if args.output.exists():
        parser.error("the output file exists already; choose another name")
    os.umask(0o077)
    os.nice(19)

    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    families, rng = collections.defaultdict(list), random.Random(170)
    with open(args.census, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            if row["strict_status"] == "failed":
                families[family(row)].append(row)
    report = {"schema": 2, "finished": False, "decoder": audio_identity.decoder_version(),
              "failures_in_census": {k: len(v) for k, v in families.items()}, "files": []}
    try:
        quota = {name: max(1, round(args.limit * share)) for name, share in SHARES.items()}
        groups = {name: rng.sample(families[name], min(len(families[name]), quota[name])) for name in ("text", "artwork", "other")}
        groups.update({name: [] for name in ("id3_only", "lyrics3", "apev2")})
        spare, seen = [], collections.Counter()
        for row in rng.sample(families["mpeg"], min(len(families["mpeg"]), args.screen)):
            if time.monotonic() > end or all(len(groups[n]) >= quota[n] for n in ("id3_only", "lyrics3", "apev2")):
                break
            name = signature(row["filepath"])
            seen[name or "unreadable"] += 1
            if name == "other":                 # no known signature: rare, so always taken
                groups["other"].insert(0, row)
            elif name and len(groups[name]) < quota[name]:
                groups[name].append(row)
            elif name == "id3_only":
                spare.append(row)
        report["mpeg_screened"] = dict(seen)
        # places that a small group could not fill go to the unexplained one
        free = args.limit - sum(map(len, groups.values()))
        groups["id3_only"] += spare[:max(0, free)]
        report["chosen"] = {k: len(v) for k, v in groups.items()}
        order = [(name, rows[turn]) for turn in range(max(map(len, groups.values()), default=0))
                 for name, rows in groups.items() if turn < len(rows)][:args.limit]
        save(args.output, report)
        for count, (name, row) in enumerate(order, 1):
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError
            track = int(row["track_id"])
            witness, now = json.loads(row["source_witness"] or "{}"), audio_identity.stat_source(row["filepath"])
            if now is None or any(witness.get(k) != now[k] for k in ("size", "mtime_ns")):
                found = {"status": "changed_or_missing_since_census", "findings": [], "cost": {}}
            else:
                found = inspect(row["filepath"], timeout=min(left, args.per_file))
            report["files"].append(entry_of(str(track), name, row, found))
            save(args.output, report)
            if count % 20 == 0:
                print(f"{count} of {len(order)}", flush=True)
            time.sleep(max(0, min(args.pause, end - time.monotonic())))
        if time.monotonic() > end and len(report["files"]) < len(order) or \
                report["files"] and report["files"][-1]["result"] == "time_limit" and time.monotonic() > end:
            raise TimeoutError
        report["finished"] = True
    except TimeoutError:
        report["stopped"] = "time limit"
    except KeyboardInterrupt:
        report["stopped"] = "interrupted"
    print(json.dumps(save(args.output, report), indent=1))


if __name__ == "__main__":
    main()
