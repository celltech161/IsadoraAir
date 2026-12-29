#!/usr/bin/env python3
"""The parts of a station that are neither in Git nor in the database.

collect   (backup)  own systemd units and drop-ins, what is enabled and active, the crontab, the
                    backup server's host key, and the companions' download and posting histories
sealed    (backup)  a tar, for the encrypted part only, of what `collect` did not store in full
restore   (restore) puts back the histories and the host key
units     (restore) puts back unit files that are absent; as root
report    (restore) what the source had that this machine lacks; exit status 3 if there is any

A file goes into the plain part only if it is known to be harmless: a unit or crontab in which every line is
understood (plain_contents.py) or that is a published file of IsadoraAir; of the companions' files the histories
listed in HISTORIES, if their contents are. Everything else is sealed, or, without encryption, not stored. Either
way it is printed and recorded. `restore` and `units` never overwrite what is not theirs, and nothing here enables
or starts anything. Exit status 4 of `restore` and `units`: something could not be put back. Standard library only."""
import argparse, hashlib, io, json, os, re, subprocess, sys, tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True             # also run as root, in the application's folder
import plain_contents, whole_files

UNIT_DIR = Path(os.environ.get("STATION_UNIT_DIR") or "/etc/systemd/system")
UNIT_TYPES = {".service", ".timer", ".path", ".socket", ".mount", ".target", ".slice", ".automount"}
TEMPORARY = {"05-update-hold.conf"}        # the updater's own, only while it holds work
COMPANIONS = ("syndicated-ingest", "ogremote-ingest")
HISTORIES = re.compile(r"(state|state_[a-z0-9]{1,12}|[a-z_]{1,24}_state|downloaded|manifest|last_batch)\.json")
LARGEST = 5 * 1024 * 1024
SKIP_DIRS = {"venv", ".venv", "__pycache__", "node_modules", ".git"}
SKIP_NAMES = re.compile(r"(\.log(\.\d+)?(\.gz)?|\.lock|\.tmp|\.partial|\.pyc|\.isadoraair-restoring)$", re.I)
MEDIA = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".webm", ".zip"}
PRIVATE = "station-private"                # folder of the sealed units and crontab, beside the companions'
SCHEMA = 2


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


def _published(project):
    """Git's names for the contents of every file of IsadoraAir's published main: those hold no station's secrets."""
    listing = _run("git", "--no-optional-locks", "-C", str(project), "ls-tree", "-r", "refs/remotes/origin/main")
    return {line.split()[2] for line in (listing or "").splitlines()}


def _survey(args):
    """Every candidate once: (kind, name, whole contents, what may be stored in plain or None, reason if not in full).
    Contents are None for what cannot be read or is not stored at all. Judged and stored are the same bytes."""
    published = _published(args.project)
    for unit in _unit_files(args.unit_dir):
        try:
            data = (args.unit_dir / unit).read_bytes()
        except OSError as exc:
            yield "unit", str(unit), None, None, f"cannot be read: {exc.strerror}"; continue
        if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() in published:
            yield "unit", str(unit), data, data, ""; continue
        yield ("unit", str(unit), data, *_judged(plain_contents.unit, data))
    cron = _run("crontab", "-l")               # "no crontab" also fails: recorded as none
    if cron and cron.strip():
        yield ("crontab", "crontab.txt", cron.encode(), *_judged(plain_contents.crontab, cron.encode()))
    for name in COMPANIONS:
        repo = args.home / name
        if not (repo / ".git").exists():
            continue
        logs = media = 0
        try:
            candidates = list(_untracked(repo))
        except (OSError, subprocess.TimeoutExpired) as exc:
            yield "problem", f"histories of {name}", None, None, str(exc); continue
        for relative, path in candidates:
            label = f"{name}/{relative}"
            if SKIP_NAMES.search(relative.name) or path.suffix.lower() in MEDIA:
                logs, media = logs + (path.suffix.lower() not in MEDIA), media + (path.suffix.lower() in MEDIA); continue
            try:
                if path.stat().st_size > LARGEST:
                    yield "companion", label, None, None, "larger than 5 MB, NOT in this backup"; continue
                data = path.read_bytes()
            except OSError as exc:
                yield "problem", label, None, None, f"cannot be read: {exc.strerror}"; continue
            known = HISTORIES.fullmatch(relative.name) and not any(plain_contents.SECRET_WORD.search(p) for p in relative.parts[:-1])
            if known and plain_contents.history(data.decode(errors="replace")):
                yield "companion", label, data, data, ""
            else:
                yield "companion", label, data, None, "may hold a login" if known else "not a known history"
        if logs or media:
            yield "companion", name, None, None, f"{media} media files, {logs} logs, locks and temporary files, NOT in this backup"


