"""iWeather's station-local private settings, and how iWeather identifies itself to the NWS.

The file (``settings.IWEATHER_STATION_CONFIG``, normally ``/etc/isadoraair/iweather.json``) is optional and lives
outside the repository and outside the database: it holds what must not appear in Git, the Admin, logs, exports or
Weather Health.  ``deploy/iweather-station.example.json`` is the template and ``docs/IWEATHER_OBSERVATIONS.md`` the
operator documentation.  Pure Python: no Django import.

Nothing here ever puts a value from the file in an error message; problems name the setting only.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PATH = "/etc/isadoraair/iweather.json"
MAX_BYTES = 64 * 1024

#: The NWS asks every client to identify its application; contact information is optional
#: (https://www.weather.gov/documentation/services-web-api, "Authentication", read 2026-12-18).
PRODUCT = "IsadoraAir-iWeather/1.0"
_CONTACT = re.compile(r"[A-Za-z0-9@._+:/~-]{3,120}")
_KEYS = {"gw3000": {"passkey", "allowed_networks"}, "nws": {"contact"}}

MISSING, OK, INVALID = "missing", "ok", "invalid"


def user_agent(contact=""):
    return f"{PRODUCT} ({contact})" if contact else PRODUCT


@dataclass(frozen=True)
class StationConfig:
    state: str = MISSING
    problems: tuple = ()
    passkey: str = ""
    allowed_networks: tuple = ()
    nws_contact: str = ""
    readable_by_everyone: bool = False

    @property
    def user_agent(self):
        return user_agent(self.nws_contact)

    @property
    def gateway_restricted(self):
        return bool(self.passkey or self.allowed_networks)

    def __repr__(self):                       # never the values
        return f"StationConfig(state={self.state!r}, problems={self.problems!r})"


def load(path=DEFAULT_PATH):
    """Read the file.  Never raises: a file that exists but cannot be used is INVALID, which the gateway receiver
    treats as "refuse" -- a typing mistake must not silently remove a restriction."""
    path = Path(path)
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            return StationConfig(INVALID, ("The file is not an ordinary small text file.",))
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return StationConfig()
    except PermissionError:
        return StationConfig(INVALID, ("The file cannot be read by the IsadoraAir service account.",))
    except (OSError, ValueError):             # JSON and decoding errors are ValueErrors; their text may quote the file
        return StationConfig(INVALID, ("The file is not valid JSON.",))
    return _parse(raw, bool(info.st_mode & stat.S_IROTH))


def _parse(raw, readable_by_everyone):
    problems, networks = [], []
    if not isinstance(raw, dict):
        return StationConfig(INVALID, ("The file must contain one JSON object.",))
    sections = {}
    for name, allowed in _KEYS.items():
        section = raw.get(name, {})
        if not isinstance(section, dict):
            problems.append(f"{name} must be an object.")
            section = {}
        unknown = sorted(set(section) - allowed)
        if unknown:
            problems.append(f"{name} has {len(unknown)} setting(s) that are not known; check the spelling.")
        sections[name] = section
    if set(raw) - set(_KEYS) - {"_comment"}:
        problems.append("There is a section that is not known; only gw3000 and nws are used.")

    passkey = sections["gw3000"].get("passkey", "")
    if not isinstance(passkey, str) or len(passkey) > 200 or (passkey and not passkey.isprintable()):
        problems.append("gw3000.passkey must be text.")
        passkey = ""
    listed = sections["gw3000"].get("allowed_networks", [])
    if not isinstance(listed, list):
        problems.append("gw3000.allowed_networks must be a list.")
        listed = []
    for position, entry in enumerate(listed, start=1):
        try:
            networks.append(ipaddress.ip_network(entry if isinstance(entry, str) else "", strict=False))
        except ValueError:
            problems.append(f"gw3000.allowed_networks entry {position} is not an address or network.")
    contact = sections["nws"].get("contact", "")
    if not isinstance(contact, str) or (contact and not _CONTACT.fullmatch(contact)):
        problems.append("nws.contact must be one e-mail address or web address.")
        contact = ""
    return StationConfig(INVALID if problems else OK, tuple(problems), passkey.strip(), tuple(networks), contact,
                         readable_by_everyone)
