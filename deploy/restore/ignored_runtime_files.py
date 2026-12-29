#!/usr/bin/env python3
"""app.tar.gz on standard input: put back files that Git ignores and that are absent; name the rest."""
import os, subprocess, sys, tarfile
from pathlib import Path, PurePosixPath

root = Path(sys.argv[1])
HANDLED = (".env", "media")                                   # by the stage itself
LEFT = ("legacy", "scratchpad", ".claude", "venv", "staticfiles", ".git")
git = ["git", "--no-optional-locks", "-C", str(root)]
tracked = set(os.fsdecode(subprocess.run([*git, "ls-files", "-z"], capture_output=True, check=True).stdout).split("\0"))
restored, other = [], []
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as archive:
    for member in archive:
        parts = PurePosixPath(member.name).parts[1:]
        if not parts or not member.isfile() or parts[0] in HANDLED + LEFT or ".." in parts or "venv" in parts or "__pycache__" in parts:
            continue
        name = "/".join(parts)
        if name in tracked or (root / name).exists():
            continue
        ignored = subprocess.run([*git, "check-ignore", "-q", "--", name]).returncode == 0
        if not ignored or parts[0].startswith(".env"):
            other.append(name); continue
        target = root / name
        if any(p.is_symlink() for p in target.parents if p != root and root in p.parents):
            other.append(name); continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.extractfile(member) as source, open(target, "xb") as out:
            while block := source.read(1 << 20):
                out.write(block)
        target.chmod(member.mode & 0o755)
        restored.append(name)
for title, names in (("put back, ignored by Git", restored), ("in the archive, not in Git, NOT put back", other)):
    for name in names:
        print(f"app.tar.gz: {title}: {name}")