def _judged(judge, data):
    try:
        plain = judge(data.decode())
    except UnicodeDecodeError:
        plain = None
    if plain is None:
        return None, "may hold a login"
    return plain.encode(), "" if plain.encode() == data else "without a comment or description that may hold a login"


def collect(args):
    out, problems, left_out, histories, abridged, units = args.output, [], [], {}, [], []
    whole_files.make_folder(out)
    elsewhere = "encrypted part only" if args.encryption == "on" else "NOT in this backup: encryption is not set up"
    for kind, name, data, plain, reason in _survey(args):
        if kind == "problem" or (kind == "unit" and data is None):
            problems.append(f"{name}: {reason}"); continue
        units += [name] if kind == "unit" else []
        if plain is not None:
            place = {"unit": f"units/{name}", "crontab": name, "companion": f"companions/{name}"}[kind]
            whole_files.replace(out / place, plain, 0o644)
            if kind == "companion":
                histories[name.split("/")[0]] = histories.get(name.split("/")[0], 0) + 1
            if reason:
                abridged.append(name)
        else:
            left_out.append(f"{name}: {reason}" + (f"; {elsewhere}" if data is not None else ""))
    ours = {u for u in units if "/" not in u}
    for name, argv in (("enabled", ("systemctl", "list-unit-files", "--state=enabled", "--no-legend", "--no-pager", "--plain")),
                       ("active", ("systemctl", "list-units", "--state=active", "--no-legend", "--no-pager", "--plain"))):
        text = _run(*argv)
        if text is None:
            problems.append(f"systemctl could not list {name} units"); continue
        names = sorted({line.split()[0] for line in text.splitlines() if line.split()} & ours)
        (out / f"{name}.txt").write_text("".join(n + "\n" for n in names))
    if args.backup_host:
        name = args.backup_host if args.backup_port == 22 else f"[{args.backup_host}]:{args.backup_port}"
        key = _run("ssh-keygen", "-F", name)
        if key:
            (out / "backup_known_host.txt").write_text("".join(l + "\n" for l in key.splitlines() if l and l[0] != "#"))
        else:
            problems.append("the backup server's host key is not in known_hosts")
    (out / "state.json").write_text(json.dumps({"schema": SCHEMA, "home": str(args.home), "histories": histories, "left_out": left_out,
                                                "abridged": abridged, "problems": problems}, indent=1) + "\n")
    print(f"  {len(units)} unit files and drop-ins, histories: {histories or 'none'}, not in the plain part: {len(left_out)}")
    for line in left_out if args.encryption != "on" else ():
        if elsewhere in line:
            print(f"  WARNING: {line}")
    for problem in problems:
        print(f"  WARNING: {problem}")
    return 0


def sealed(args):
    """Writes nothing if there is nothing. The caller encrypts the stream; no copy is made here."""
    archive = None
    for kind, name, data, plain, reason in _survey(args):
        if kind == "problem":
            print(f"WARNING: {name}: {reason}", file=sys.stderr)       # `collect` has recorded it in the archive
        if data is None or not reason:
            continue
        archive = archive or tarfile.open(fileobj=sys.stdout.buffer, mode="w|")
        member = tarfile.TarInfo({"unit": f"{PRIVATE}/units/{name}", "crontab": f"{PRIVATE}/{name}", "companion": name}[kind])
        member.size, member.mode = len(data), 0o600
        archive.addfile(member, io.BytesIO(data))
    if archive:
        archive.close()
    return 0


def _tree(root):
    return [p.relative_to(root) for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()] if root.is_dir() else []


def restore(args):
    state, files, trouble = args.state, whole_files.Files(args.journal, args.archive_id), 0
    for name in COMPANIONS:
        home, stored = args.home / name, _tree(args.state / "companions" / name)
        if not (home / ".git").exists():
            if stored:
                trouble += 1; print(f"{name}: NOT PUT BACK, there is no checkout here: {len(stored)} history files")
            continue
        found = {}
        for relative in stored:
            target = home / relative
            inside = not any(p.is_symlink() for p in target.parents if home in p.parents)
            verdict = files.put(target, [(state / "companions" / name / relative).read_bytes()], 0o644) if inside else whole_files.CONFLICT
            found.setdefault(verdict, []).append(relative)
        count = lambda word: len(found.get(word, ()))
        print(f"{name}: {count('restored')} history files put back, {count('complete')} already there and complete")
        for word, text in ((whole_files.REPAIRED, "was incomplete, put back whole"), (whole_files.CHANGED, "changed since it was put back, left alone"),
                           (whole_files.CONFLICT, "CONFLICT: differs from the archive's and is not from this restore; left alone")):
            for relative in found.get(word, ()):
                print(f"  {name}/{relative}: {text}")
        trouble += count(whole_files.CONFLICT)
    key = state / "backup_known_host.txt"
    if key.is_file():
        ssh = args.home / ".ssh"; ssh.mkdir(mode=0o700, exist_ok=True)
        known = ssh / "known_hosts"; before = known.read_text() if known.exists() else ""
        new = [l for l in key.read_text().splitlines() if l not in before.splitlines()]
        if new:
            whole_files.replace(known.resolve(), (before + ("\n" if before and before[-1] != "\n" else "") + "\n".join(new) + "\n").encode(), 0o600)
        print(f"backup server's host key: {'added' if new else 'already known'}")
    return 4 if trouble else 0


