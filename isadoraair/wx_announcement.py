"""Station identity in spoken weather: the small set of placeholders an operator may use, and nothing more.

This is substitution, not a template language: ``{name}`` is replaced by the named value.  There are no
expressions, formats, conditions or nesting, and any other use of a brace is refused when the setting is saved.
Pure Python, shared by the Admin and ``weather_ingest``.
"""
from __future__ import annotations

import re

#: placeholder -> what the Admin says about it
PLACEHOLDERS = {
    "station_name": "the spoken station name",
    "frequency": "the spoken frequency or identification",
    "locality": "the locality",
    "announcer": "the announcer on duty, short name",
    "announcer_signoff": "that announcer's own signoff",
    "time_of_day": "morning, afternoon or evening",
}
#: placeholder -> the setting it needs (a saved text may not use a placeholder whose setting is blank)
NEEDS = {"station_name": "spoken_station_name", "frequency": "spoken_frequency", "locality": "spoken_locality"}
MAX_LENGTH = 300
_NAME = re.compile(r"\{([a-z_]+)\}")


def problems(text, identity):
    """Why ``text`` cannot be used with ``identity`` (the stored settings), as sentences; empty when it can."""
    found = []
    used = _NAME.findall(text)
    for name in dict.fromkeys(used):
        if name not in PLACEHOLDERS:
            found.append(f"{{{name}}} is not a placeholder. Use: "
                         + ", ".join(f"{{{known}}}" for known in PLACEHOLDERS) + ".")
        elif name in NEEDS and not (identity.get(NEEDS[name]) or "").strip():
            found.append(f"{{{name}}} is used, but {PLACEHOLDERS[name]} is blank.")
    if re.search(r"[{}]", _NAME.sub("", text)):
        found.append("Braces are only for placeholders such as {station_name}.")
    if any(not c.isprintable() for c in text):
        found.append("Use one line of plain text.")
    if len(text) > MAX_LENGTH:
        found.append(f"Use at most {MAX_LENGTH} characters.")
    return found


def time_of_day(hour):
    return "morning" if hour < 12 else "afternoon" if hour < 17 else "evening"


def render(text, values):
    """``text`` with its placeholders replaced.  A placeholder without a value disappears, with its spare space."""
    spoken = _NAME.sub(lambda match: str(values.get(match[1]) or ""), text or "")
    return " ".join(spoken.split())


def values(identity, voice, hour):
    return {
        "station_name": identity.get("spoken_station_name"), "frequency": identity.get("spoken_frequency"),
        "locality": identity.get("spoken_locality"), "announcer": voice.get("name"),
        "announcer_signoff": voice.get("signoff"), "time_of_day": time_of_day(hour),
    }


def opening(identity, voice, hour):
    """What is said before the weather: the optional greeting and the station's own introduction."""
    parts = []
    if identity.get("time_of_day_greeting"):
        parts.append(f"Good {time_of_day(hour)}.")
    parts.append(render(identity.get("forecast_intro"), values(identity, voice, hour)))
    return " ".join(part for part in parts if part)


def closing(identity, voice, hour):
    """The station's own signoff, or the standard one from whatever identity is set."""
    if (identity.get("forecast_signoff") or "").strip():
        return render(identity["forecast_signoff"], values(identity, voice, hour))
    station = " ".join(part.strip() for part in (identity.get("spoken_station_name") or "",
                                                 identity.get("spoken_frequency") or "") if part.strip())
    signoff = (voice.get("signoff") or "").strip()
    if station and signoff:
        return f"For {station}, {signoff}"
    return f"You're listening to {station}." if station else signoff
