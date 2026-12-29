#!/usr/bin/env python3
"""The parts of a station that are neither in Git nor in the database.

collect   (backup)  own systemd units and drop-ins, what is enabled and active, the crontab, the
                    backup server's host key, and the companions' download and posting histories
sealed    (backup)  a tar, for the encrypted part only, of what `collect` did not store in full
restore   (restore) puts back the companions' files and the host key
units     (restore) puts back unit files that are absent; as root
report    (restore) what the source had that this machine lacks; exit status 3 if there is any

A file goes into the plain part only if it is known to be harmless: a unit or crontab in which every line is
understood (plain_contents.py) or that is a published file of IsadoraAir; of the companions' files the histories
named in HISTORIES, if they hold nothing but episode numbers and dates. Everything else is sealed, or, without
encryption, not stored. Either way it is printed and recorded. The operator unpacks the sealed tar in the home folder; all
of it goes to ~/station-private, from where `restore` and `units` put it in place, readable by its owner only. `restore` and `units` never overwrite what is not theirs, and nothing here enables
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
HISTORIES = re.compile(r"state(_[a-z]{1,12})?\.json")
LARGEST = 5 * 1024 * 1024
SKIP_DIRS = {"venv", ".venv", "__pycache__", "node_modules", ".git"}
SKIP_NAMES = re.compile(r"(\.log(\.\d+)?(\.gz)?|\.lock|\.tmp|\.partial|\.pyc|\.isadoraair-restoring)$", re.I)
MEDIA = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".webm", ".zip"}
PRIVATE = "station-private"                # folder of everything sealed
CONTENTS = "contents.json"                 # in it, and first in the tar: the SHA-256 of each file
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
                yield "companion", label, data, None, "holds more than episode numbers and dates" if known else "not a known history"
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
    files = {}
    for kind, name, data, plain, reason in _survey(args):
        if kind == "problem":
            print(f"WARNING: {name}: {reason}", file=sys.stderr)       # `collect` has recorded it in the archive
        if data is None or not reason:
            continue
        files[{"unit": f"units/{name}", "crontab": name, "companion": f"companions/{name}"}[kind]] = data
    if not files:
        return 0
    contents = json.dumps({name: hashlib.sha256(data).hexdigest() for name, data in files.items()}, indent=1).encode()
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
        folder = tarfile.TarInfo(PRIVATE); folder.type, folder.mode = tarfile.DIRTYPE, 0o700
        archive.addfile(folder)
        for name, data in {CONTENTS: contents, **files}.items():
            member = tarfile.TarInfo(f"{PRIVATE}/{name}")
            member.size, member.mode = len(data), 0o600
            archive.addfile(member, io.BytesIO(data))
    return 0


def _private(args, part):
    """The decrypted files of one part, or None if unpacking stopped in the middle: then none of them is used."""
    folder = args.home / PRIVATE
    if (folder / CONTENTS).is_file():
        try:
            wrong = [name for name, digest in json.loads((folder / CONTENTS).read_text()).items()
                     if not (folder / name).is_file() or hashlib.sha256((folder / name).read_bytes()).hexdigest() != digest]
        except (OSError, ValueError, AttributeError):
            wrong = [CONTENTS]
        if wrong:
            print(f"~/{PRIVATE} is not as it was sealed, nothing of it was used: {', '.join(wrong)}. Decrypt and unpack it again.")
            return None
    return {relative: folder / part / relative for relative in _tree(folder / part)}


def _open_to_others(target):
    return target.is_file() and target.stat().st_mode & 0o077


def _tree(root):
    return [p.relative_to(root) for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()] if root.is_dir() else []


def restore(args):
    state, files, trouble = args.state, whole_files.Files(args.journal, args.archive_id), 0
    for name in COMPANIONS:
        home, private = args.home / name, _private(args, f"companions/{name}")
        trouble += private is None
        stored = {relative: (state / "companions" / name / relative, 0o644) for relative in _tree(state / "companions" / name)}
        stored.update({relative: (source, 0o600) for relative, source in (private or {}).items()})
        if not (home / ".git").exists():
            if stored:
                trouble += 1; print(f"{name}: NOT PUT BACK, there is no checkout here: {len(stored)} files")
            continue
        found = {}
        for relative, (source, mode) in stored.items():
            target = home / relative
            inside = not any(p.is_symlink() for p in target.parents if home in p.parents)
            verdict = files.put(target, [source.read_bytes()], mode) if inside else whole_files.CONFLICT
            if mode == 0o600 and inside and _open_to_others(target):
                print(f"  {name}/{relative}: may hold a login and was here already, readable by others; look at its permissions")
            found.setdefault(verdict, []).append(relative)
        count = lambda word: len(found.get(word, ()))
        print(f"{name}: {count('restored')} files put back, {count('complete')} already there and complete")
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
    """As root. A unit from ~/station-private may hold a login, so only root can read it here. One that is in the plain part
    too lacks a comment there and nothing else; that one is installed."""
    info, files, trouble = json.loads((args.state / "state.json").read_text()), whole_files.Files(args.journal, args.archive_id), 0
    if info["home"] != str(args.home):
        print(f"unit files not installed: they name {info['home']}, this account's folder is {args.home}")
        return 0
    private = _private(args, "units")
    trouble += private is None
    stored = {unit: (source, 0o600) for unit, source in (private or {}).items()}
    stored.update({unit: (args.state / "units" / unit, 0o644) for unit in _tree(args.state / "units")})
    for unit, (source, mode) in sorted(stored.items()):
        target, data = args.unit_dir / unit, source.read_bytes()
        if os.path.lexists(target) and str(target) not in files.known:
            # Units also come with packages and earlier stages: `report` lists the differences. Only a file that
            # stops in the middle is no other version.
            have = target.read_bytes() if target.is_file() and not target.is_symlink() else None
            if have is not None and len(have) < len(data) and data.startswith(have):
                trouble += 1; print(f"CONFLICT: {unit} is incomplete here and not from this restore; left alone")
            elif mode == 0o600 and have != data:
                print(f"differs from the decrypted one, left alone: {unit}")
        else:
            verdict = files.put(target, [data], mode)
            if verdict != whole_files.COMPLETE:
                print({whole_files.RESTORED: "installed, not enabled", whole_files.REPAIRED: "was incomplete, put back whole",
                       whole_files.CHANGED: "changed since it was installed, left alone"}.get(verdict, "CONFLICT, left alone") + f": {unit}")
            trouble += verdict == whole_files.CONFLICT
        if mode == 0o600 and _open_to_others(target):
            print(f"may hold a login and is readable by others; look at its permissions: {unit}")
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
