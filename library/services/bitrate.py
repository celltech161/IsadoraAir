"""The bitrate of one file for Track Detail, from its headers alone: nothing is decoded, stored or written.

What a header states is not always so. An MP3 without a Xing or LAME header knows only its first frame, and Apple Lossless
states a maximum. In those cases, and for AAC and Ogg, it is the size of the audio over its length."""
import os
import struct

import mutagen
from mutagen import aiff, flac, mp3, mp4, wave
from mutagen.mp3 import BitrateMode

UNKNOWN = "Unknown"


def of(path, duration=None) -> dict:
    """``{"kbps": int | None, "kind": str, "text": str}``. ``duration``: the decoded length, where it is known."""
    try:
        if not path or not os.path.isfile(path):
            return _none("missing", "Unavailable: the file is not there")
        audio = mutagen.File(path)
        if audio is None:
            return _none("unknown", UNKNOWN)
        bps, kind = _measure(path, audio, duration)
    except (OSError, mutagen.MutagenError, struct.error, ValueError, AttributeError, TypeError, OverflowError):
        return _none("unreadable", "Unavailable: the file could not be read")
    if not bps or not 1000 <= bps < 100_000_000:
        return _none("unknown", UNKNOWN)
    kbps = round(bps / 1000)
    return {"kbps": kbps, "kind": kind, "text": TEXT[kind].format(f"{kbps:,}")}


TEXT = {"constant": "{} kbps, constant", "variable": "{} kbps average, variable", "average": "{} kbps average",
        "lossless": "{} kbps average, lossless compression", "uncompressed": "{} kbps, uncompressed",
        "about": "about {} kbps average"}


def _none(kind, text):
    return {"kbps": None, "kind": kind, "text": text}


def _measure(path, audio, duration):
    info = audio.info
    if isinstance(audio, mp3.MP3):
        if info.bitrate_mode == BitrateMode.CBR:
            return info.bitrate, "constant"
        if info.bitrate_mode in (BitrateMode.VBR, BitrateMode.ABR):
            return info.bitrate, "variable"
        if not duration:
            return None, ""
        tags = getattr(audio.tags, "size", 0) or 0
        average = (os.path.getsize(path) - tags) * 8 / duration
        return (info.bitrate, "constant") if abs(average / info.bitrate - 1) < 0.03 else (average, "variable")
    if isinstance(audio, flac.FLAC):
        return info.bitrate, "lossless"
    if isinstance(audio, (wave.WAVE, aiff.AIFF)):
        return info.bitrate, "uncompressed"
    if not info.length:
        return None, ""
    if isinstance(audio, mp4.MP4):
        return _media_bytes(path) * 8 / info.length, "lossless" if info.codec == "alac" else "average"
    return os.path.getsize(path) * 8 / info.length, "about"


def _media_bytes(path):
    """The ``mdat`` boxes at the top of an MP4 file, without its tags and cover art."""
    total, size = 0, os.path.getsize(path)
    with open(path, "rb") as file:
        at = 0
        while at + 8 <= size:
            file.seek(at)
            length, name = struct.unpack(">I4s", file.read(8))
            header = 8
            if length == 1:
                length, header = struct.unpack(">Q", file.read(8))[0], 16
            elif length == 0:
                length = size - at
            if length < header:
                raise ValueError("not an MP4 box")
            total += (length - header) * (name == b"mdat")
            at += length
    return total
