#!/usr/bin/env python3
"""Bring iWeather's host side to the supported state, one explicitly requested step at a time.

    python3 deploy/provision_iweather.py                                   show what is there and what is missing
    sudo python3 deploy/provision_iweather.py --apply --data-dir --venv    do the named steps, and only those

Without ``--apply`` nothing is changed, whatever else is given.  With it, only the named steps run:

    --data-dir        the weather data directory: created if missing, owned by the service account
    --venv            weather_ingest/venv with weather_ingest/requirements.txt
    --station-file    an empty private /etc/isadoraair/iweather.json, if there is none
    --units           the wx-*.service and wx-*.timer units that are missing (never enabled by this step)
    --replace-units   also the installed ones that differ from the shipped templates
    --limits          the CPU limit and priority given by --cpu-quota/--nice, for the speech services of this station
    --music-bed-dir   the folder uploaded forecast music beds are kept in (optional; the Admin also creates it)
    --enable LIST     start these timers: alerts, beep, temperature, conditions, forecast (comma separated);
                      conditions-day and forecast-day start only the day-named timer, for a station whose one
                      day-named timer (--voice auto) makes the recording at every hour

Nothing is enabled because it exists, and nothing is ever disabled, deleted or downloaded unasked.  A unit or timer
that differs from the shipped one only in a schedule, in limits, or in its description is a local choice (or a cosmetic
leftover): it is reported as such and --replace-units leaves it alone.  Only a unit that runs something else than this
installation's weather_ingest is reported as wrong, and replaced when asked (the old one is kept as *.before-iweather).  Which products a
station makes is chosen in the Admin (Weather Configuration, Audio Products); ``--enable`` refuses a product that is
not On there.  Details: docs/IWEATHER_PROVISIONING.md.

The steps are those of the full restore (deploy/restore/40, 60 and 90), for an existing station: the data directory
goes through the same content_root_safety.py, and the units are the same templates.  Standard library only.
"""
from __future__ import annotations

import argparse
import grp
import json
import os
import pwd
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

POLLER, BEEP = "wx-update-local-data", "wx-alert-beep"
SPEECH = ("wx-current-temp", "wx-forecast-1day-day", "wx-forecast-1day-night", "wx-forecast-3day-day",
          "wx-forecast-3day-night")
#: what --enable takes -> (units, the product that must be On)
FEATURES = {
    "alerts": ((POLLER,), None),
    "beep": ((BEEP,), None),
    "temperature": (("wx-current-temp",), "temperature"),
    "conditions": (("wx-forecast-1day-day", "wx-forecast-1day-night"), "conditions"),
    "forecast": (("wx-forecast-3day-day", "wx-forecast-3day-night"), "forecast"),
    # One day-named timer with --voice auto can make the recording at every hour (an hourly OnCalendar in a drop-in).
    "conditions-day": (("wx-forecast-1day-day",), "conditions"),
    "forecast-day": (("wx-forecast-3day-day",), "forecast"),
}
UNITS = (POLLER, BEEP, *SPEECH)
TTS_LAUNCHER = "/usr/local/bin/isadoraair-tts"
MUSIC_BED_DIR = "/srv/isadoraair/carts/weather-beds"
#: Unit settings that are a station's own choice.  Differences in only these (and Description) never make a unit wrong.
SCHEDULE_KEYS = {"OnCalendar", "OnBootSec", "OnStartupSec", "OnUnitActiveSec", "OnUnitInactiveSec",
                 "RandomizedDelaySec", "AccuracySec", "Persistent", "FixedRandomDelay"}
LIMIT_KEYS = {"CPUQuota", "CPUWeight", "Nice", "MemoryMax", "MemoryHigh", "IOWeight", "TimeoutStartSec",
              "TimeoutSec", "Environment", "EnvironmentFile"}
COSMETIC_KEYS = {"Description", "Documentation"}
LIMITS_DROP_IN = "50-iweather-limits.conf"
OK, MISSING, DIFFERENT, NOTE = "ok", "missing", "different", "note"


