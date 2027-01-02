"""Runtime discovery of ALSA audio devices via aplay/arecord.

Returns lists of (value, label) tuples suitable for a Django ChoiceField.
Value is the ALSA device path consumed by GStreamer's alsasink/alsasrc
(e.g. "plughw:2,0"); label is a human-friendly description.
"""

from dataclasses import dataclass
from pathlib import Path
import re
import subprocess

_LINE_RE = re.compile(
    r"^card (\d+): .+? \[(.+?)\], device (\d+): .+? \[(.+?)\]"
)


def _enumerate(cmd):
    try:
        result = subprocess.run(
            [cmd, "-l"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []

    devices = []
    for line in result.stdout.splitlines():
        m = _LINE_RE.match(line)
        if not m:
            continue
        card, card_name, device, device_name = m.groups()
        value = f"plughw:{card},{device}"
        label = f"{value} — {card_name} / {device_name}"
        devices.append((value, label))
    return devices


def list_output_devices():
    return _enumerate("aplay")


def list_input_devices():
    return _enumerate("arecord")


_ASOUND_CARDS_PATH = Path("/proc/asound/cards")
_ASOUND_CARD_RE = re.compile(
    r"^\s*(\d+)\s+\[([^]]+)\]\s*:\s*(.+?)\s+-\s+(.+?)\s*$"
)
_PCM_CARD_RE = re.compile(
    r"^card\s+\d+:\s+(\S+)\s+\[.+?\],\s+device\s+(\d+):",
    re.IGNORECASE,
)
_USB_LOCATION_RE = re.compile(r"\bat\s+(usb-[^,\s]+)", re.IGNORECASE)


@dataclass(frozen=True)
class AlsaCardIdentity:
    """One stable ALSA card identity discovered from the live host.

    ``card_id`` is the only value persisted by the admin. The numeric index
    and all descriptive fields are display-time metadata; in particular, a
    USB location helps distinguish otherwise identical interfaces without
    changing the existing ``alsa_card_id`` identity semantics.
    """

    card_index: int
    card_id: str
    driver: str
    name: str
    description: str
    usb_location: str | None
    capabilities: frozenset[str]

    @property
    def label(self):
        description = self.description
        if " at " in description:
            description = description.split(" at ", 1)[0].strip()
        parts = [self.card_id, self.name]
        if description:
            parts.append(description)
        if self.usb_location:
            parts.append(self.usb_location)
        return " — ".join(parts)


def parse_alsa_cards(text):
    """Parse ``/proc/asound/cards`` into structured identity metadata.

    Malformed entries are skipped individually so one unfamiliar driver line
    cannot make the Hardware Config admin unavailable.
    """

    cards = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = _ASOUND_CARD_RE.match(line)
        if not match:
            continue
        card_index, card_id, driver, name = match.groups()
        description = ""
        if index + 1 < len(lines) and not _ASOUND_CARD_RE.match(lines[index + 1]):
            description = lines[index + 1].strip()
        usb_match = _USB_LOCATION_RE.search(description)
        cards.append(
            AlsaCardIdentity(
                card_index=int(card_index),
                card_id=card_id.strip(),
                driver=driver.strip(),
                name=name.strip(),
                description=description,
                usb_location=usb_match.group(1) if usb_match else None,
                capabilities=frozenset(),
            )
        )
    return cards


def _list_pcm_card_ids(command):
    """Return stable IDs with a device-0 PCM for ``command``.

    Production's ``alsa_card_id`` resolver intentionally constructs
    ``plughw:CARD=<id>,DEV=0``. A card that exposes the requested direction
    only on device 1+ is therefore not a usable stable-identity target even
    though aplay/arecord lists it.
    """

    try:
        result = subprocess.run(
            [command, "-l"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return set()

    return {
        match.group(1)
        for line in result.stdout.splitlines()
        if (match := _PCM_CARD_RE.match(line)) and match.group(2) == "0"
    }


def list_alsa_card_identities(direction):
    """Discover stable ALSA card IDs usable in one audio direction.

    ``direction`` is ``"playback"`` or ``"capture"``. Cards are read from
    ``/proc/asound/cards`` for descriptive metadata, then cross-referenced by
    short card ID (never numeric index) with device 0 from ``aplay -l`` or
    ``arecord -l``. Requiring device 0 mirrors production's hardcoded
    ``plughw:CARD=<id>,DEV=0`` resolver contract. Any discovery failure safely
    returns no live choices; the admin separately preserves an object's
    configured identity as unavailable.
    """

    command_by_direction = {"playback": "aplay", "capture": "arecord"}
    if direction not in command_by_direction:
        raise ValueError(f"Unsupported ALSA direction: {direction!r}")

    try:
        cards_text = _ASOUND_CARDS_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    capable_ids = _list_pcm_card_ids(command_by_direction[direction])
    capability = frozenset({direction})
    return [
        AlsaCardIdentity(
            card_index=card.card_index,
            card_id=card.card_id,
            driver=card.driver,
            name=card.name,
            description=card.description,
            usb_location=card.usb_location,
            capabilities=capability,
        )
        for card in parse_alsa_cards(cards_text)
        if card.card_id in capable_ids
    ]


_SCONTROL_RE = re.compile(r"^Simple mixer control '(.*)',(\d+)$")
_CHANNEL_RE = re.compile(r"^\s*[^:]+:\s+(?P<body>.*\[.*)$")
_PCT_RE = re.compile(r"\[(\d+)%\]")
_SWITCH_RE = re.compile(r"\[(on|off)\]")
_ENUM_ITEM_RE = re.compile(r"'((?:[^'\\]|\\.)*)'")
_ELEMENT_RE = re.compile(r"^numid=\d+,iface=MIXER,name='(.*?)'(?:,index=(\d+))?(?:,\w+=\d+)*$")
_ACCESS_RE = re.compile(r"^\s+; type=(\w+),access=(\S+?),")
_ELEMENT_KIND_RE = re.compile(r"^(?:(Playback|Capture) )?(Volume|Switch|Route|Enum|Source)$")

PLAYBACK, CAPTURE = "playback", "capture"
#: Whether a control can be set (its ``access``). Only what the card confirms as writable ever is; nothing is tried out.
WRITABLE, READ_ONLY, ACCESS_UNKNOWN = "writable", "read_only", "unknown"
#: How long one amixer call may take. A disconnected or busy card answers late or not at all.
AMIXER_TIMEOUT_SECONDS = 5


def _amixer(card, *arguments):
    """(output, problem) of one amixer call; exactly one of them is None."""
    try:
        result = subprocess.run(["amixer", "-c", str(card), *arguments],
                                capture_output=True, text=True, timeout=AMIXER_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        return None, "the sound card did not answer in time"
    except OSError as exc:
        return None, f"amixer could not be run ({exc.strerror or type(exc).__name__})"
    if result.returncode != 0:
        lines = [line.strip() for line in (result.stderr or "").splitlines() if line.strip()]
        return None, (lines[-1] if lines else f"amixer ended with code {result.returncode}")[:200]
    return result.stdout, None


def _channels(block, direction):
    """What the channels of one ``scontents`` block hold, for one direction or (None) for a control common to both."""
    bodies = []
    for line in block:
        match = _CHANNEL_RE.match(line)
        if not match or line.lstrip().startswith(("Limits:", "Items:", "Item0:", "Capabilities:")):
            continue
        # "Playback 30 [30%] [on] Capture 20 [50%] [off]" may stand on one line.
        sections = re.split(r"\b(Playback|Capture)\b", match["body"])
        if len(sections) == 1:
            bodies.append(sections[0])
        else:
            bodies += [body for name, body in zip(sections[1::2], sections[2::2])
                       if direction is None or name.lower() == direction]
    return ([int(m.group(1)) for body in bodies if (m := _PCT_RE.search(body))],
            [m.group(1) == "on" for body in bodies if (m := _SWITCH_RE.search(body))])


def _limits(block, direction):
    for line in block:
        if line.strip().startswith("Limits:"):
            found = re.findall(r"(?:(Playback|Capture)\s+)?(-?\d+)\s*-\s*(-?\d+)", line)
            for name, low, high in found:
                if direction is None or not name or name.lower() == direction:
                    return int(low), int(high)
    return None, None


def parse_mixer_contents(text):
    """The controls of ``amixer scontents`` (or ``sget``), in its order.

    What a control can do is read from its ``Capabilities`` line, never from its name or its values: ``pvolume``/``pswitch`` act on
    playback, ``cvolume``/``cswitch`` on capture, plain ``volume``/``switch`` on both as one. A control with separate playback and
    capture values is two entries here, because they are set apart. An entry with a volume offers its volume; an entry of a
    control without one offers its switch. Whether it can be set is not in this list (``_mark_access``)."""
    blocks = []
    for line in text.splitlines():
        match = _SCONTROL_RE.match(line)
        if match:
            blocks.append((match.group(1), match.group(2), []))
        elif blocks:
            blocks[-1][2].append(line)
    controls = []
    for name, index, block in blocks:
        caps = next((set(line.split(":", 1)[1].split()) for line in block if line.strip().startswith("Capabilities:")), set())
        target = f"{name},{index}"
        # The label only names the index when this card has several controls of the name.
        label = name.strip() if index == "0" else f"{name.strip()} ({index})"
        common = {"control_id": target, "target": target, "name": name, "index": index, "label": label, "direction": None,
                  "separate": False, "access": ACCESS_UNKNOWN, "has_volume": False, "has_switch": False, "has_enum": False,
                  "min": None, "max": None, "value_pct": None, "on": None, "enum_items": [], "enum_value": None}
        if caps & {"enum", "penum", "cenum"}:
            items = next((_ENUM_ITEM_RE.findall(line) for line in block if line.strip().startswith("Items:")), [])
            current = next((_ENUM_ITEM_RE.findall(line) for line in block if line.strip().startswith("Item0:")), [])
            controls.append({**common, "has_enum": True, "enum_items": items, "enum_value": current[0] if current else None,
                             "direction": CAPTURE if "cenum" in caps else PLAYBACK if "penum" in caps else None})
            continue
        kind = "volume" if caps & {"volume", "pvolume", "cvolume"} else "switch" if caps & {"switch", "pswitch", "cswitch"} else None
        if kind is None:
            continue
        directions = [d for d, capability in ((PLAYBACK, f"p{kind}"), (CAPTURE, f"c{kind}")) if capability in caps]
        separate = len(directions) == 2
        for direction in directions or [None]:
            percents, switches = _channels(block, direction)
            low, high = _limits(block, direction) if kind == "volume" else (None, None)
            controls.append({
                **common, "direction": direction, "separate": separate,
                "control_id": f"{target},capture" if separate and direction == CAPTURE else target,
                "label": f"{label} ({direction})" if separate else label,
                "has_volume": kind == "volume",
                "has_switch": bool({"switch", {PLAYBACK: "pswitch", CAPTURE: "cswitch", None: "switch"}[direction]} & caps),
                "min": low, "max": high, "value_pct": percents[0] if percents else None,
                "on": switches[0] if switches else None, "percents": percents, "switches": switches,
            })
    return controls


def _mark_access(controls, elements_text):
    """Set each control's ``access`` from its card elements (``amixer contents``); the simple mixer does not tell. Without an element
    that is certainly the control's, or if its elements disagree or are inactive, it stays unknown."""
    elements, current = [], None
    for line in elements_text.splitlines():
        if line.startswith("numid="):
            match = _ELEMENT_RE.match(line)
            current = (match.group(1), match.group(2) or "0") if match else None
        elif current and (match := _ACCESS_RE.match(line)):
            flags = match.group(2)
            access = READ_ONLY if "w" not in flags else ACCESS_UNKNOWN if "i" in flags else WRITABLE
            elements.append((*current, match.group(1) == "ENUMERATED", access))
            current = None
    for control in controls:
        kinds = None if control["has_enum"] else ("Volume",) if control["has_volume"] else ("Switch", "Route")
        found = set()
        for name, index, is_enum, access in elements:
            if index != control["index"] or is_enum != control["has_enum"] or not name.startswith(control["name"]):
                continue
            if name.strip() != control["name"].strip():
                kind = _ELEMENT_KIND_RE.match(name[len(control["name"]):].strip())
                if not kind or (kinds and kind.group(2) not in kinds):
                    continue
                if control["direction"] and kind.group(1) and kind.group(1).lower() != control["direction"]:
                    continue
            found.add(access)
        control["access"] = found.pop() if len(found) == 1 else ACCESS_UNKNOWN
    return controls


def mixer_card_identity(card):
    """What tells this card from another one under the same number: its id, name and USB location; None if that is not known."""
    try:
        text = _ASOUND_CARDS_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = [c for c in parse_alsa_cards(text) if c.card_index == card]
    return (found[0].card_id, found[0].driver, found[0].name, found[0].usb_location) if len(found) == 1 else None


def list_mixer_controls(card):
    """The simple-mixer controls of ``card`` (its number), as ``parse_mixer_contents`` describes them; [] when it cannot be read.
    If the card does not tell which of them can be set, that is unknown for all.

    ``amixer`` can list one name at several indices ('Headphone',0 and 'Headphone',1) that are distinct controls, so every
    control is addressed by its full "name,index" throughout."""
    text, _problem = _amixer(card, "scontents")
    if text is None:
        return []
    elements, _problem = _amixer(card, "contents")
    return _mark_access(parse_mixer_contents(text), elements or "")


def mixer_value(control):
    """The value a control has, in the form the admin page edits."""
    if control["has_enum"]:
        return control["enum_value"]
    return control["value_pct"] if control["has_volume"] else control["on"]


def mixer_arguments(control, value):
    """The words that set ``value`` with ``amixer sset``. A capture switch answers to cap/nocap only ("on" is refused)."""
    if control["has_enum"]:
        return [control["target"], str(value)]
    if not control["has_volume"]:
        words = ("nocap", "cap") if control["direction"] == CAPTURE else ("off", "on")
        return [control["target"], words[bool(value)]]
    # Without a direction, amixer would set playback AND capture of a control that has both.
    return [control["target"], *([control["direction"]] if control["separate"] else []), f"{value}%"]


@dataclass(frozen=True)
class MixerResult:
    """``applied``: the card holds the value now, and ``value`` is what it really holds. Else ``problem`` tells why not.
    ``reachable`` is False when the card did not answer, so that trying its other controls is pointless."""

    applied: bool
    value: object = None
    problem: str = ""
    reachable: bool = True


def set_mixer_control(card, control, value):
    """Set one control and read it back. Only what the card then reports counts: amixer can succeed without an effect."""
    if control["access"] != WRITABLE:
        return MixerResult(False, problem="the sound card only reports this value" if control["access"] == READ_ONLY
                           else "it could not be confirmed that it can be changed")
    if control["has_enum"] and value not in control["enum_items"]:
        return MixerResult(False, problem="the sound card does not offer this choice")
    if control["has_volume"] and not (isinstance(value, int) and 0 <= value <= 100):
        return MixerResult(False, problem="the value must be between 0 and 100 %")
    output, refused = _amixer(card, "sset", *mixer_arguments(control, value))
    text, unread = _amixer(card, "sget", control["target"])
    now = next((c for c in parse_mixer_contents(text or "") if c["control_id"] == control["control_id"]), None)
    if now is None:
        return MixerResult(False, problem=refused or unread or "the value could not be read back", reachable=False)
    actual = mixer_value(now)
    if refused:
        return MixerResult(False, actual, refused)
    if control["has_volume"]:
        # A control of few steps takes the nearest one.
        steps = (now["max"] or 0) - (now["min"] or 0)
        reached = now["percents"] and all(abs(p - value) <= (100 / steps if steps > 0 else 0) + 1 for p in now["percents"])
    elif control["has_switch"] and not control["has_enum"]:
        reached = now["switches"] and all(s is bool(value) for s in now["switches"])
    else:
        reached = actual == value
    if not reached:
        return MixerResult(False, actual, "the sound card accepted the command but kept another value")
    return MixerResult(True, actual)
