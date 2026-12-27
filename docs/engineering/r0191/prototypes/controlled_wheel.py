"""PROTOTYPE, not product code: install exactly one authorized set of wheels in one virtual environment.

The authorization would travel in the signed release (see the report); here it is a dictionary. No index, no resolver
decision, no source build, no caller-supplied command. Refusals come before any change; after a change every file is
compared with the wheel's own content."""
from __future__ import annotations

import hashlib, json, re, subprocess, zipfile
from pathlib import Path


class Refused(Exception):
    """Nothing was changed."""


class Incomplete(Exception):
    """The environment was changed and is not as authorized. The application must not advance."""


FACTS = """
import importlib.metadata as m, json, platform, sys, sysconfig
from pip._vendor.packaging.tags import sys_tags
print(json.dumps({"venv": sys.prefix != sys.base_prefix, "prefix": sys.prefix, "tags": [str(t) for t in sys_tags()],
 "packages": sorted([d.metadata["Name"].lower().replace("_", "-"), d.version, str(d.locate_file(""))] for d in m.distributions())}))
"""
NEEDS = """
import importlib.metadata as m, json, sys
from pip._vendor.packaging.requirements import Requirement
have = {d.metadata["Name"].lower().replace("_", "-"): d.version for d in m.distributions()}
have.update(json.loads(sys.argv[1])); bad = []
for text in json.loads(sys.argv[2]):
    r = Requirement(text)
    if r.marker is None or r.marker.evaluate({"extra": ""}):
        v = have.get(r.name.lower().replace("_", "-"))
        if v is None or not r.specifier.contains(v, prereleases=True): bad.append(text)
print(json.dumps(bad))
"""


def _python(venv: Path, *args, timeout=60):
    result = subprocess.run([str(venv / "bin/python"), "-I", "-B", *args], capture_output=True, text=True, timeout=timeout,
                            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/nonexistent", "PIP_CONFIG_FILE": "/dev/null"})
    return result


def facts(venv: Path) -> dict:
    result = _python(venv, "-c", FACTS)
    if result.returncode:
        raise Refused("the environment cannot be read")
    return json.loads(result.stdout)


def _files_match(venv: Path, wheel: Path, root: Path) -> bool:
    with zipfile.ZipFile(wheel) as archive:
        return all((root / name).is_file() and (root / name).read_bytes() == archive.read(name)
                   for name in archive.namelist() if not name.endswith("/") and not name.endswith(".dist-info/RECORD"))


def install(venv: Path, store: Path, authorized: list[dict], *, before_verify=lambda: None) -> str:
    """authorized: [{name, version, filename, sha256, replaces: version or null}], the complete set of changes."""
    venv, store = Path(venv), Path(store)
    before = facts(venv)
    if not before["venv"]:
        raise Refused("not a virtual environment")
    local = {n: v for n, v, where in before["packages"] if Path(where).is_relative_to(before["prefix"])}
    wheels, needs, outstanding = {}, [], []
    for item in authorized:
        name, path = item["name"], store / item["filename"]
        if not re.fullmatch(r"[a-z0-9-]+", name) or not re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", item["filename"]):
            raise Refused("only a named binary wheel can be authorized")
        if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
            raise Refused(f"{name}: the artifact is missing or is not the authorized one")
        python, abi, platforms = item["filename"][:-4].split("-")[-3:]
        if not {f"{p}-{a}-{o}" for p in python.split(".") for a in abi.split(".") for o in platforms.split(".")} & set(before["tags"]):
            raise Refused(f"{name}: the wheel is not for this interpreter")
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if any(n.startswith("/") or ".." in Path(n).parts or ".data/" in n or n.endswith(".pth") for n in names):
                raise Refused(f"{name}: the wheel places files outside its packages")
            text = archive.read(next(n for n in names if n.endswith(".dist-info/METADATA"))).decode()
        head = dict(line.split(": ", 1) for line in text.split("\n\n")[0].splitlines() if line.startswith(("Name: ", "Version: ")))
        if (head["Name"].lower().replace("_", "-"), head["Version"]) != (name, item["version"]):
            raise Refused(f"{name}: the wheel names another package or version")
        needs += [line[15:] for line in text.split("\n\n")[0].splitlines() if line.startswith("Requires-Dist: ")]
        wheels[name] = path
        have = local.get(name)
        if have == item["version"]:
            if not _files_match(venv, path, Path(next(w for n, _v, w in before["packages"] if n == name))):
                raise Refused(f"{name}: {have} is installed with other files")
        elif have != item["replaces"]:
            raise Refused(f"{name}: {have or 'no version'} is installed, but the authorization replaces {item['replaces'] or 'none'}")
        else:
            outstanding.append(item)
    result = _python(venv, "-c", NEEDS, json.dumps({i["name"]: i["version"] for i in authorized}), json.dumps(needs))
    if result.returncode or json.loads(result.stdout):
        raise Refused(f"requirements outside the authorized set: {result.stdout.strip()}")
    if not outstanding:
        return "already_installed"
    lock = store / "authorized.lock"
    lock.write_text("".join(f"{i['name']}=={i['version']} --hash=sha256:{i['sha256']}\n" for i in outstanding))
    pip = ["-m", "pip", "--isolated", "--disable-pip-version-check", "install", "--no-index", "--find-links", str(store), "--no-deps",
           "--only-binary=:all:", "--require-hashes", "--no-compile", "-r", str(lock)]
    if _python(venv, *pip, "--dry-run").returncode:
        raise Refused("pip would not install the authorized set")
    done = _python(venv, *pip, timeout=300)
    before_verify()
    after = facts(venv)
    expected = {(n, v) for n, v, _w in before["packages"] if n not in wheels} | {(i["name"], i["version"]) for i in authorized}
    if done.returncode or {(n, v) for n, v, _w in after["packages"]} != expected:
        raise Incomplete("the installed packages are not the authorized set")
    for item in outstanding:
        if not _files_match(venv, wheels[item["name"]], Path(next(w for n, _v, w in after["packages"] if n == item["name"]))):
            raise Incomplete(f"{item['name']}: installed files differ from the wheel")
    return "installed"
