"""The ISRC of a recording: reading it from a file's tags, and what a Track may take from there.

Every import path and ``backfill_isrc`` use this module, so they agree on what counts as a code (docs/ISRC.md). A well-formed code
says nothing about whether it is the right one for the audio. Therefore a file never overwrites the code a Track has; only when
the audio is proven to be other audio than before does the Track give up the code of the earlier one. Without proof it keeps it,
and the operator is told.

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
    """``code`` is set for ``VALID`` only. ``seen``: what the tags said, shortened for a report. It decides nothing."""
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
        texts = [text for text in _candidates(audio) if text.replace("\x00", "").strip()]
    except Exception:  # noqa: BLE001 -- damaged tags are the file's problem
        return Found(UNREADABLE)
    codes = {normalize(text) for text in texts}              # of the whole values, before anything is shortened
    seen = tuple(dict.fromkeys(text.strip()[:80] for text in texts))[:10]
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

#: What is known about the audio of a file and the audio the Track had before.
SAME, OTHER, UNKNOWN = "same", "other", "unknown"


def earlier_waveform(track) -> dict:
    """The Track's waveform payload, if it tells about the audio the Track has on record; else empty. Reads no audio."""
    from library.models import TrackAnalysisJob
    from library.services import analysis_jobs, audio_identity, waveform_cache
    job = TrackAnalysisJob.objects.filter(track_id=track.pk).first()
    if track.next_start_seconds is None and not (job and (job.result or {}).get("no_next_start")):
        return {}                                            # not analyzed since its file was replaced
    payload = waveform_cache.validate(track).payload or {}
    note = ((job.outstanding if job else None) or {}).get(analysis_jobs.OTHER_AUDIO)
    if note and note.get("revision") != audio_identity.measured_revision(payload.get("audio_identity")):
        return {}                                            # the file was replaced, and the waveform is of the one before
    return payload


def compare(earlier, now) -> str:
    """Two audio identities. A different digest proves other audio only if the same decoder made both in the same way."""
    from library.services import audio_identity
    if not (audio_identity.well_formed(earlier) and audio_identity.well_formed(now)):
        return UNKNOWN
    if all(earlier[name] == now[name] for name in ("sha256", "sample_rate", "frames")):
        return SAME
    alike = earlier["algorithm"] == now["algorithm"] and earlier.get("decoder") and earlier.get("decoder") == now.get("decoder")
    return OTHER if alike else UNKNOWN


def decide(current, incoming, audio=SAME):
    """``(the Track's ISRC, what to tell the operator)``. ``audio``: what the file holds, against what the Track had."""
    current, incoming = current or "", incoming or ""
    if not current or normalize(current) == incoming:
        return current or incoming, ""
    if audio == OTHER:
        return incoming, (f"its ISRC {current} belonged to the earlier recording and was "
                          + (f"replaced by the file's {incoming}" if incoming else "removed"))
    if audio == UNKNOWN:
        return current, (f"nothing on record proves whether the file holds the same recording as before; the Track's ISRC {current} was kept"
                         + (f", the file says {incoming}" if incoming else "") + ". Check it")
    return current, (f"the file says ISRC {incoming}, the Track has {current}; the Track's was kept" if incoming else "")


def report(track, message, *, before, after, path, uncertain=False) -> None:
    """A lasting record, so that nothing about a code happens silently. In the caller's transaction."""
    from library.services import library_audit
    outcome, about = (("uncertain", "it may not belong to the file") if uncertain else ("conflict", "the file disagrees") if before == after
                      else ("replaced", "the recording was replaced"))
    library_audit.record(f"{path}.isrc", user=None, level="warning", outcome=outcome, title=f"ISRC of Track {track.pk}: {about}",
                         detail={"track_id": track.pk, "title": track.title, "message": message[:300],
                                 "isrc": {"before": before, "after": after}})
