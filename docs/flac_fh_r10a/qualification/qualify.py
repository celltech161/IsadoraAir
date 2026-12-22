"""PROTOTYPE.  Runs the fixture corpus and the staged repairs; prints a table and writes results.json.

    python qualify.py OUTPUT.json          (scratch folders are private and removed)
"""
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True
from media_inspect import AUDIO_FINDINGS, DOUBTS, audio_identity, inspect, strict  # noqa: E402
import fixtures  # noqa: E402
from stage_repair import stage  # noqa: E402

failures = []


def check(name, holds, detail=""):
    if not holds:
        failures.append(f"{name}: {detail}")
    return holds


def verdict(report):
    if report.get("status") != "inspected":
        return report.get("status")
    return report["completeness"]["status"] + "/" + report["verification"]["method"].replace("strict_", "").replace("audio_", "")


#: Fixtures whose audio is not the base file's.
CHANGED = ("control", "NOT DETECTABLE", "missing", "removed", "joined", "more frames", "between Lyrics3", "over 12")


def tolerant(path):
    """What FFmpeg makes of the file when errors are ignored: for comparison only."""
    try:
        rate = audio_identity._probe_rate(str(path), time.monotonic() + 60)
    except audio_identity.IdentityUnavailable:
        return None
    identity, _line, status = strict(str(path), (), rate, tolerant=True)
    return {"exit": status, "frames": identity["frames"], "sha256": identity["sha256"][:12]} if identity else {"exit": status}


def collector(folder, scratch, cases):
    """The WRJE collector on fixtures: strata, privacy, budget, partial results."""
    media = scratch / "PRIVATEPATH"
    media.mkdir()
    columns = ["track_id", "artist", "title", "filepath", "strict_status", "strict_reason", "probe_reason", "codec", "source_witness"]
    reasons = {"bom.mp3": "Incorrect BOM value", "bad-art.mp3": "[mjpeg @ 0x1] unable to decode APP fields", "aac-front-cut.m4a": "[aac @ 0x1] corrupt",
               "flac-id3-tail.flac": "[flac @ 0x1] invalid sync code"}
    names = ["lyrics3v2.mp3", "lyrics3v1.mp3", "apev2-no-header.mp3", "junk-lead.mp3", "hole.mp3", "zeros-then-data.mp3",
             "cut-lyrics.mp3", *reasons]
    with open(scratch / "census.csv", "w", newline="") as handle:
        rows = csv.DictWriter(handle, columns)
        rows.writeheader()
        for number, name in enumerate(names):
            path = media / f"PRIVATENAME-{name}"
            path.write_bytes((folder / name).read_bytes())
            rows.writerow({"track_id": number, "artist": "PRIVATEARTIST", "title": "PRIVATETITLE", "filepath": path, "strict_status": "failed",
                           "strict_reason": reasons.get(name, "[mp3float @ 0x1] Header missing") + f" 'PRIVATEVALUE' in {path}",
                           "codec": "aac" if name.endswith("m4a") else "flac" if name.endswith("flac") else "mp3",
                           "source_witness": json.dumps(audio_identity.stat_source(path))})

    def run(output, *options, path=None):
        began = time.monotonic()
        done = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("wrje_collect.py")), "--census", str(scratch / "census.csv"),
                               "--output", str(scratch / output), "--pause", "0", *options], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PATH": f"{path}:{os.environ['PATH']}" if path else os.environ["PATH"]})
        text = (scratch / output).read_text() if (scratch / output).exists() else "{}"
        return done, text, time.monotonic() - began
    done, text, _seconds = run("report.json", "--limit", "60")
    report = json.loads(text)
    check("collector", done.returncode == 0 and report.get("finished"), done.stderr[-400:])
    check("collector", len(report.get("files", ())) == len(names), f"{len(report.get('files', ()))} files")
    strata = {e["track"]: e["stratum"] for e in report["files"]}
    for name, stratum in (("lyrics3v2.mp3", "lyrics3"), ("lyrics3v1.mp3", "lyrics3"), ("apev2-no-header.mp3", "apev2"), ("hole.mp3", "id3_only"),
                          ("bom.mp3", "text"), ("bad-art.mp3", "artwork"), ("aac-front-cut.m4a", "other"), ("flac-id3-tail.flac", "other")):
        check("collector", strata.get(str(names.index(name))) == stratum, f"{name}: {strata.get(str(names.index(name)))}")
    for entry in report["files"]:
        want = cases[names[int(entry["track"])]][0]
        check("collector", f"{entry['completeness']}/{entry['method']}".replace("strict_audio_", "").replace("strict_", "") == want, f"{entry} {want}")
    for private in ("PRIVATE", "Fixture", "Artist", "some words", "la la", "unknown leading", str(scratch), "sha256", ".mp3"):
        check("collector privacy", private not in text + done.stdout, private)
    check("collector", run("report.json")[0].returncode != 0 and (scratch / "report.json").read_text() == text, "an earlier report was overwritten")
    # A decoder that hangs after its first runs: the budget still holds and the finished files are kept.
    stub = scratch / "stub"
    stub.mkdir()
    (stub / "ffmpeg").write_text(f"""#!/bin/sh
case "$*" in *-version*) exec {shutil.which('ffmpeg')} "$@";; esac
echo x >> {scratch}/calls
[ $(wc -l < {scratch}/calls) -gt 4 ] && exec sleep 50
exec {shutil.which('ffmpeg')} "$@"
""")
    (stub / "ffmpeg").chmod(0o755)
    done, text, seconds = run("partial.json", "--minutes", "0.1", path=stub)
    report = json.loads(text)
    check("collector budget", seconds < 10, f"{seconds:.1f} s for a budget of 6 s")
    check("collector budget", not report.get("finished") and report.get("stopped") == "time limit", f"{report.get('stopped')} {done.stderr[-300:]}")
    good = [e for e in report.get("files", ()) if e["result"] == "inspected"]
    check("collector budget", 1 <= len(good) < len(names), f"{len(good)} results kept")
    check("collector budget", all(e.get("completeness") for e in good), "a stopped file has a verdict")