class Refused(Exception):
    """A step that must not be done; nothing further is attempted."""


@dataclass
class Host:
    """Where things are.  Tests point every path somewhere else and record the commands."""
    root: Path
    user: str
    group: str
    unit_dir: Path = Path("/etc/systemd/system")
    station_file: Path = Path("/etc/isadoraair/iweather.json")
    updater_files: tuple = (Path("/etc/isadoraair/station.json"), Path("/etc/isadoraair/updater-station.json"))
    tts_launcher: Path = Path(TTS_LAUNCHER)
    music_bed_dir: Path = Path(MUSIC_BED_DIR)
    commands: list = field(default_factory=list)

    def run(self, argv, as_user=False, capture=False):
        if as_user and os.geteuid() == 0:
            argv = ["runuser", "-u", self.user, "--", *argv]
        self.commands.append(argv)
        return subprocess.run([str(a) for a in argv], check=not capture, text=True, capture_output=capture,
                              cwd="/", timeout=900)

    @property
    def weather_root(self):
        return self.root / "weather_ingest"

    @property
    def venv_python(self):
        return self.weather_root / "venv" / "bin" / "python"


def service_account(unit_dir):
    """The account the application runs as, from its installed service."""
    try:
        text = (unit_dir / "isadoraair-gunicorn.service").read_text()
    except OSError:
        return None
    found = re.findall(r"^User=(\S+)$", text, re.M)
    return found[-1] if found else None


def render(host, unit):
    text = (host.root / "deploy" / unit).read_text()
    text = text.replace("@@ISA_USER@@", host.user).replace("@@WEATHER_ROOT@@", str(host.weather_root))
    if "@@" in text:
        raise Refused(f"{unit}: the template has a placeholder this tool does not know.")
    return text


def data_dir(host):
    """The data directory the application uses, judged by the restore tooling's own path rules."""
    tool, env = host.root / "deploy/restore/content_root_safety.py", host.root / ".env"
    result = host.run([sys.executable, "-I", tool, "check", "--key", "WEATHER_DATA_DIR", "--env-file", env,
                       "--target-root", host.root, "--tooling-root", host.root], capture=True)
    if result.returncode != 0:
        raise Refused("WEATHER_DATA_DIR in .env is not a usable place: " + (result.stderr or "").strip()[-300:])
    return Path(result.stdout.strip().splitlines()[-1])


def settings(host):
    """The station's weather settings, or None when the application cannot say."""
    python = host.root / "venv/bin/python"
    if not python.exists():
        return None
    result = host.run([python, host.root / "manage.py", "dump_weather_config"], as_user=True, capture=True)
    try:
        return json.loads(result.stdout) if result.returncode == 0 else None
    except ValueError:
        return None


# What differs ---------------------------------------------------------------------------------------------------------

def _settings(text):
    """{(section, key): [values]} of a unit file, comments and blank lines left out."""
    found, section = {}, ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line
        elif "=" in line:
            key, value = line.split("=", 1)
            found.setdefault((section, key.strip()), []).append(value.strip())
    return found


def compare(installed, shipped):
    """How an installed unit differs from its shipped template: (kind, keys) with kind 'same', 'cosmetic' (only the
    description), 'local' (only schedules, limits or description) or 'other' (anything else, such as ExecStart, the
    account or the working directory); ``keys`` are the settings that differ."""
    have, want = _settings(installed), _settings(shipped)
    differing = sorted({key for key in have.keys() | want.keys() if have.get(key) != want.get(key)}, key=str)
    names = {key for _section, key in differing}
    if not differing:
        return "same", []
    if names <= COSMETIC_KEYS:
        return "cosmetic", sorted(names)
    if names <= COSMETIC_KEYS | SCHEDULE_KEYS | LIMIT_KEYS:
        return "local", sorted(names - COSMETIC_KEYS)
    return "other", sorted(names)


