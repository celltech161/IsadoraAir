"""A stand-in for the ``amixer`` program, for tests that must never reach a sound card.

Its answers were taken from the real program (alsa-utils 1.2.15) reading a simulated card: which words each kind of control
accepts, its output and its exit codes. The Scarlett Solo control names and kinds are those of the Linux driver."""
import re
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

KINDS = {"pvolume": ("Playback Volume", "INTEGER"), "cvolume": ("Capture Volume", "INTEGER"), "volume": ("Volume", "INTEGER"),
         "pswitch": ("Playback Switch", "BOOLEAN"), "cswitch": ("Capture Switch", "BOOLEAN"),
         "enum": (None, "ENUMERATED"), "cenum": ("Capture Enum", "ENUMERATED")}


class Control:
    def __init__(self, name, index=0, read_only=False, stuck=False, items=(), steps=100, access=None, element=None, **values):
        self.name, self.index, self.read_only, self.stuck, self.items, self.steps = name, index, read_only, stuck, items, steps
        self.access = access or ("r-------" if read_only else "rw------")
        self.element = element or name          # the card may know it under a name that does not lead to the control's
        self.values = values            # {capability: value}; volumes in raw steps

    def block(self):
        lines = [f"Simple mixer control '{self.name}',{self.index}", f"  Capabilities: {' '.join(self.values)}"]
        enum = self.values.get("enum") or self.values.get("cenum")
        if enum:
            return lines + ["  Items: " + " ".join(f"'{i}'" for i in self.items), f"  Item0: '{enum}'"]
        v = self.values
        if "volume" in v:
            return lines + [f"  Limits: 0 - {self.steps}"] + [f"  {side}: {self.show(v['volume'])}" for side in ("Front Left", "Front Right")]
        limits = [f"{n} 0 - {self.steps}" for n, k in (("Playback", "pvolume"), ("Capture", "cvolume")) if k in v]
        lines += [f"  Limits: {' '.join(limits)}"] if limits else []
        for word, volume, switch in (("Capture", "cvolume", "cswitch"), ("Playback", "pvolume", "pswitch")):
            if volume in v or switch in v:
                body = ([self.show(v[volume])] if volume in v else []) + ([f"[{'on' if v[switch] else 'off'}]"] if switch in v else [])
                lines.append(f"  Mono: {word} {' '.join(body)}")
        return lines

    def show(self, raw):
        return f"{raw} [{round(100 * raw / self.steps)}%]"

    def elements(self):
        for kind in self.values:
            suffix, type_ = KINDS[kind]
            index = f",index={self.index}" if self.index else ""
            yield f"numid=1,iface=MIXER,name='{self.element}{' ' + suffix if suffix else ''}'{index}"
            yield f"  ; type={type_},access={self.access},values=1"

    def set(self, words):
        directions, hit = ("p", "c"), False
        for word in words:
            if word in ("playback", "capture"):
                directions = (word[0],)
                continue
            changes = {}
            if "enum" in self.values or "cenum" in self.values:
                if word in self.items:
                    changes[next(iter(self.values))] = word
            elif match := re.fullmatch(r"(\d+)%", word):
                raw = (int(match[1]) * self.steps + 50) // 100
                changes = {k: raw for k in ("volume", *(d + "volume" for d in directions)) if k in self.values}
            elif word in ("on", "off") and "pswitch" in self.values:
                changes["pswitch"] = word == "on"
            elif word in ("cap", "nocap") and "cswitch" in self.values:
                changes["cswitch"] = word == "cap"
            if changes and not self.read_only:
                hit = True
                if not self.stuck:
                    self.values.update(changes)
        return hit


def scarlett_solo():
    return [Control("Line In 1 Air", cswitch=False), Control("Line In 1 Phantom Power", cswitch=False),
            Control("Line In 2 Level", cenum="Line", items=("Line", "Inst")), Control("Direct Monitor", pswitch=False),
            Control("MSD Mode", pswitch=False), Control("Sync Status", enum="Unlocked", items=("Unlocked", "Locked"), read_only=True)]


def headset():
    return Control("Headset", pvolume=80, cvolume=20, pswitch=True, cswitch=True)


class Amixer:
    """``cards``: {number: [Control]}. ``calls`` keeps the arguments after the program's name, ``written`` only the changes.
    ``names``: {number: card id}, as /proc/asound/cards lists them; None if that cannot be read."""

    def __init__(self, cards):
        self.cards, self.calls, self.failure, self.names = cards, [], None, {number: f"Card{number}" for number in cards}

    def read_text(self, **_options):
        if self.names is None:
            raise OSError("no /proc/asound/cards")
        return "".join(f"{number:2} [{name:15}]: USB-Audio - {name}\n{'':22}{name} at usb-0000:00:14.0-9, high speed\n"
                       for number, name in sorted(self.names.items()))

    @property
    def written(self):
        return [call[3:] for call in self.calls if call[2] == "sset"]

    def run(self, command, **_options):
        if command in (["aplay", "-l"], ["arecord", "-l"]):
            return self.answer(0)           # the pages also list the devices
        if command[0] != "amixer":
            raise AssertionError(f"unexpected program: {command}")
        self.calls.append(command[1:])
        if self.failure:
            self.failure(command)
        card, verb, rest = int(command[2]), command[3], command[4:]
        if card not in self.cards:
            return self.answer(1, err=f"Invalid card number '{card}'.")
        controls = self.cards[card]
        if verb == "scontents":
            return self.answer(0, [line for c in controls for line in c.block()])
        if verb == "scontrols":
            return self.answer(0, [c.block()[0] for c in controls])
        if verb == "contents":
            return self.answer(0, [line for c in controls for line in c.elements()])
        control = next((c for c in controls if f"{c.name},{c.index}" == rest[0]), None)
        if control is None:
            return self.answer(1, err=f"amixer: Unable to find simple control '{rest[0]}'")
        if verb == "sset" and not control.set(rest[1:]):
            return self.answer(1, err="amixer: Invalid command!")
        return self.answer(0, control.block())

    @staticmethod
    def answer(code, lines=(), err=""):
        return SimpleNamespace(returncode=code, stdout="\n".join(lines) + "\n" * bool(lines), stderr=err)


def page_fields(card, controls):
    """(``_mixer_control_map``, the signature's cleaned data) of a page opened for these controls, as the admin makes them."""
    from hardware.admin import _MIXER_SIGNATURE, _mixer_signature
    from hardware.devices import list_mixer_controls
    with amixer({card: controls}):
        shown = list_mixer_controls(card)
        return {f"mixer_{i}": control for i, control in enumerate(shown)}, {_MIXER_SIGNATURE: _mixer_signature(card, shown)}


@contextmanager
def amixer(cards):
    fake = Amixer(cards)
    with patch("hardware.devices.subprocess.run", side_effect=fake.run), patch("hardware.devices._ASOUND_CARDS_PATH", fake):
        yield fake
