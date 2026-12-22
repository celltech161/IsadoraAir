"""PROTOTYPE, not production code (FLAC-F/R10-A).  Where the audio of a file begins and ends, from its own format.

Standard library only; reads through an open descriptor and changes nothing.  Metadata is recognized by its structure
(sizes, counts and both ends agree), never by a signature alone.
"""
import os
import struct
from dataclasses import dataclass, field

MAX_TAGS, LYRICS3V1_MAX = 8, 5100


@dataclass
class Structure:
    size: int
    kind: str = "unknown"                       # flac / mpeg / mp4 / other
    start: int = 0                              # first byte after leading metadata
    end: int = 0                                # first byte of trailing metadata
    leading: list = field(default_factory=list)     # (name, offset, bytes)
    trailing: list = field(default_factory=list)
    problems: list = field(default_factory=list)    # (code, detail)
    facts: dict = field(default_factory=dict)


def syncsafe(data):
    return None if any(b & 0x80 for b in data) else sum(b << (7 * (3 - i)) for i, b in enumerate(data))


class _File:
    def __init__(self, fd):
        self.fd, self.size = fd, os.fstat(fd).st_size

    def at(self, offset, count):
        return os.pread(self.fd, max(0, min(count, self.size - offset)), offset) if 0 <= offset < self.size else b""


def _leading_id3(f, s):
    while len(s.leading) < MAX_TAGS:
        head = f.at(s.start, 10)
        if head[:3] != b"ID3" or len(head) < 10:
            return
        length = syncsafe(head[6:10])
        if head[3] not in (2, 3, 4) or length is None:
            s.problems.append(("malformed_id3v2", "header"))
            return
        total = 10 + length + (10 if head[3] == 4 and head[5] & 0x10 else 0)
        if s.start + total > f.size:
            s.problems.append(("malformed_id3v2", "longer than the file"))
            return
        s.leading.append((f"ID3v2.{head[3]}", s.start, total))
        s.start += total


def _ape(f, s, end):
    foot = f.at(end - 32, 32)
    version, size, count, flags = struct.unpack("<4I", foot[8:24])
    begin = end - size
    if version not in (1000, 2000) or size < 32 or begin < s.start or count > 65536 or flags & 0x20000000:
        return None
    pos = begin
    for _ in range(count):                      # every item must fit, and the last must end at the footer
        item = f.at(pos, 8 + 256)
        if len(item) < 11:
            return None
        length, zero = struct.unpack("<I", item[:4])[0], item.find(b"\0", 8)
        if zero < 10:
            return None
        pos += zero + 1 + length
        if pos > end - 32:
            return None
    if pos != end - 32:
        return None
    if flags & 0x80000000:
        if f.at(begin - 32, 8) != b"APETAGEX":
            return None
        begin -= 32
    return f"APEv{version // 1000}", begin


def _lyrics3v2(f, s, end):
    size = f.at(end - 15, 6)
    if not size.isdigit():
        return None
    begin = end - 15 - int(size)
    if begin < s.start or f.at(begin, 11) != b"LYRICSBEGIN":
        return None
    pos = begin + 11
    while pos < end - 15:                       # three letters, five digits, value
        head = f.at(pos, 8)
        if not (head[:3].isalpha() and head[3:].isdigit()):
            return None
        pos += 8 + int(head[3:])
    return ("Lyrics3v2", begin) if pos == end - 15 else None


def _lyrics3v1(f, s, end):
    low = max(s.start, end - 9 - LYRICS3V1_MAX - 11)
    at = f.at(low, end - 9 - low).rfind(b"LYRICSBEGIN")
    return ("Lyrics3v1", low + at) if at >= 0 else None


def _trailing(f, s):
    s.end = f.size
    while len(s.trailing) < MAX_TAGS and s.end > s.start:
        end, found = s.end, None
        if f.at(end - 128, 3) == b"TAG" and end - 128 >= s.start and not s.trailing:
            found = ("ID3v1+", end - 355) if f.at(end - 355, 4) == b"TAG+" else ("ID3v1", end - 128)
        elif f.at(end - 32, 8) == b"APETAGEX":
            found = _ape(f, s, end)
            if found is None:
                s.problems.append(("malformed_apev2", "size, items or header do not agree"))
        elif f.at(end - 9, 9) == b"LYRICS200":
            found = _lyrics3v2(f, s, end)
            if found is None:
                s.problems.append(("malformed_lyrics3", "size or fields do not agree"))
        elif f.at(end - 9, 9) == b"LYRICSEND":
            found = _lyrics3v1(f, s, end)
            if found is None:
                s.problems.append(("malformed_lyrics3", "no beginning"))
        elif f.at(end - 10, 3) == b"3DI":
            length = syncsafe(f.at(end - 4, 4))
            begin = end - 20 - (length or 0)
            if length is not None and begin >= s.start and f.at(begin, 3) == b"ID3":
                found = ("ID3v2.4 (appended)", begin)
        if not found:
            return
        s.trailing.append((found[0], found[1], end - found[1]))
        s.end = found[1]