def units(args):
    """As root. Units decrypted into ~/station-private come first: they are the complete ones."""
    info, files, trouble = json.loads((args.state / "state.json").read_text()), whole_files.Files(args.journal, args.archive_id), 0
    if info["home"] != str(args.home):
        print(f"unit files not installed: they name {info['home']}, this account's folder is {args.home}")
        return 0
    seen = set()
    for source in (args.home / PRIVATE / "units", args.state / "units"):
        for unit in _tree(source):
            target = args.unit_dir / unit
            if unit in seen:
                continue
            seen.add(unit)
            data = (source / unit).read_bytes()
            if os.path.lexists(target) and str(target) not in files.known:
                # Units also come with packages and earlier stages: `report` lists the differences. Only a file that
                # stops in the middle is no other version.
                if target.is_file() and not target.is_symlink() and len(have := target.read_bytes()) < len(data) and data.startswith(have) and source.parent == args.state:
                    trouble += 1; print(f"CONFLICT: {unit} is incomplete here and not from this restore; left alone")
                continue
            verdict = files.put(target, [data], 0o644)
            if verdict != whole_files.COMPLETE:
                print({whole_files.RESTORED: "installed, not enabled", whole_files.REPAIRED: "was incomplete, put back whole",
                       whole_files.CHANGED: "changed since it was installed, left alone"}.get(verdict, "CONFLICT, left alone") + f": {unit}")
            trouble += verdict == whole_files.CONFLICT
    return 4 if trouble else 0


def report(args):
    state, missing = args.state, 0
    info = json.loads((state / "state.json").read_text())
    def section(title, lines):
        nonlocal missing
        if lines:
            missing += len(lines); print(f"\n{title}"); [print(f"  {line}") for line in lines]
    names = lambda f: (state / f).read_text().split() if (state / f).is_file() else []
    section("Enabled on the source, no unit file here:", [u for u in names("enabled.txt") if not (args.unit_dir / u).exists()])
    differ = [str(u) for u in _tree(state / "units") if (args.unit_dir / u).is_file() and str(u) not in info.get("abridged", ())
              and (args.unit_dir / u).read_bytes() != (state / "units" / u).read_bytes()]
    section("Unit files that differ from the source's (the source's are kept with the restore):", differ)
    section("Drop-ins of the source that are absent here:",
            [str(u) for u in _tree(state / "units") if len(u.parts) > 1 and not (args.unit_dir / u).exists()])
    if (state / "crontab.txt").is_file():
        lines = [l for l in (state / "crontab.txt").read_text().splitlines() if l.strip() and l.lstrip()[0] != "#"]
        have = (_run("crontab", "-l") or "").splitlines()
        absent = sum(l not in have for l in lines)
        section("Crontab:", [f"{absent} line(s) of the source are not in this account's crontab"] if absent else [])
    section("Not in the plain archive:", info["left_out"])
    section("Units and tables without a comment or description, which is in the encrypted part if there is one:", info.get("abridged", []))
    section("Not collected by the backup:", info["problems"])
    section("Enabled on the source. Enable these only when this machine takes over:", names("enabled.txt"))
    print("\nNothing was enabled or started.")
    return 3 if missing else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("collect", "sealed", "restore", "units", "report"))
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--unit-dir", type=Path, default=UNIT_DIR)
    parser.add_argument("--output", type=Path); parser.add_argument("--state", type=Path)
    parser.add_argument("--backup-host", default=""); parser.add_argument("--backup-port", type=int, default=22)
    parser.add_argument("--project", type=Path, default=Path(os.environ.get("PROJECT_DIR") or "/opt/isadoraair"))
    parser.add_argument("--encryption", choices=("on", "off"), default="off", help="collect: is there an encrypted part?")
    parser.add_argument("--archive-id", help="restore, units: SHA-256 of the archive")
    parser.add_argument("--journal", type=Path, help="restore, units: which files this restore has put back")
    args = parser.parse_args()
    needed = {"collect": args.output, "report": args.state, "sealed": True}.get(args.command, args.state and args.archive_id and args.journal)
    if not needed:
        parser.error("an option is missing: --output, or --state, or --archive-id and --journal")
    return globals()[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
