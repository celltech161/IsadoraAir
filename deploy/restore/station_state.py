#!/usr/bin/env python3
"""The parts of a station that are neither in Git nor in the database.

collect   (backup)  own systemd units and drop-ins, what is enabled and active, the crontab, the
                    backup server's host key, and the companions' download and posting histories
sealed    (backup)  a tar, for the encrypted part only, of what `collect` did not store in full
private   (restore) is the decrypted part here, whole, and of this archive? Installs nothing
restore   (restore) puts back the companions' files and the host key
units     (restore) puts back unit files that are absent; as root
settled   (restore) notes that all of the private part is in place, for runs after its folder was deleted
report    (restore) what the source had that this machine lacks; exit status 3 if there is any

A file goes into the plain part only if it is known to be harmless: a unit or crontab in which every line is
understood (plain_contents.py) or that is a published file of IsadoraAir; of the companions' files the histories
named in HISTORIES, if they hold nothing but episode numbers and dates. Everything else is sealed, or, without
encryption, not stored. Either way it is printed and recorded. The operator unpacks the sealed tar in the home folder; all
of it goes to ~/station-private, from where `restore` and `units` put it in place, readable by its owner only.

The archive's plain part holds the SHA-256 of the sealed list of checksums. Only a folder with exactly that list, and
exactly the files it names, is used; otherwise nothing of it is. The list holds a random value, so its SHA-256 says
nothing about the files.

`restore` and `units` never overwrite what is not theirs, and nothing here enables or starts anything.
A private unit that is there and differs, or was not installed, is unresolved until it is the archive's or the operator accepts this
machine's with --keep-unit. `units` writes down which are which (--outcome); `private` and `settled` go by that.
Exit status of `restore` and `units`: 4, something could not be put back; 3, unit files were left for the operator.
Exit status of `private`: 0, nothing (more) to put back; 6, whole, to be put back; 3, not decrypted yet; 4, not usable.
`private` and `settled`: 5, only the crontab is left for the operator. `sealed`: 3, there is nothing. Standard library only."""
import argparse, hashlib, io, json, os, re, secrets, stat, subprocess, sys, tarfile
from pathlib import Path, PurePosixPath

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
CRONTAB = "crontab.txt"
SCHEMA = 3                                 # the first published one; 1 and 2 were engineering candidates
NONE, PENDING, WHOLE, BAD = "none", "pending", "whole", "bad"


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
                                                "abridged": abridged, "problems": problems, "private": None}, indent=1) + "\n")
    print(f"  {len(units)} unit files and drop-ins, histories: {histories or 'none'}, not in the plain part: {len(left_out)}")
    for line in left_out if args.encryption != "on" else ():
        if elsewhere in line:
            print(f"  WARNING: {line}")
    for problem in problems:
        print(f"  WARNING: {problem}")
    return 0