def drop_ins(host, unit):
    """The station's own override files for a unit: {file name: text}."""
    found = {}
    try:
        for path in sorted((host.unit_dir / f"{unit}.d").glob("*.conf")):
            found[path.name] = path.read_text()
    except OSError:
        pass
    return found


def _drop_in_words(files, weather_root):
    """(wrong?, words) for a unit's override files: what they set, and whether one runs something outside weather_root."""
    parts, wrong = [], False
    for name, text in files.items():
        settings_ = _settings(text)
        keys = sorted({key for _section, key in settings_})
        shown = [f"{key}={'; '.join(v for v in values if v)}" for (_s, key), values in sorted(settings_.items())
                 if key in SCHEDULE_KEYS]
        parts.append(f"{name} ({', '.join(shown or keys)})")
        for (_s, key), values in settings_.items():
            if key == "ExecStart" and any(v and str(weather_root) not in v for v in values):
                wrong = True
    return wrong, "; ".join(parts)


# What is there -------------------------------------------------------------------------------------------------------

def inspect(host):
    """[(state, subject, words)], in the order an operator would work."""
    rows = []
    add = lambda state, subject, words: rows.append((state, subject, words))       # noqa: E731

    try:
        where = data_dir(host)
        if not where.is_dir():
            add(MISSING, "data directory", f"{where} does not exist (--data-dir).")
        elif where.stat().st_uid != pwd.getpwnam(host.user).pw_uid:
            add(DIFFERENT, "data directory", f"{where} does not belong to {host.user}, so nothing can be written "
                                             "there (--data-dir).")
        else:
            owner = pwd.getpwnam(host.user).pw_uid
            foreign = sorted(entry.name for entry in os.scandir(where)
                             if entry.stat(follow_symlinks=False).st_uid != owner)
            if foreign:
                add(DIFFERENT, "data directory", f"{where}: {len(foreign)} file(s) there do not belong to {host.user} "
                                                 f"({', '.join(foreign[:5])}). Look at them, then correct their owner.")
            else:
                add(OK, "data directory", str(where))
    except Refused as why:
        add(DIFFERENT, "data directory", str(why))
    except PermissionError:
        add(NOTE, "data directory", ".env is not readable by this account; run this with sudo to check it.")

    if not host.venv_python.exists():
        add(MISSING, "Python environment", f"{host.weather_root}/venv does not exist (--venv).")
    elif host.run([host.venv_python, "-c", "import requests"], as_user=True, capture=True).returncode:
        add(DIFFERENT, "Python environment", "It is there, but its packages are incomplete (--venv).")
    else:
        add(OK, "Python environment", str(host.weather_root / "venv"))

    if host.tts_launcher.exists():
        add(OK, "speech", f"{host.tts_launcher} is installed. Test the announcers' voices in the Admin.")
    else:
        add(MISSING, "speech", f"{host.tts_launcher} is not installed: see deploy/restore/70-tts.sh. This tool does "
                               "not install it.")

    if host.station_file.exists():
        mode = host.station_file.stat().st_mode & 0o777
        add(DIFFERENT if mode & 0o007 else OK, "station-local file",
            f"{host.station_file}, mode {mode:04o}" + (": other accounts can use it; chmod 0640." if mode & 7 else ""))
    else:
        add(NOTE, "station-local file", f"{host.station_file} does not exist; it is optional (--station-file).")

    for name in UNITS:
        for unit in (f"{name}.service", f"{name}.timer"):
            installed = host.unit_dir / unit
            if not installed.exists():
                add(MISSING, unit, "not installed (--units).")
                continue
            text, shipped = installed.read_text(), render(host, unit)
            kind, keys = compare(text, shipped)
            if text == shipped or kind == "same":
                add(OK, unit, "as shipped")
            elif unit.endswith(".service") and str(host.weather_root) not in text:
                add(DIFFERENT, unit, f"does not run {host.weather_root} (--replace-units).")
            elif kind == "cosmetic":
                add(NOTE, unit, "as shipped except its description, which is out of date. Harmless; "
                                "--replace-units refreshes it.")
            elif kind == "local":
                add(NOTE, unit, f"a local choice ({', '.join(keys)}); kept as it is, and not replaced by "
                                "--replace-units.")
            else:
                add(DIFFERENT, unit, f"differs from the shipped template in {', '.join(keys)}, perhaps on purpose. "
                                     "Compare before --replace-units.")
            files = drop_ins(host, unit)
            if files:
                wrong, words = _drop_in_words(files, host.weather_root)
                if wrong:
                    add(DIFFERENT, f"{unit} overrides", f"{words}: runs something outside {host.weather_root}. "
                                                        "Correct the override by hand; this tool never edits one.")
                else:
                    add(NOTE, f"{unit} overrides", f"local settings in {words}; never changed by this tool.")
        enabled = host.run(["systemctl", "is-enabled", f"{name}.timer"], capture=True).stdout.strip()
        add(NOTE, f"{name}.timer", f"is {enabled or 'not installed'}")

    if host.music_bed_dir.is_dir():
        owner = pwd.getpwnam(host.user).pw_uid
        if host.music_bed_dir.stat().st_uid != owner:
            add(DIFFERENT, "music bed folder", f"{host.music_bed_dir} does not belong to {host.user}, so uploads "
                                               "cannot be saved there (--music-bed-dir).")
        else:
            add(OK, "music bed folder", str(host.music_bed_dir))
    else:
        add(NOTE, "music bed folder", f"{host.music_bed_dir} does not exist yet. It is optional: the Admin creates "
                                      "it at the first upload, or use --music-bed-dir.")

    for path in host.updater_files:
        try:
            values = json.loads(path.read_text()).get("render_values") or {}
        except FileNotFoundError:
            continue
        except PermissionError:
            add(NOTE, "updater", f"{path} is not readable by this account; run this with sudo to check it.")
            continue
        except (ValueError, AttributeError):
            continue                                                # the updater reports its own broken files
        if values.get("weather_root") not in (None, str(host.weather_root)):
            add(DIFFERENT, "updater", f"render_values.weather_root in {path} is not {host.weather_root}. The "
                                      "updater's configuration is protected: correct it by its own procedure "
                                      "(docs/IWEATHER_PROVISIONING.md).")
    return rows


