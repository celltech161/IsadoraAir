#!/usr/bin/env python3
"""The parts of a station that are neither in Git nor in the database.

collect   (backup)  own systemd units and drop-ins, what is enabled and active, the crontab, the
                    backup server's host key, and the companions' download and posting histories
restore   (restore) puts back the histories, the host key and unit files that are absent; never
                    overwrites, enables or starts anything
report    (restore) what the source had that this machine lacks; exit status 3 if there is any
logins    (backup)  names the companions' login files, NUL separated, for the encrypted part

Standard library only. Nothing is filtered by the name of a program or service: what is left out is
printed and recorded. Login files are never copied here."""
import argparse, json, os, re, shutil, subprocess, sys
from pathlib import Path

UNIT_DIR = Path("/etc/systemd/system")
UNIT_TYPES = {".service", ".timer", ".path", ".socket", ".mount", ".target", ".slice", ".automount"}
TEMPORARY = {"05-update-hold.conf"}        # the updater's own, only while it holds work
COMPANIONS = ("syndicated-ingest", "ogremote-ingest")
LARGEST = 5 * 1024 * 1024
SKIP_DIRS = {"venv", ".venv", "__pycache__", "node_modules", ".git"}
SKIP_NAMES = re.compile(r"(\.log(\.\d+)?(\.gz)?|\.bak|\.lock|\.tmp|\.partial|\.pyc)$", re.I)
LOGIN = re.compile(r"(session|cookie|token|secret|passw|credential|\.cred|\.pem|\.key|\.env)", re.I)
MEDIA = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".zip"}
SCHEMA = 1


def _run(*argv):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=30, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def _unit_files(root):
    """Regular unit files and drop-ins, relative to root. Links are what `enable` makes; they are in the lists."""
    for path in sorted(root.iterdir()) if root.is_dir() else ():
        if path.is_symlink() or path.name.startswith("snap"):
            continue
        if path.is_file() and path.suffix in UNIT_TYPES:
            yield path.relative_to(root)
        elif path.is_dir() and path.name.endswith(".d"):
            for conf in sorted(path.glob("*.conf")):
                if conf.is_file() and not conf.is_symlink() and conf.name not in TEMPORARY:
                    yield conf.relative_to(root)


def _untracked(repo):
    out = subprocess.run(["git", "--no-optional-locks", "-C", str(repo), "ls-files", "-o", "-z"],
                         capture_output=True, timeout=60)
    if out.returncode:
        raise OSError(f"git cannot list {repo.name}")
    for name in sorted(filter(None, os.fsdecode(out.stdout).split("\0"))):
        path = repo / name
        if not SKIP_DIRS & set(Path(name).parts) and path.is_file() and not path.is_symlink():
            yield Path(name), path


def _is_login(relative):
    return relative.suffix.lower() not in MEDIA and bool(LOGIN.search(relative.name))


def _copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)


def collect(args):
    out, problems = args.output, []
    out.mkdir(parents=True, exist_ok=True)
    units = list(_unit_files(args.unit_dir))
    for unit in units:
        try:
            _copy(args.unit_dir / unit, out / "units" / unit)
        except OSError as exc:
            problems.append(f"unit {unit}: {exc.strerror}")
    ours = {str(u) for u in units if len(u.parts) == 1}
    for name, argv in (("enabled", ("systemctl", "list-unit-files", "--state=enabled", "--no-legend", "--no-pager", "--plain")),
                       ("active", ("systemctl", "list-units", "--state=active", "--no-legend", "--no-pager", "--plain"))):
        text = _run(*argv)
        if text is None:
            problems.append(f"systemctl could not list {name} units"); continue
        names = sorted({line.split()[0] for line in text.splitlines() if line.split()} & ours)
        (out / f"{name}.txt").write_text("".join(n + "\n" for n in names))
    cron = _run("crontab", "-l")               # "no crontab" also fails: recorded as none
    if cron and cron.strip():
        (out / "crontab.txt").write_text(cron)
    if args.backup_host:
        name = args.backup_host if args.backup_port == 22 else f"[{args.backup_host}]:{args.backup_port}"
        key = _run("ssh-keygen", "-F", name)
        if key:
            (out / "backup_known_host.txt").write_text("".join(l + "\n" for l in key.splitlines() if l and l[0] != "#"))
        else:
            problems.append("the backup server's host key is not in known_hosts")
    histories, left_out = {}, []
    for name in COMPANIONS:
        repo = args.home / name
        if not (repo / ".git").exists():
            continue
        try:
            for relative, path in _untracked(repo):
                if SKIP_NAMES.search(relative.name):
                    continue
                if _is_login(relative):
                    left_out.append(f"{name}/{relative}: login file, encrypted part only"); continue
                if path.stat().st_size > LARGEST or path.suffix.lower() in MEDIA:
                    left_out.append(f"{name}/{relative}: media or larger than 5 MB"); continue
                _copy(path, out / "companions" / name / relative)
                histories[name] = histories.get(name, 0) + 1
        except (OSError, subprocess.TimeoutExpired) as exc:
            problems.append(f"histories of {name}: {exc}")
    (out / "state.json").write_text(json.dumps({"schema": SCHEMA, "home": str(args.home), "histories": histories,
                                                "left_out": left_out, "problems": problems}, indent=1) + "\n")
    print(f"  {len(units)} unit files and drop-ins, histories: {histories or 'none'}, left out: {len(left_out)}")
    for problem in problems:
        print(f"  WARNING: {problem}")
    return 0


