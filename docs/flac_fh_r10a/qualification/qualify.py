"""PROTOTYPE.  Runs the fixture corpus and the staged repairs; prints a table and writes results.json.

    python qualify.py OUTPUT.json          (scratch folders are private and removed)
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
from media_inspect import audio_identity, inspect, strict  # noqa: E402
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
    codes = {f["code"] for f in report["findings"]}
    if report["audio"]["complete"]:
        return "complete"
    from media_inspect import AUDIO_FINDINGS
    return "damaged" if codes & AUDIO_FINDINGS else "unproven"


def tolerant(path):
    """What FFmpeg makes of the file when errors are ignored: for comparison only."""
    try:
        rate = audio_identity._probe_rate(str(path), __import__("time").monotonic() + 60)
    except audio_identity.IdentityUnavailable:
        return None
    identity, _line, status = strict(str(path), (), rate, tolerant=True)
    return {"exit": status, "frames": identity["frames"], "sha256": identity["sha256"][:12]} if identity else {"exit": status}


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
            got = verdict(report)
            check(name, got == expected, f"expected {expected}, got {got} {found}")
            check(name, set(codes) <= set(found), f"missing {set(codes) - set(found)}")
            check(name, before == audio_identity.stat_source(folder / name), "the input changed")
            known = base if name.endswith(".mp3") or name == "mp3-named.flac" else native
            seen = report.get("range_identity") or report.get("file_identity")
            if expected == "complete" and "control" not in truth and "frame_count_differs" not in codes and "NOT DETECTABLE" not in truth:
                check(name, seen and seen["sha256"] == known["sha256"], "not the samples of the undamaged original")
            results["corpus"][name] = {
                "truth": truth, "strict_today": report.get("strict", {}).get("verified"),
                "strict_reason": report.get("strict", {}).get("reason", "").split("] ")[-1][:90], "tolerant": tolerant(folder / name),
                "known_frames": known["frames"] if "control" not in truth else None,
                "verdict": got, "proof": report.get("audio", {}).get("proof"), "findings": found,
                "repair": report.get("repair", {}).get("operation"), "frames": seen["frames"] if seen else None}
        # ---- staged repairs and refusals
        plain = {"ID3v2:TIT2": 0}
        del plain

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
        locked = folder / "locked.flac"
        locked.write_bytes(b"x")
        locked.chmod(0)
        check("unreadable input", inspect(locked)["status"] == "operational_failure", "")
        repair("refused: unreadable input", "locked.flac", "unwrap_flac", "refused")
    results["failures"] = failures
    if len(sys.argv) > 1:
        Path(sys.argv[1]).write_text(json.dumps(results, indent=1, default=str) + "\n")
    for name, r in results["corpus"].items():
        t = r["tolerant"] or {}
        print(f"{name:30} strict {'pass' if r['strict_today'] else 'FAIL':4}  tolerant {str(t.get('frames')):>8}  "
              f"known {str(r['known_frames']):>7}  {r['verdict']:9} by {str(r['proof']):19} {', '.join(r['findings'])}")
    for name, r in results["repairs"].items():
        print(f"{name:45} {r['result']:18} {r.get('reason', '')[:110]}")
    print(f"\n{len(results['corpus'])} fixtures, {len(results['repairs'])} repair cases, {len(failures)} unexpected")
    print("\n".join(failures))
    return bool(failures)


if __name__ == "__main__":
    sys.exit(main())
