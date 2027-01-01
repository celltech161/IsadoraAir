"""The ISRC of a recording: reading it from a file's tags, and what a Track may take from there.

Every import path and ``backfill_isrc`` use this module, so they agree on what counts as a code (docs/ISRC.md). A well-formed code
says nothing about whether it is the right one for the audio. Therefore a file never overwrites the code a Track has; only when
the audio is known to be another recording does the Track give up the code of the earlier one.

``read`` opens the tags only. No audio is decoded and nothing is written."""
from __future__ import annotations

import re
from dataclasses import dataclass

#: ISO 3901: two letters, three letters or digits, seven digits.
_CODE = re.compile(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}")
#: Apple's "xid" atom is "<vendor>:<scheme>:<value>"; other schemes (upc, vendor_id, ...) name other things.
_XID = re.compile(r"[^:]+:isrc:([^:]+)", re.IGNORECASE)

VALID, NONE, INVALID, AMBIGUOUS, UNREADABLE, UNSUPPORTED = "valid", "none", "invalid", "ambiguous", "unreadable", "unsupported"


def normalize(value) -> str:
    """The canonical 12 characters, or an empty string. Nothing is cut off or guessed."""
    code = re.sub(r"[\s\-]+", "", str(value or "").replace("\x00", "")).upper()
    return code if _CODE.fullmatch(code) else ""


@dataclass(frozen=True)
class Found:
    """``code`` is set for ``VALID`` only. ``seen``: what the tags said, for a report."""
    status: str
    code: str = ""
    seen: tuple = ()


def _texts(value):
    if isinstance(value, (list, tuple)):
        for one in value:
            yield from _texts(one)
    elif isinstance(value, (bytes, bytearray)):              # MP4FreeForm is bytes
        yield bytes(value).decode("utf-8", "replace")
    elif value is not None:
        yield from _texts(value.text) if hasattr(value, "text") else (str(value),)


def _candidates(audio):
    """Every text of this file that claims to be an ISRC."""
    from mutagen.mp4 import MP4
    tags = getattr(audio, "tags", None)
    if not tags:
        return
    if isinstance(audio, MP4):
        for key in tags.keys():
            if key.startswith("----:") and key.rsplit(":", 1)[-1].strip().upper() == "ISRC":
                yield from _texts(tags[key])
            elif key.strip() == "xid":
                for text in _texts(tags[key]):
                    if match := _XID.fullmatch(text.replace("\x00", "").strip()):
                        yield match[1]
        return
    if hasattr(tags, "getall"):                              # ID3, in MP3, WAV and AIFF
        for frame in tags.getall("TSRC"):
            yield from _texts(frame)
        return
    try:
        yield from _texts(tags["ISRC"])                      # Vorbis comments: FLAC, Ogg Vorbis, Opus; names ignore case
    except (KeyError, ValueError):
        return


def of(audio) -> Found:
    """The ISRC in the tags of an opened mutagen file. Two different codes, or a code beside a broken one, are no answer."""
    try:
        seen = tuple(dict.fromkeys(text.strip()[:80] for text in _candidates(audio) if text.replace("\x00", "").strip()))
    except Exception:  # noqa: BLE001 -- damaged tags are the file's problem
        return Found(UNREADABLE)
    codes = {normalize(text) for text in seen}
    if not codes:
        return Found(NONE)
    if codes == {""}:
        return Found(INVALID, seen=seen)
    return Found(VALID, codes.pop(), seen) if len(codes) == 1 else Found(AMBIGUOUS, seen=seen)


def read(path) -> Found:
    from mutagen import File
    try:
        audio = File(str(path))
    except Exception:  # noqa: BLE001 -- mutagen raises what it likes for a damaged file
        return Found(UNREADABLE)
    return Found(UNSUPPORTED) if audio is None else of(audio)


# ------------------------------------------------------------------ what a Track takes

def decide(current, incoming, *, other_recording=False):
    """``(the Track's ISRC, what to tell the operator)``. ``other_recording``: the file holds other audio than the Track had, so the
    code it has belongs to something else."""
    current, incoming = current or "", incoming or ""
    if not current or normalize(current) == incoming:
        return current or incoming, ""
    if other_recording:
        return incoming, (f"its ISRC {current} belonged to the earlier recording and was "
                          + (f"replaced by the file's {incoming}" if incoming else "removed"))
    return current, (f"the file says ISRC {incoming}, the Track has {current}; the Track's was kept" if incoming else "")


def report(track, message, *, before, after, path) -> None:
    """A lasting record, so that nothing about a code happens silently. In the caller's transaction."""
    from library.services import library_audit
    library_audit.record(f"{path}.isrc", user=None, level="warning", outcome="conflict" if before == after else "replaced",
                         title=f"ISRC of Track {track.pk}: {'the file disagrees' if before == after else 'the recording was replaced'}",
                         detail={"track_id": track.pk, "title": track.title, "message": message[:300],
                                 "isrc": {"before": before, "after": after}})
