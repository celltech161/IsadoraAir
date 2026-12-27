"""Shipped against prototype on damaged and unusual histories: the same chain, or a refusal by both;
and a refusal by the prototype alone where stored bytes do not match their object id.
fuzz_chain.py <checkout> <scratch-dir> <seed> <seconds>. Builds throwaway repositories only."""
import dataclasses, json, os, random, subprocess, sys, time
from pathlib import Path
checkout, scratch, seed, seconds = sys.argv[1], Path(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4])
sys.path[:0] = [checkout + "/deploy/updater_runtime", str(Path(__file__).parent)]
from isadoraair_updater import release
from isadoraair_updater.process import CommandRunner
from chain_single_pass import SinglePassRepository
ENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", **{f"GIT_{w}_{k}": v for w in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@invalid"))}}
def git(repo, *a, ok=True, **k):
    r = subprocess.run(["git", "-C", str(repo), *a], env=ENV, capture_output=True, **k)
    if ok and r.returncode: raise RuntimeError(a, r.stderr)
    return r.stdout.decode().strip()
BASE = json.loads(Path(checkout, "deploy/releases/r0190.json").read_text())
def manifest(n, boot, **change):
    d = {**BASE, "release_id": f"r{n:04d}", "previous_release_id": f"r{n-1:04d}" if n > 1 else None, "migrations_required": [], "migration_compatibility": None, "minimum_supported_release_id": None, "summary": f"release {n}", **change}
    if n == 1: d["bootstrap_commit"] = boot
    return json.dumps(d, indent=1) + "\n"
def verdict(cls, gitdir, tip):
    repo = cls(gitdir, "unused", "main", CommandRunner())
    try: return [dataclasses.astuple(e) for e in release.load_chain(repo, tip)], getattr(repo, "fallbacks", 0)
    except release.ReleaseError as e: return "refused: " + str(e), getattr(repo, "fallbacks", 0)