def main():
    os.umask(0o077)
    results = {"decoder": audio_identity.decoder_version(), "corpus": {}, "repairs": {}}
    with tempfile.TemporaryDirectory(prefix="flac-fh-") as scratch:
        folder, stages = Path(scratch) / "fixtures", Path(scratch) / "stages"
        folder.mkdir(), stages.mkdir()
        cases = fixtures.build(folder)
        base = audio_identity.compute(folder / "base.mp3")
        native = audio_identity.compute(folder / "clean.flac")
        for name, (expected, codes, truth) in cases.items():
            before = audio_identity.stat_source(folder / name)
            report = inspect(folder / name)
            found = [f["code"] for f in report["findings"]]
            got, shape = verdict(report), report.get("structure", {})
            check(name, got == expected, f"expected {expected}, got {got} {found}")
            check(name, set(codes) <= set(found), f"missing {set(codes) - set(found)}")
            check(name, before == audio_identity.stat_source(folder / name), "the input changed")
            known = base if name.endswith(".mp3") or name == "mp3-named.flac" else native
            seen = report.get("range_identity") or report.get("file_identity")
            if got.startswith(("complete", "no_loss")) and not any(word in truth for word in CHANGED):
                check(name, seen and seen["sha256"] == known["sha256"], "not the samples of the undamaged original")
            if shape.get("kind") == "mpeg":     # every byte is audio or in exactly one region
                covered = shape["frames_end"] - shape["first_frame"] + sum(region[2] for region in shape["regions"])
                check(name, covered == before["size"], f"{covered} of {before['size']} bytes accounted for")
            check(name, not (got.endswith("/range") and set(found) & (AUDIO_FINDINGS | DOUBTS)), "range despite doubt")
            results["corpus"][name] = {
                "truth": truth, "strict_today": report.get("strict", {}).get("verified"),
                "strict_reason": report.get("strict", {}).get("reason", "").split("] ")[-1][:90], "tolerant": tolerant(folder / name),
                "known_frames": known["frames"] if "control" not in truth else None,
                "verdict": got, "basis": report.get("completeness", {}).get("basis"), "findings": found,
                "repair": report.get("repair", {}).get("operation"), "frames": seen["frames"] if seen else None}
        # ---- staged repairs and refusals
        def repair(label, name, operation, expected, **options):
            target = stages / label
            target.mkdir()
            evidence = stage(folder / name, target, operation, **options)
            check(label, evidence["result"] == expected, json.dumps(evidence)[:600])
            left = [p.name for p in target.iterdir() if p.name.endswith(".staged")]
            check(label, bool(left) == (expected == "verified_lossless"), f"stage left: {left}")
            results["repairs"][label] = evidence
            return target / f"{name}.staged"
        for name in ("flac-id3-both.flac", "flac-id3-lead.flac", "flac-id3-tail.flac", "flac-id3-no-md5.flac"):
            repair(f"unwrap needs a decision: {name}", name, "unwrap_flac", "refused")
            out = repair(f"unwrap: {name}", name, "unwrap_flac", "verified_lossless", accept_metadata_loss=True)
            if "no-md5" not in name and out.exists():
                check(name, out.read_bytes() == (folder / "clean.flac").read_bytes(), "not the original native file")
        out = repair("artwork", "flac-app-art.flac", "replace_artwork", "verified_lossless")
        if out.exists():
            from mutagen.flac import FLAC
            old, new = FLAC(folder / "flac-app-art.flac"), FLAC(out)
            check("artwork", dict(old.tags) == dict(new.tags), "tags differ")
            check("artwork", [(p.type, p.desc) for p in old.pictures] == [(p.type, p.desc) for p in new.pictures], "roles differ")
            check("artwork", old.pictures[1].data == new.pictures[1].data, "the valid picture changed")
            check("artwork", new.pictures[0].mime == "image/png", "not a PNG")
            check("artwork", inspect(out)["strict"]["verified"], "still refused by the strict decoder")
        for label, name, operation in (("unreadable artwork", "flac-cut-art.flac", "replace_artwork"),
                                       ("not an image", "flac-noise-art.flac", "replace_artwork"),
                                       ("valid artwork", "flac-good-art.flac", "replace_artwork"),
                                       ("damaged audio", "flac-damaged-wrapped.flac", "unwrap_flac"),
                                       ("wrong MD5", "flac-wrong-md5-wrapped.flac", "unwrap_flac"),
                                       ("not FLAC", "lyrics3v2.mp3", "unwrap_flac"), ("clean", "clean.flac", "unwrap_flac"),
                                       ("missing", "no-such-file.flac", "unwrap_flac")):
            repair(f"refused: {label}", name, operation, "refused", accept_metadata_loss=True)
        repair("refused: no scratch space", "flac-id3-both.flac", "unwrap_flac", "refused", accept_metadata_loss=True, reserve=1 << 60)

        def spoil(staged):
            data = bytearray(staged.read_bytes())
            data[-500] ^= 1
            staged.write_bytes(data)
        repair("refused: bad stage", "flac-id3-both.flac", "unwrap_flac", "refused", accept_metadata_loss=True, before_verify=spoil)
        moving = folder / "moving.flac"
        moving.write_bytes((folder / "flac-id3-both.flac").read_bytes())
        repair("refused: source changed", "moving.flac", "unwrap_flac", "refused", accept_metadata_loss=True,
               before_verify=lambda staged: os.utime(moving, (1, 1)))
        # B4: names already taken in the staging folder survive a second attempt, byte for byte
        for taken in ("staged", "foreign.bin"):
            target = stages / f"collision-{taken}"
            target.mkdir()
            (target / f"flac-id3-both.flac.{taken}").write_bytes(b"an earlier stage")
            evidence = stage(folder / "flac-id3-both.flac", target, "unwrap_flac", accept_metadata_loss=True)
            check(f"collision {taken}", evidence["result"] == "refused", json.dumps(evidence)[:300])
            check(f"collision {taken}", {p.name: p.read_bytes() for p in target.iterdir()} ==
                  {f"flac-id3-both.flac.{taken}": b"an earlier stage"}, "the earlier file was touched")
            results["repairs"][f"refused: name taken ({taken})"] = evidence
        repair("refused: unidentified ID3v2", "flac-id3-bad-frame.flac", "unwrap_flac", "refused", accept_metadata_loss=True)
        locked = folder / "locked.flac"
        locked.write_bytes(b"x")
        locked.chmod(0)
        check("unreadable input", inspect(locked)["status"] == "operational_failure", "")
        repair("refused: unreadable input", "locked.flac", "unwrap_flac", "refused")
        collector(folder, Path(scratch), cases)
    results["failures"] = failures
    if len(sys.argv) > 1:
        Path(sys.argv[1]).write_text(json.dumps(results, indent=1, default=str) + "\n")
    for name, r in results["corpus"].items():
        t = r["tolerant"] or {}
        print(f"{name:30} strict {'pass' if r['strict_today'] else 'FAIL':4}  tolerant {str(t.get('frames')):>8}  "
              f"known {str(r['known_frames']):>7}  {r['verdict']:27} {', '.join(r['findings'])}")
    for name, r in results["repairs"].items():
        print(f"{name:45} {r['result']:18} {r.get('reason', '')[:110]}")
    print(f"\n{len(results['corpus'])} fixtures, {len(results['repairs'])} repair cases, {len(failures)} unexpected")
    print("\n".join(failures))
    return bool(failures)


if __name__ == "__main__":
    sys.exit(main())