# The steps -----------------------------------------------------------------------------------------------------------

def make_data_dir(host):
    where = data_dir(host)
    if where.is_dir() and where.stat().st_uid == pwd.getpwnam(host.user).pw_uid:
        return f"{where} already belongs to {host.user} and was not changed."
    host.run([sys.executable, "-I", host.root / "deploy/restore/content_root_safety.py", "establish", "--root", where,
              "--owner", f"{host.user}:{host.group}", "--mode", "0755"])
    return f"{where} belongs to {host.user}:{host.group}. Files already in it were not changed."


def make_venv(host):
    requirements = host.weather_root / "requirements.txt"
    if not host.venv_python.exists():
        host.run([sys.executable, "-m", "venv", host.weather_root / "venv"], as_user=True)
    host.run([host.venv_python, "-m", "pip", "install", "-r", requirements], as_user=True)
    host.run([host.venv_python, "-c", "import requests"], as_user=True)
    return f"{host.weather_root}/venv has the packages of {requirements.name}."


def make_music_bed_dir(host):
    where = host.music_bed_dir
    if where.parent.name != "carts" or not where.parent.is_dir():
        raise Refused(f"{where.parent} does not exist. The FX Cart folder belongs to the station's content restore "
                      "(deploy/restore/40); this tool does not create it.")
    if where.is_dir():
        return f"{where} was already there and was not changed."
    where.mkdir(mode=0o755)
    os.chown(where, pwd.getpwnam(host.user).pw_uid, grp.getgrnam(host.group).gr_gid)
    return (f"{where} belongs to {host.user}:{host.group}. It is inside the FX Cart folder, so every backup and "
            "restore of station content already includes it.")