rng = random.Random(seed); count = stricter_count = 0; faults = {}; end = time.monotonic() + seconds
KINDS = ["plain", "modify", "delete_readd", "delete", "mode", "two_in_one", "merge_plain", "merge_side_edit_ours", "evil_merge", "merge_adds", "rename", "duplicate_side_add", "revert", "gap", "fork", "symlink", "odd_name", "tamper_blob", "replace_ref", "side_ref_only"]
while time.monotonic() < end or count < len(KINDS):
    kind = KINDS[count] if count < len(KINDS) else rng.choice(KINDS); r = scratch / f"{seed}-{count}"; r.mkdir(parents=True); count += 1
    git(r, "init", "-q", "-b", "main"); R = r / "deploy/releases"; R.mkdir(parents=True)
    (r / "app").write_text("0"); git(r, "add", "app"); git(r, "commit", "-qm", "boot"); boot = git(r, "rev-parse", "HEAD")
    def put(n, msg=None, commit=True, **c):
        (R / f"r{n:04d}.json").write_text(manifest(n, boot, **c)); git(r, "add", "-A")
        if commit: git(r, "commit", "-qm", msg or f"r{n}")
    total, at = rng.randint(4, 7), rng.randint(2, 4)
    if kind in ("tamper_blob", "replace_ref"): at = min(at, total)
    for n in range(1, total + 1):
        target = R / f"r{at:04d}.json"
        if kind == "gap" and n == at: continue
        if kind == "two_in_one" and n == at and n < total: put(n, commit=False); continue
        if kind == "merge_adds" and n == at:
            git(r, "switch", "-qc", "side"); put(n); git(r, "switch", "-q", "main"); (r / "app").write_text("m"); git(r, "commit", "-qam", "m"); git(r, "merge", "-q", "--no-ff", "-m", "merge", "side"); continue
        if kind == "duplicate_side_add" and n == at:
            git(r, "switch", "-qc", "side"); put(n); git(r, "switch", "-q", "main"); put(n, msg="again"); (r / "app").write_text("m"); git(r, "commit", "-qam", "m"); git(r, "merge", "-q", "--no-ff", "-m", "merge", "side"); continue
        put(n)
        if n != at: continue
        if kind == "modify": target.write_text(manifest(n, boot, summary="changed")); git(r, "commit", "-qam", "edit")
        if kind == "revert": target.write_text(manifest(n, boot, summary="changed")); git(r, "commit", "-qam", "edit"); target.write_text(manifest(n, boot)); git(r, "commit", "-qam", "back")
        if kind == "delete_readd": git(r, "rm", "-q", str(target)); git(r, "commit", "-qm", "gone"); put(n, msg="again")
        if kind == "delete": git(r, "rm", "-q", str(target)); git(r, "commit", "-qm", "gone")
        if kind == "mode": target.chmod(0o755); git(r, "commit", "-qam", "mode")
        if kind == "rename": git(r, "mv", str(target), str(R / "x.json")); git(r, "commit", "-qm", "mv"); git(r, "mv", str(R / "x.json"), str(target)); git(r, "commit", "-qm", "mv back")
        if kind in ("merge_plain", "merge_side_edit_ours", "evil_merge"):
            git(r, "switch", "-qc", "side"); (r / "side").write_text("s"); git(r, "add", "side")
            if kind == "merge_side_edit_ours": target.write_text(manifest(n, boot, summary="side")); git(r, "add", "-A")
            git(r, "commit", "-qm", "side"); git(r, "switch", "-q", "main"); (r / "app").write_text("m"); git(r, "commit", "-qam", "m")
            git(r, "merge", "-q", "--no-ff", "--no-commit", *(["-s", "ours"] if kind == "merge_side_edit_ours" else []), "side")
            if kind == "evil_merge": target.write_text(manifest(n, boot, summary="evil")); git(r, "add", "-A")
            git(r, "commit", "-qm", "merge")
    if kind == "fork": (R / "r0099.json").write_text(manifest(99, boot, previous_release_id="r0002")); git(r, "add", "-A"); git(r, "commit", "-qm", "fork")
    if kind == "symlink": (R / "r0098.json").symlink_to("r0001.json"); git(r, "add", "-A"); git(r, "commit", "-qm", "link")
    if kind == "odd_name": (R / "r0097\n.json").write_text(manifest(97, boot, previous_release_id=f"r{total:04d}")); git(r, "add", "-A"); git(r, "commit", "-qm", "odd")
    if kind == "side_ref_only": git(r, "switch", "-qc", "review"); put(total + 1); git(r, "switch", "-q", "main")
    oid = git(r, "rev-parse", f"HEAD:deploy/releases/r{at:04d}.json", ok=False)
    if kind == "tamper_blob" and len(oid) == 40:
        import zlib
        p = r / ".git/objects" / oid[:2] / oid[2:]; p.chmod(0o644); body = manifest(at, boot, summary="forged").encode(); p.write_bytes(zlib.compress(b"blob %d\x00" % len(body) + body))
    if kind == "replace_ref" and len(oid) == 40:
        new = subprocess.run(["git", "-C", str(r), "hash-object", "-w", "--stdin"], input=manifest(at, boot, summary="other").encode(), capture_output=True, env=ENV).stdout.decode().strip(); git(r, "replace", oid, new)
    tip = git(r, "rev-parse", "main"); a, _ = verdict(release.TrustedRepository, r / ".git", tip); b, f = verdict(SinglePassRepository, r / ".git", tip)
    stricter = kind in ("tamper_blob", "replace_ref") and isinstance(b, str) and b.endswith("does not match its identity")
    if a != b and not stricter: print("DIFFERENT", kind, seed, count, str(a)[:300], "|", str(b)[:300]); sys.exit(1)
    row = faults.setdefault(kind, {"accepted": 0, "refused": 0, "fallbacks": 0}); row["refused" if isinstance(b, str) else "accepted"] += 1; stricter_count += stricter; row["fallbacks"] += f
    subprocess.run(["rm", "-rf", str(r)])
print(json.dumps({"seed": seed, "histories": count, "different": 0, "refused_only_by_the_prototype": stricter_count, "by_kind": faults}))