def sealed(args):
    """The caller encrypts the stream; no copy is made here. With --state, that plain part is told which set this is."""
    files = {}
    for kind, name, data, plain, reason in _survey(args):
        if kind == "problem":
            print(f"WARNING: {name}: {reason}", file=sys.stderr)       # `collect` has recorded it in the archive
        if data is None or not reason:
            continue
        files[{"unit": f"units/{name}", "crontab": name, "companion": f"companions/{name}"}[kind]] = data
    if not files:
        return 3
    contents = json.dumps({"seal": secrets.token_hex(32), "files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}}, indent=1).encode()
    if args.state:
        info = json.loads((args.state / "state.json").read_text())
        info["private"] = {"contents_sha256": hashlib.sha256(contents).hexdigest(), "files": len(files)}
        whole_files.replace(args.state / "state.json", (json.dumps(info, indent=1) + "\n").encode(), 0o644)
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
        folder = tarfile.TarInfo(PRIVATE); folder.type, folder.mode = tarfile.DIRTYPE, 0o700
        archive.addfile(folder)
        for name, data in {CONTENTS: contents, **files}.items():
            member = tarfile.TarInfo(f"{PRIVATE}/{name}")
            member.size, member.mode = len(data), 0o600
            archive.addfile(member, io.BytesIO(data))
    return 0


def _expected_name(name):
    """Is this a place where `sealed` puts files?"""
    path = PurePosixPath(name); parts = path.parts
    if not parts or path.is_absolute() or str(path) != name or {"..", ".git"} & set(parts):
        return False
    return name == CRONTAB or (parts[0] == "units" and len(parts) in (2, 3)) or (parts[0] == "companions" and len(parts) > 2 and parts[1] in COMPANIONS)


def _bytes(path):
    """A regular file's contents; never through a link."""
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError(f"{path.name} is no ordinary file")
        return file.read()


def _verified(folder, digest):
    """Everything in the folder, by name, if it is exactly the set with this digest. Otherwise ValueError, with the reason."""
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("it is a link or no folder")
    files, folders = set(), set()
    def cannot(exc): raise exc
    for root, below, names in os.walk(folder, onerror=cannot):      # follows no links
        for path in (Path(root, name) for name in below + names):
            kind, name = path.lstat().st_mode, path.relative_to(folder).as_posix()
            if stat.S_ISDIR(kind): folders.add(name)
            elif stat.S_ISREG(kind): files.add(name)
            else: raise ValueError(f"{name} is a link or no ordinary file")
    if CONTENTS not in files:
        raise ValueError(f"its list of checksums, {CONTENTS}, is missing")
    contents = _bytes(folder / CONTENTS)
    if hashlib.sha256(contents).hexdigest() != digest:
        raise ValueError(f"its list of checksums, {CONTENTS}, is damaged or of another archive")
    listed = json.loads(contents)["files"]
    unsafe = [name for name in listed if not _expected_name(name)]
    if unsafe:
        raise ValueError(f"it names places that are not allowed: {', '.join(map(repr, unsafe))}")
    parents = {str(parent) for name in listed for parent in PurePosixPath(name).parents}
    if extra := sorted((files - {CONTENTS} - set(listed)) | (folders - parents)):
        raise ValueError(f"these do not belong to it: {', '.join(extra)}")
    if missing := sorted(set(listed) - files):
        raise ValueError(f"these are missing: {', '.join(missing)}")
    found = {name: _bytes(folder / name) for name in listed}
    if wrong := sorted(name for name, data in found.items() if hashlib.sha256(data).hexdigest() != listed[name]):
        raise ValueError(f"these are damaged: {', '.join(wrong)}")
    return found


def _private(args):
    """(NONE | PENDING | WHOLE | BAD, the files by name, the reason). What is returned is what was checked: nobody reads the
    folder again."""
    folder, info = args.home / PRIVATE, json.loads((args.state / "state.json").read_text())
    again = f"Delete ~/{PRIVATE}, then decrypt and unpack this archive's again."
    try:
        there = os.path.lexists(folder) and (folder.is_symlink() or not folder.is_dir() or any(folder.iterdir()))
        if info.get("schema") != SCHEMA:
            return (BAD if there else NONE), {}, "this archive is of an unpublished version of the backup and does not say which private files are its own; none was used"
        if not info["private"]:
            return NONE, {}, f"~/{PRIVATE} is not of this archive, which has no private part; it was not used" if there else ""
        if not there:
            return PENDING, {}, "it is empty" if folder.is_dir() else "it is not there"
        return WHOLE, _verified(folder, info["private"]["contents_sha256"]), ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return BAD, {}, f"~/{PRIVATE} is not this archive's private part as it was sealed, nothing of it was used: {exc}. {again}"


def _part(files, part):
    return {Path(name).relative_to(part): data for name, data in files.items() if Path(part) in Path(name).parents}


def _cron_lines(text):
    return {hashlib.sha256(l.encode()).hexdigest() for l in text.splitlines() if l.strip() and l.lstrip()[0] != "#"}


def _cron_left(wanted):
    left = len(set(wanted) - _cron_lines(_run("crontab", "-l") or ""))
    if left:
        print(f"{left} line(s) of the private crontab are not in this account's crontab")
    return 5 if left else 0


def _outcome(args):
    """What `units` last found of this archive's private units: names under verified, accepted and unresolved."""
    try:
        found = json.loads(args.outcome.read_text())
        if found["archive"] == args.archive_id:
            return {word: set(found[word]) for word in ("verified", "accepted", "unresolved")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return {"verified": set(), "accepted": set(), "unresolved": set()}


def private(args):
    word, files, why = _private(args)
    info = json.loads((args.state / "state.json").read_text()); expected = info.get("private")
    if word == BAD:
        print(why); return 4
    if bool(expected) != (args.encrypted_part == "yes"):
        print("the archive contradicts itself: its state.json and recovery-credentials do not agree about a private part" if info.get("schema") == SCHEMA else why); return 4
    if word == NONE:
        print(why or "this archive has no private part"); return 0
    if word == WHOLE:
        print(f"decrypted, whole and of this archive: {len(files)} files"); return 6
    if unresolved := sorted(_outcome(args)["unresolved"]):
        print(f"UNRESOLVED, found by an earlier run: these differ here or were not installed: {', '.join(unresolved)}. "
              f"Decrypt and unpack the private part again to settle them (~/{PRIVATE}: {why})"); return 4
    try:
        note = json.loads(args.record.read_text())
        if (note["archive"], note["contents_sha256"]) == (args.archive_id, expected["contents_sha256"]):
            gone = [path for path, filled in note["targets"].items() if not os.path.isfile(path) or (filled and not os.path.getsize(path))]
            if not gone:
                kept = note["accepted"]
                print("put back and checked by an earlier run" + (f"; this machine's own were accepted: {', '.join(kept)}" if kept else "")); return _cron_left(note["crontab"])
            why = f"an earlier run had put it back, but these are gone or empty: {', '.join(gone)}"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass                                # no such run
    print(f"NOT PUT BACK YET, still encrypted in the archive: {expected['files']} files (~/{PRIVATE}: {why})")
    return 3


def settled(args):
    """After `restore` and `units` succeeded with a whole private part."""
    word, files, why = _private(args); info = json.loads((args.state / "state.json").read_text()); outcome = _outcome(args)
    if word != WHOLE:
        print(why or "there is no private part"); return 4
    if open_ := sorted({str(unit) for unit in _part(files, "units")} - outcome["verified"] - outcome["accepted"]):
        print(f"these private units are not settled: {', '.join(open_)}"); return 4
    targets = {}
    for name, data in files.items():
        kind, _, rest = name.partition("/")
        if kind == "companions" or (kind == "units" and rest in outcome["verified"]):
            targets[str((args.home if kind == "companions" else args.unit_dir) / rest)] = bool(data)
    if gone := [path for path in targets if not os.path.isfile(path)]:
        print(f"these are not in place: {', '.join(gone)}"); return 4
    cron = sorted(_cron_lines(files.get(CRONTAB, b"").decode(errors="replace")))
    whole_files.replace(args.record, (json.dumps({"archive": args.archive_id, "contents_sha256": info["private"]["contents_sha256"],
                                                  "targets": targets, "accepted": sorted(outcome["accepted"]), "crontab": cron}, indent=1) + "\n").encode(), 0o600)
    print((f"{len(targets)} private files are in place, this machine's own accepted for {', '.join(sorted(outcome['accepted']))}" if outcome["accepted"]
           else f"all {len(targets)} private files are in place") + f"; ~/{PRIVATE} is no longer needed" + (f", except for its {CRONTAB}" if (left := _cron_left(cron)) else ""))
    return left


def _open_to_others(target):
    return target.is_file() and target.stat().st_mode & 0o077


def _tree(root):
    return [p.relative_to(root) for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()] if root.is_dir() else []


def restore(args):
    state, files, trouble = args.state, whole_files.Files(args.journal, args.archive_id), 0
    word, sealed_files, why = _private(args)
    if word == BAD:
        trouble += 1; print(why)
    for name in COMPANIONS:
        home = args.home / name
        stored = {relative: ((state / "companions" / name / relative).read_bytes(), 0o644) for relative in _tree(state / "companions" / name)}
        stored.update({relative: (data, 0o600) for relative, data in _part(sealed_files, f"companions/{name}").items()})
        if not (home / ".git").exists():
            if stored:
                trouble += 1; print(f"{name}: NOT PUT BACK, there is no checkout here: {len(stored)} files")
            continue
        found = {}
        for relative, (data, mode) in stored.items():
            target = home / relative
            inside = not any(p.is_symlink() for p in target.parents if home in p.parents)
            verdict = files.put(target, [data], mode) if inside else whole_files.CONFLICT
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
    too lacks a comment there and nothing else; that one is installed, and either is accepted as the archive's."""
    info, files, trouble = json.loads((args.state / "state.json").read_text()), whole_files.Files(args.journal, args.archive_id), 0
    word, sealed_files, why = _private(args); outcome = _outcome(args)
    if word == BAD:
        trouble += 1; print(why)
    sealed_units = {str(unit): data for unit, data in _part(sealed_files, "units").items()}
    if unknown := sorted(set(args.keep_unit) - set(sealed_units) - outcome["accepted"]):
        trouble += 1; print(f"--keep-unit: not among the decrypted units of this archive: {', '.join(unknown)}")
    accepted = outcome["accepted"] | set(args.keep_unit) & set(sealed_units)
    now = {"verified": set(), "accepted": set(), "unresolved": set()}
    stored = {unit: (data, 0o600) for unit, data in sealed_units.items()}
    stored.update({str(unit): ((args.state / "units" / unit).read_bytes(), 0o644) for unit in _tree(args.state / "units")})
    here = info["home"] == str(args.home)
    if not here:
        print(f"unit files not installed: they name {info['home']}, this account's folder is {args.home}")
    for unit, (data, mode) in sorted(stored.items()):
        target, private_ = args.unit_dir / unit, unit in sealed_units
        if not here and not private_:
            continue
        linked = target.parent != args.unit_dir and target.parent.is_symlink()
        there = os.path.lexists(target)
        have = target.read_bytes() if not linked and target.is_file() and not target.is_symlink() else None
        if private_ and have == sealed_units[unit]:
            data, mode = have, 0o600        # with the comment that the plain copy lacks
        known = files.known.get(str(target))
        if linked:
            verdict, text = whole_files.CONFLICT, "CONFLICT, left alone: its folder is a link here"
        elif not here and not known and have != data:
            verdict, text = whole_files.CONFLICT, "NOT INSTALLED, for another account's folder" + (": this machine has its own" if there else "")
        elif there and not known and have != data:
            # Units also come with packages and earlier stages: `report` lists the plain ones that differ. Only a file that
            # stops in the middle is no other version.
            short = have is not None and len(have) < len(data) and data.startswith(have)
            if not short and not private_:
                continue
            verdict = whole_files.CONFLICT
            text = "CONFLICT, left alone: it is incomplete here and not from this restore" if short else "CONFLICT, left alone: it differs from the decrypted one"
        else:
            if private_ and known and known["sha256"] == hashlib.sha256(sealed_units[unit]).hexdigest():
                data, mode = sealed_units[unit], 0o600      # which of the two an earlier run found here
            verdict = files.put(target, [data], mode)
            text = {whole_files.RESTORED: "installed, not enabled", whole_files.REPAIRED: "was incomplete, put back whole",
                    whole_files.CHANGED: "changed since it was installed, left alone", whole_files.COMPLETE: ""}.get(verdict, "CONFLICT, left alone")
        if verdict == whole_files.CONFLICT and private_ and unit in accepted:
            now["accepted"].add(unit); print(f"{unit}: this machine's own was accepted by the operator, left alone")
        else:
            if text:
                print(f"{unit}: {text}")
            trouble += verdict == whole_files.CONFLICT
            if private_:
                now["unresolved" if verdict == whole_files.CONFLICT else "verified"].add(unit)
        if private_ and not linked and _open_to_others(target):
            print(f"{unit}: may hold a login and is readable by others; look at its permissions")
    if word == WHOLE:
        whole_files.replace(args.outcome, (json.dumps({"archive": args.archive_id, **{k: sorted(v) for k, v in now.items()}}, indent=1) + "\n").encode(), 0o644)
        if now["unresolved"]:
            print("For each of these, either move this machine's file away, so that the archive's is installed, or keep it with --keep-unit NAME;\n"
                  f"then run finish_recovery.sh again, with ~/{PRIVATE} in place: {', '.join(sorted(now['unresolved']))}")
    return 4 if trouble else 0 if here else 3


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
    parser.add_argument("command", choices=("collect", "sealed", "private", "restore", "units", "settled", "report"))
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--unit-dir", type=Path, default=UNIT_DIR)
    parser.add_argument("--output", type=Path); parser.add_argument("--state", type=Path, help="the plain part, station-state")
    parser.add_argument("--backup-host", default=""); parser.add_argument("--backup-port", type=int, default=22)
    parser.add_argument("--project", type=Path, default=Path(os.environ.get("PROJECT_DIR") or "/opt/isadoraair"))
    parser.add_argument("--encryption", choices=("on", "off"), default="off", help="collect: is there an encrypted part?")
    parser.add_argument("--encrypted-part", choices=("yes", "no"), help="private: does the archive hold station_private.cred.age?")
    parser.add_argument("--record", type=Path, help="private, settled: what an earlier run has finished")
    parser.add_argument("--archive-id", help="private, restore, units, settled: SHA-256 of the archive")
    parser.add_argument("--journal", type=Path, help="restore, units: which files this restore has put back")
    parser.add_argument("--outcome", type=Path, help="private, units, settled: what became of each private unit")
    parser.add_argument("--keep-unit", action="append", default=[], metavar="NAME", help="units: accept this machine's own version of a private unit or drop-in")
    args = parser.parse_args()
    once = args.state and args.archive_id
    if not {"collect": args.output, "report": args.state, "sealed": True, "private": once and args.record and args.outcome and args.encrypted_part,
            "settled": once and args.record and args.outcome, "units": once and args.journal and args.outcome}.get(args.command, once and args.journal):
        parser.error("an option is missing: --output, or --state, --archive-id, --journal, --record, --outcome or --encrypted-part")
    return globals()[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