def make_station_file(host):
    if host.station_file.exists():
        return f"{host.station_file} is already there and was not changed."
    host.station_file.parent.mkdir(mode=0o755, exist_ok=True)
    handle = os.open(host.station_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(handle, "w") as out:
        out.write("{}\n")
        os.fchown(out.fileno(), 0, grp.getgrnam(host.group).gr_gid)
        os.fchmod(out.fileno(), 0o640)
    return f"{host.station_file} was created, empty, readable by root and {host.group} only."


def _install(host, path, text):
    path.parent.mkdir(mode=0o755, exist_ok=True)
    staged = path.with_name(f".{path.name}.iweather-tmp")
    staged.write_text(text)
    staged.chmod(0o644)
    os.replace(staged, path)


def install_units(host, replace):
    done, kept = [], []
    for unit in (f"{name}.{kind}" for name in UNITS for kind in ("service", "timer")):
        path, text = host.unit_dir / unit, render(host, unit)
        if path.is_symlink():
            raise Refused(f"{path} is a symbolic link (a masked unit?); resolve that first.")
        if path.exists() and (not replace or path.read_text() == text):
            continue
        if path.exists() and compare(path.read_text(), text)[0] == "local":
            kept.append(unit)                       # a deliberate schedule or limit is never overwritten
            continue
        if path.exists():
            _install(host, path.with_name(f"{unit}.before-iweather"), path.read_text())
        _install(host, path, text)
        done.append(unit)
    if done:
        host.run(["systemctl", "daemon-reload"])
    said = f"Installed: {', '.join(done) or 'nothing; all units were there'}. No timer was enabled."
    if kept:
        said += f" Kept as the station's own (a local schedule or limits): {', '.join(kept)}."
    return said


def set_limits(host, cpu_quota, nice):
    if cpu_quota is None and nice is None:
        raise Refused("--limits needs --cpu-quota, --nice or both.")
    lines = ["# This station's limits for routine weather speech (deploy/provision_iweather.py --limits).",
             "# Delete this file and run `systemctl daemon-reload` to remove them.", "[Service]"]
    lines += [f"CPUQuota={cpu_quota}%"] if cpu_quota is not None else []
    lines += [f"Nice={nice}"] if nice is not None else []
    for name in SPEECH:
        _install(host, host.unit_dir / f"{name}.service.d" / LIMITS_DROP_IN, "\n".join(lines) + "\n")
    host.run(["systemctl", "daemon-reload"])
    return (f"{', '.join(line for line in lines if '=' in line and not line.startswith('#'))} for the routine speech "
            "services. Alert polling and alert speech are not limited.")


def enable(host, wanted):
    blocking = [f"{subject}: {words}" for state, subject, words in inspect(host)
                if state in (MISSING, DIFFERENT) and subject in ("data directory", "Python environment", "speech")]
    if blocking:
        raise Refused("Not ready, so nothing is enabled. " + " ".join(blocking))
    told = settings(host)
    if told is None:
        raise Refused("The application did not give its weather settings, so nothing is enabled.")
    timers = []
    for feature in wanted:
        units, product = FEATURES[feature]
        if product and (told.get("products") or {}).get(product) is not True:
            raise Refused(f"{feature} is not On under Audio Products in the Admin, so nothing is enabled.")
        for name in units:
            if not all((host.unit_dir / f"{name}.{kind}").exists() for kind in ("service", "timer")):
                raise Refused(f"{name} is not installed (--units), so nothing is enabled.")
            timers.append(f"{name}.timer")
    host.run(["systemctl", "enable", "--now", *timers])
    return f"Enabled and started: {', '.join(timers)}."


# Command line --------------------------------------------------------------------------------------------------------

def _features(text):
    names = [name.strip() for name in text.split(",") if name.strip()]
    unknown = [name for name in names if name not in FEATURES]
    if unknown or not names:
        raise argparse.ArgumentTypeError(f"choose from {', '.join(FEATURES)}")
    return names


def _between(low, high):
    def parse(text):
        if not text.lstrip("-").isdigit() or not low <= int(text) <= high:
            raise argparse.ArgumentTypeError(f"a whole number from {low} to {high}")
        return int(text)
    return parse


def parser():
    p = argparse.ArgumentParser(description="Provision iWeather on this computer (shows the state unless --apply).")
    p.add_argument("--apply", action="store_true", help="do the steps named below; without it nothing is changed")
    p.add_argument("--root", type=Path, default=Path("/opt/isadoraair"),
                   help="the installed application (default: /opt/isadoraair)")
    p.add_argument("--user", help="service account (default: the one isadoraair-gunicorn.service runs as)")
    for step in ("data-dir", "venv", "station-file", "units", "replace-units", "limits", "music-bed-dir"):
        p.add_argument(f"--{step}", action="store_true")
    p.add_argument("--cpu-quota", type=_between(25, 1600), metavar="PERCENT", help="100 is one whole core")
    p.add_argument("--nice", type=_between(0, 19), metavar="N")
    p.add_argument("--enable", type=_features, default=[], metavar="LIST", help=", ".join(FEATURES))
    return p


def steps(args):
    chosen = []
    if args.data_dir:
        chosen.append(("data directory", make_data_dir))
    if args.venv:
        chosen.append(("Python environment", make_venv))
    if args.station_file:
        chosen.append(("station-local file", make_station_file))
    if args.units or args.replace_units:
        chosen.append(("units", lambda host: install_units(host, args.replace_units)))
    if args.limits:
        chosen.append(("limits", lambda host: set_limits(host, args.cpu_quota, args.nice)))
    if args.music_bed_dir:
        chosen.append(("music bed folder", make_music_bed_dir))
    if args.enable:
        chosen.append(("timers", lambda host: enable(host, args.enable)))
    return chosen


def main(argv=None, host=None):
    args = parser().parse_args(argv)
    if host is None:
        user = args.user or service_account(Path("/etc/systemd/system"))
        if not user:
            print("The service account is not known: isadoraair-gunicorn.service is not installed. Give --user.")
            return 2
        try:
            account = pwd.getpwnam(user)
        except KeyError:
            print(f"There is no account {user}.")
            return 2
        if account.pw_uid == 0:
            print("iWeather does not run as root. Give the application's own account with --user.")
            return 2
        # Not resolved: /opt/isadoraair may be a link, and the units name it as it is.
        host = Host(Path(os.path.abspath(args.root)), user, grp.getgrgid(account.pw_gid).gr_name)
    if not (host.root / "manage.py").is_file() or not host.weather_root.is_dir():
        print(f"{host.root} is not an IsadoraAir application directory.")
        return 2

    chosen = steps(args)
    if args.apply and not chosen:
        print("--apply needs at least one step; see --help.")
        return 2
    if args.apply and os.geteuid() != 0:
        print("--apply needs root (sudo): it sets ownership and installs system units.")
        return 2
    print(f"iWeather on {host.root}, running as {host.user}:{host.group}\n")
    if args.apply:
        for name, step in chosen:
            try:
                print(f"[done] {name}: {step(host)}")
            except Refused as why:
                print(f"[refused] {name}: {why}")
                return 1
            except (OSError, subprocess.SubprocessError) as why:
                print(f"[failed] {name}: {why}\nLater steps were not attempted.")
                return 1
        print()
    for state, subject, words in inspect(host):
        print(f"[{state}] {subject}: {words}")
    if not args.apply:
        named = ", ".join(name for name, _step in chosen)
        print(f"\nNothing was changed. With --apply these steps would run: {named or 'none named'}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
