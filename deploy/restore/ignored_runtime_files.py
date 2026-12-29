#!/usr/bin/env python3
"""app.tar.gz on standard input: put back files that Git ignores and that are absent or were left incomplete by an
interrupted run; name the rest. Exit status 4: a file is there that differs from the archive's and is not known to
come from this restore; it was not touched.

Usage: ignored_runtime_files.py CHECKOUT --archive-id SHA256 --journal FILE < app.tar.gz"""
import argparse, os, subprocess, sys, tarfile
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True
import whole_files

HANDLED = (".env", "media")                                   # by the stage itself
LEFT = ("legacy", "scratchpad", ".claude", "venv", "staticfiles", ".git")
TITLES = ((whole_files.RESTORED, "put back, ignored by Git"), (whole_files.REPAIRED, "was incomplete, put back whole"),
          (whole_files.CHANGED, "changed since this restore put it back, left alone"),
          ("other", "in the archive, not in Git, NOT put back"),
          (whole_files.CONFLICT, "CONFLICT, differs from the archive's and is not from this restore, left alone"))


def main():
    parser = argparse.ArgumentParser(description="Put back the runtime files that Git ignores.")
    parser.add_argument("checkout", type=Path); parser.add_argument("--archive-id", required=True); parser.add_argument("--journal", type=Path, required=True)
    args = parser.parse_args()
    root, files, found = args.checkout, whole_files.Files(args.journal, args.archive_id), {}
    git = ["git", "--no-optional-locks", "-C", str(root)]
    tracked = set(os.fsdecode(subprocess.run([*git, "ls-files", "-z"], capture_output=True, check=True).stdout).split("\0"))
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as archive:
        for member in archive:
            parts = PurePosixPath(member.name).parts[1:]
            if not parts or not member.isfile() or parts[0] in HANDLED + LEFT or ".." in parts or "venv" in parts or "__pycache__" in parts:
                continue
            name, target = "/".join(parts), root.joinpath(*parts)
            if name in tracked:
                continue
            ignored = subprocess.run([*git, "check-ignore", "-q", "--", name]).returncode == 0
            if not ignored or parts[0].startswith(".env"):
                if not os.path.lexists(target):
                    found.setdefault("other", []).append(name)
                continue
            if any(p.is_symlink() for p in target.parents if p != root and root in p.parents):
                found.setdefault("other", []).append(name); continue
            with archive.extractfile(member) as source:
                verdict = files.put(target, iter(lambda: source.read(1 << 20), b""), member.mode & 0o755)
            found.setdefault(verdict, []).append(name)
    for verdict, title in TITLES:
        for name in found.get(verdict, ()):
            print(f"app.tar.gz: {title}: {name}")
    if whole_files.CONFLICT in found:
        print("Compare each with the archive's, move yours out of the way, and run the same command again.")
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