def logins(args):
    for name in COMPANIONS:
        if not (args.home / name / ".git").exists():
            continue
        try:
            found = [r for r, _ in _untracked(args.home / name) if _is_login(r) and not SKIP_NAMES.search(r.name)]
        except (OSError, subprocess.TimeoutExpired) as exc:       # `collect` has recorded it in the archive
            print(f"WARNING: login files of {name} are not in this backup: {exc}", file=sys.stderr); continue
        for relative in found:
            sys.stdout.buffer.write(os.fsencode(f"{name}/{relative}") + b"\0")
    return 0


def _tree(root):
    return [p.relative_to(root) for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()] if root.is_dir() else []


def restore(args):
    state, info = args.state, json.loads((args.state / "state.json").read_text())
    for name in COMPANIONS:
        if not (args.home / name / ".git").exists():
            continue
        done = kept = 0
        for relative in _tree(state / "companions" / name):
            target = args.home / name / relative
            if target.exists():
                kept += 1
            else:
                _copy(state / "companions" / name / relative, target); done += 1
        print(f"{name}: {done} history files put back, {kept} already there and left alone")
    key = state / "backup_known_host.txt"
    if key.is_file():
        ssh = args.home / ".ssh"; ssh.mkdir(mode=0o700, exist_ok=True)
        known = ssh / "known_hosts"; have = known.read_text().splitlines() if known.exists() else []
        new = [l for l in key.read_text().splitlines() if l not in have]
        if new:
            with known.open("a") as f:
                f.write(("" if not have or known.read_text().endswith("\n") else "\n") + "\n".join(new) + "\n")
            known.chmod(0o600)
        print(f"backup server's host key: {'added' if new else 'already known'}")
    if info["home"] != str(args.home):
        print(f"unit files not installed: they name {info['home']}, this account's folder is {args.home}")
        return 0
    for unit in _tree(state / "units"):
        target = args.unit_dir / unit
        if target.exists() or target.is_symlink():
            continue
        command = ["install", "-D", "-m", "644", str(state / "units" / unit), str(target)]
        subprocess.run((["sudo"] if args.sudo else []) + command, check=True)
        print(f"installed, not enabled: {unit}")
    return 0


def report(args):
    state, missing = args.state, 0
    def section(title, lines):
        nonlocal missing
        if lines:
            missing += len(lines); print(f"\n{title}"); [print(f"  {line}") for line in lines]
    names = lambda f: (state / f).read_text().split() if (state / f).is_file() else []
    section("Enabled on the source, no unit file here:", [u for u in names("enabled.txt") if not (args.unit_dir / u).exists()])
    differ = [str(u) for u in _tree(state / "units") if (args.unit_dir / u).is_file()
              and (args.unit_dir / u).read_bytes() != (state / "units" / u).read_bytes()]
    section("Unit files that differ from the source's (the source's are kept with the restore):", differ)
    section("Drop-ins of the source that are absent here:",
            [str(u) for u in _tree(state / "units") if len(u.parts) > 1 and not (args.unit_dir / u).exists()])
    if (state / "crontab.txt").is_file():
        lines = [l for l in (state / "crontab.txt").read_text().splitlines() if l.strip() and l.lstrip()[0] != "#"]
        have = (_run("crontab", "-l") or "").splitlines()
        absent = sum(l not in have for l in lines)
        section("Crontab:", [f"{absent} line(s) of the source are not in this account's crontab"] if absent else [])
    info = json.loads((state / "state.json").read_text())
    section("Not in the plain archive:", info["left_out"])
    section("Not collected by the backup:", info["problems"])
    section("Enabled on the source. Enable these only when this machine takes over:", names("enabled.txt"))
    print("\nNothing was enabled or started.")
    return 3 if missing else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("collect", "restore", "report", "logins"))
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--unit-dir", type=Path, default=UNIT_DIR)
    parser.add_argument("--output", type=Path); parser.add_argument("--state", type=Path)
    parser.add_argument("--backup-host", default=""); parser.add_argument("--backup-port", type=int, default=22)
    parser.add_argument("--sudo", action="store_true")
    args = parser.parse_args()
    needed = {"collect": args.output, "restore": args.state, "report": args.state}.get(args.command, True)
    if not needed:
        parser.error("--output or --state is missing")
    return globals()[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