_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}
_KBPS = {(1, 1): (32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
         (1, 2): (32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
         (1, 3): (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
         (2, 1): (32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
         (2, 2): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)}
_KBPS[(2, 3)] = _KBPS[(2, 2)]


def mpeg_frame(h):
    """``(bytes, samples, rate, channels, layer)`` from a four-byte header, or None."""
    if len(h) < 4 or h[0] != 0xFF or h[1] & 0xE0 != 0xE0:
        return None
    version, layer, bits, rate = h[1] >> 3 & 3, 4 - (h[1] >> 1 & 3), h[2] >> 4, h[2] >> 2 & 3
    if version == 1 or layer == 4 or bits in (0, 15) or rate == 3:
        return None                             # free format is not supported
    hz, kbps, pad = _RATES[version][rate], _KBPS[(1 if version == 3 else 2, layer)][bits - 1], h[2] >> 1 & 1
    if layer == 1:
        return (12000 * kbps // hz + pad) * 4, 384, hz, 1 if h[3] >> 6 == 3 else 2, 1
    samples = 1152 if layer == 2 or version == 3 else 576
    return samples // 8 * 1000 * kbps // hz + pad, samples, hz, 1 if h[3] >> 6 == 3 else 2, layer


def walk_mpeg(f, s, block=1 << 20):
    """Follow the frame headers.  Finds the end of the last complete frame independently of any tag."""
    pos, frames, samples, first, gaps = s.start, 0, 0, None, []
    base, data = 0, b""

    def look(offset, count):
        nonlocal base, data
        if not base <= offset or offset + count > base + len(data):
            base, data = offset, f.at(offset, block)
        return data[offset - base:offset - base + count]
    partial = None
    while pos + 4 <= s.end:
        frame = mpeg_frame(look(pos, 4))
        if frame and first and frame[2:] != first[2:]:
            frame = None
        if frame and not first:                 # accept a start only if a second frame follows it
            follows = pos + frame[0]
            if follows + 4 <= s.end and not mpeg_frame(look(follows, 4)):
                frame = None
        if frame:
            if pos + frame[0] > s.end:
                partial = {"offset": pos, "needs": frame[0], "has": s.end - pos}
                break
            first = first or frame
            pos, frames, samples = pos + frame[0], frames + 1, samples + frame[1]
            continue
        begin = pos                             # not a frame: the next one, or the rest of the range
        while True:
            pos += 1                            # always onward: a false 0xFF is not looked at twice
            if pos + 4 > s.end:
                pos = s.end
                break
            window = look(pos, 65536)
            at = window.find(b"\xff")
            if at < 0:
                pos += max(0, len(window) - 1)
                continue
            pos += at
            frame = mpeg_frame(look(pos, 4))
            if frame and (not first or frame[2:] == first[2:]) and (
                    pos + frame[0] == s.end or mpeg_frame(look(pos + frame[0], 4))):
                break
        if len(gaps) < 16:
            gaps.append((begin, pos - begin))
        if pos >= s.end:
            pos = begin
            break
    s.facts.update(frames=frames, samples=samples, frames_end=pos, gaps=gaps, partial_frame=partial)
    if first:
        s.facts.update(rate=first[2], channels=first[3], layer=first[4])
        lead = gaps[0][1] if gaps and gaps[0][0] == s.start and pos != s.start else 0
        s.facts["first_frame"] = s.start + lead
        head = f.at(s.start + lead, 200)        # the encoder's own count (Xing/Info/VBRI), without its own frame
        at = max(head.find(b"Xing"), head.find(b"Info"))
        if 0 < at < 40 and head[at + 7] & 1:
            s.facts["declared_frames"] = int.from_bytes(head[at + 8:at + 12], "big")
        elif head[36:40] == b"VBRI":
            s.facts["declared_frames"] = int.from_bytes(head[50:54], "big")


def _flac(f, s):
    pos, blocks = s.start + 4, []
    while True:
        head = f.at(pos, 4)
        if len(head) < 4:
            s.problems.append(("flac_structure", "metadata runs past the end"))
            return
        length = int.from_bytes(head[1:], "big")
        blocks.append((head[0] & 0x7F, pos, 4 + length))
        pos += 4 + length
        if head[0] & 0x80:
            break
    info = f.at(s.start + 8, 34)
    if blocks[0][0] != 0 or blocks[0][2] != 38:
        s.problems.append(("flac_structure", "no STREAMINFO"))
        return
    packed = int.from_bytes(info[10:18], "big")
    s.facts.update(blocks=blocks, frames_start=pos, rate=packed >> 44, channels=(packed >> 41 & 7) + 1,
                   bits=(packed >> 36 & 31) + 1, total_samples=packed & (1 << 36) - 1, md5=info[18:34].hex())
    if f.at(pos, 2) not in (b"\xff\xf8", b"\xff\xf9"):
        s.problems.append(("flac_structure", "no audio frame after the metadata"))


def _mp4(f, s):
    pos, atoms = 0, []
    while pos + 8 <= f.size and len(atoms) < 64:
        size, name = struct.unpack(">I4s", f.at(pos, 8))
        if size == 1:
            size = int.from_bytes(f.at(pos + 8, 8), "big")
        size = size or f.size - pos
        if size < 8:
            s.problems.append(("mp4_structure", "atom without a size"))
            break
        atoms.append((name.decode("latin1"), pos, size))
        pos += size
    s.facts["atoms"] = atoms
    if pos > f.size:
        s.problems.append(("audio_truncated", f"the last atom ({atoms[-1][0]}) needs {pos - f.size} more bytes"))
    if not {"moov", "mdat"} <= {name for name, _p, _s in atoms}:
        s.problems.append(("mp4_structure", "no moov or mdat"))


def structure(fd):
    f = _File(fd)
    s = Structure(f.size)
    _leading_id3(f, s)
    if not s.leading and f.at(4, 4) == b"ftyp":
        s.kind, s.end = "mp4", f.size
        _mp4(f, s)
        return s
    if f.at(0, 4) in (b"RIFF", b"FORM", b"OggS"):
        s.kind, s.end = "other", f.size
        return s
    _trailing(f, s)
    if f.at(s.start, 4) == b"fLaC":
        s.kind = "flac"
        _flac(f, s)
    else:
        walk_mpeg(f, s)
        s.kind = "mpeg" if s.facts["frames"] >= 3 else "unknown"
    return s
