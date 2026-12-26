"""Where the audio of a media file begins and ends, from the file's own format (roadmap 2.29, FLAC-F).

Read-only and standard library only: it reads through an open descriptor and decodes nothing.  Metadata is recognized
by its structure (sizes, counts and both ends agree), never by a signature alone.  ``Structure.regions`` accounts for
every byte outside the whole audio frames with one word:

  parsed        a whole tag; its own fields agree
  padding       zeros, every byte read
  bounded       contents malformed, but both ends are fixed independently and no run of audio frames is inside
  partial       the beginning of a last MPEG frame whose end is missing
  unidentified  anything else, even if it begins with a known signature

What these facts mean for the audio is decided in ``media_integrity``, not here.
"""
import os
import re
import struct
import time
from dataclasses import dataclass, field

MAX_TAGS, LYRICS3V1_MAX = 8, 5100
LYRICS3_BOUND, BLOCK = 1 << 16, 1 << 20


@dataclass
class Structure:
    size: int
    kind: str = "unknown"                       # flac / mpeg / mp4 / other / unknown
    start: int = 0                              # first byte after leading metadata
    end: int = 0                                # first byte of trailing metadata
    leading: list = field(default_factory=list)     # (name, offset, bytes)
    trailing: list = field(default_factory=list)
    problems: list = field(default_factory=list)    # (code, detail)
    facts: dict = field(default_factory=dict)
    regions: list = field(default_factory=list)     # (name, offset, bytes, status): everything that is not audio


def syncsafe(data):
    return None if any(b & 0x80 for b in data) else sum(b << (7 * (3 - i)) for i, b in enumerate(data))


class _File:
    def __init__(self, fd, deadline=None):
        self.fd, self.size, self.deadline = fd, os.fstat(fd).st_size, deadline

    def check_time(self):
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise TimeoutError("time limit")

    def first_nonzero(self, begin, end):
        """The first byte that is not zero, or ``end``.  Reads all of it."""
        while begin < end:
            data = self.at(begin, min(BLOCK, end - begin))
            if not data:
                break
            rest = data.lstrip(b"\0")
            if rest:
                return begin + len(data) - len(rest)
            begin += len(data)
        return end

    def last_nonzero(self, begin, end):
        """One past the last byte that is not zero, or ``begin``."""
        while begin < end:
            low = max(begin, end - BLOCK)
            rest = self.at(low, end - low).rstrip(b"\0")
            if rest:
                return low + len(rest)
            end = low
        return begin

    def at(self, offset, count):
        self.check_time()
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


def _id3_unparsed(f, begin, total):
    """Where the ID3v2 tag at ``begin`` stops making sense, or None if all of it is frames and zero padding."""
    head = f.at(begin, 10)
    version, flags, end = head[3], head[5], begin + total - (10 if head[3] == 4 and head[5] & 0x10 else 0)
    pos, size = begin + 10, 6 if version == 2 else 10
    if flags & 0xC0:                            # unsynchronized or extended: not walked
        return pos
    while pos < end:
        h = f.at(pos, size)
        if h[:1] == b"\0":
            stop = f.first_nonzero(pos, end)
            return None if stop == end else stop
        name = h[:3] if version == 2 else h[:4]
        if len(h) < size or not re.fullmatch(rb"[A-Z0-9 ]+", name):
            return pos
        plain = int.from_bytes(h[3:6] if version == 2 else h[4:8], "big")
        lengths = [plain] if version < 4 else [n for n in (syncsafe(h[4:8]), plain) if n is not None]
        for length in lengths:                  # some 2.4 writers used plain sizes
            after = pos + size + length
            following = f.at(after, 4)
            if length and (after == end or after < end and (
                    following[:1] == b"\0" or re.match(rb"[A-Z0-9]{3}", following))):
                pos = after
                break
        else:
            return pos
    return None


def audio_run(f, begin, end, needed=3):
    """True if ``needed`` consecutive MPEG frames, or a FLAC stream, are somewhere in these bytes."""
    base, data = begin, b""
    pos = begin
    while pos + 4 <= end:
        f.check_time()
        if pos + 4 > base + len(data):
            base, data = pos, f.at(pos, min(BLOCK, end - pos))
        at = data.find(b"\xff", pos - base)
        flac = data.find(b"fLaC\0\0\0\x22", pos - base)
        if flac >= 0:
            return True
        if at < 0:
            pos = max(pos + 1, base + len(data) - 7) if base + len(data) < end else end
            continue
        pos = base + at
        step, first, count = pos, None, 0
        while count < needed and step + 4 <= end:
            frame = mpeg_frame(f.at(step, 4) if step + 4 > base + len(data) else data[step - base:step - base + 4])
            if not frame or first and frame[2:] != first[2:]:
                break
            first, step, count = first or frame, step + frame[0], count + 1
        if count == needed:
            return True
        pos += 1
    return False


def _rest(f, begin, end):
    """Status of the bytes between the last whole frame and the parsed trailing tags: ``[(name, offset, n, status)]``."""
    at = f.first_nonzero(begin, end)
    out = [("zero padding", begin, at - begin, "padding")] if at > begin else []
    if at == end:
        return out
    size, head, foot, name, status = end - at, f.at(at, 32), f.at(end - 32, 32), "unknown", "unidentified"
    if head.startswith(b"LYRICSBEGIN"):
        name = "Lyrics3"
        if size <= LYRICS3_BOUND and foot.endswith((b"LYRICS200", b"LYRICSEND")):
            status = "bounded"
    elif foot.startswith(b"APETAGEX") or head.startswith(b"APETAGEX"):
        name = "APE"
        claimed = struct.unpack("<I", foot[12:16])[0] if foot.startswith(b"APETAGEX") and size >= 32 else None
        if claimed == size or claimed == size - 32 and head.startswith(b"APETAGEX") and head[12:16] == foot[12:16]:
            status = "bounded"
    elif head.startswith(b"ID3") and size >= 10 and head[3] in (2, 3, 4):
        name, length = "ID3v2", syncsafe(head[6:10])
        if length is not None and 10 + length + (10 if head[3] == 4 and head[5] & 0x10 else 0) == size:
            status = "parsed" if _id3_unparsed(f, at, size) is None else "bounded"
    elif head.startswith(b"TAG"):
        name = "ID3v1"
    if status == "bounded" and audio_run(f, at, end):
        status = "unidentified"
    return [*out, (name, at, size, status)]


def _account(f, s, first, last):
    """Fill ``regions``: every byte before ``first`` and from ``last`` on."""
    for name, offset, length in s.leading:
        stop = _id3_unparsed(f, offset, length)
        status = "parsed"
        if stop is not None:                    # its size must lead exactly to the audio, without audio inside
            s.problems.append(("malformed_id3v2", "its frames do not agree with its size"))
            status = "bounded" if first == s.start and not audio_run(f, stop, offset + length) else "unidentified"
        s.regions.append((name, offset, length, status))
    if first > s.start:
        zero = f.first_nonzero(s.start, first) == first
        s.regions.append(("zero padding" if zero else "unknown", s.start, first - s.start,
                          "padding" if zero else "unidentified"))
    if s.facts.get("partial_frame"):
        s.regions.append(("MPEG frame", last, s.end - last, "partial"))
    elif last < s.end:
        s.regions += _rest(f, last, s.end)
    s.regions += [(name, offset, length, "padding" if name == "zero padding" else "parsed")
                  for name, offset, length in reversed(s.trailing)]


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


def _tag_ending_at(f, s, end, note=True):
    if f.at(end - 128, 3) == b"TAG" and end - 128 >= s.start:
        return ("ID3v1+", end - 355) if f.at(end - 355, 4) == b"TAG+" and end - 355 >= s.start else ("ID3v1", end - 128)
    found, problem = None, None
    if f.at(end - 32, 8) == b"APETAGEX":
        found, problem = _ape(f, s, end), ("malformed_apev2", "size, items or header do not agree")
    elif f.at(end - 9, 9) == b"LYRICS200":
        found, problem = _lyrics3v2(f, s, end), ("malformed_lyrics3", "size or fields do not agree")
    elif f.at(end - 9, 9) == b"LYRICSEND":
        found, problem = _lyrics3v1(f, s, end), ("malformed_lyrics3", "no beginning")
    elif f.at(end - 10, 3) == b"3DI":
        length = syncsafe(f.at(end - 4, 4))
        begin = end - 20 - (length or 0)
        if length is not None and begin >= s.start and f.at(begin, 3) == b"ID3" and \
                _id3_unparsed(f, begin, end - begin) is None:
            found = ("ID3v2.4 (appended)", begin)
    if note and problem and not found:
        s.problems.append(problem)
    return found


def _trailing(f, s):
    s.end = f.size
    while len(s.trailing) < MAX_TAGS and s.end > s.start:
        found = _tag_ending_at(f, s, s.end)
        if not found:
            # zeros behind another tag.  A frame may end in zeros, so they are taken only if a whole tag precedes them.
            # An APE footer itself ends in up to 15 zeros.
            low = f.last_nonzero(s.start, s.end)
            for end in range(low, min(low + 16, s.end)):
                found = _tag_ending_at(f, s, end, note=False)
                if found:
                    s.trailing.append(("zero padding", end, s.end - end))
                    s.end = end
                    break
            if not found:
                return
        s.trailing.append((found[0], found[1], s.end - found[1]))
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
            f.check_time()
            look(pos, 4)
            at = data.find(b"\xff", pos - base)
            if at < 0:
                pos = base + len(data) - 1
                continue
            pos = base + at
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
            if head[at + 7] & 2:
                s.facts["declared_bytes"] = int.from_bytes(head[at + 12:at + 16], "big")
        elif head[36:40] == b"VBRI":
            s.facts["declared_frames"] = int.from_bytes(head[50:54], "big")
            s.facts["declared_bytes"] = int.from_bytes(head[46:50], "big")


def _streaminfo(info):
    """The facts in the 34 bytes of a STREAMINFO block."""
    packed = int.from_bytes(info[10:18], "big")
    return {"rate": packed >> 44, "channels": (packed >> 41 & 7) + 1, "bits": (packed >> 36 & 31) + 1,
            "total_samples": packed & (1 << 36) - 1, "md5": info[18:34].hex()}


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
    if blocks[0][0] != 0 or blocks[0][2] != 38:
        s.problems.append(("flac_structure", "no STREAMINFO"))
        return
    s.facts.update(blocks=blocks, frames_start=pos, **_streaminfo(f.at(s.start + 8, 34)))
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


def streaminfo(fd):
    """What the native FLAC in this open file states about its audio (``rate``, ``channels``, ``bits``, ``total_samples``,
    ``md5``), or None. Reads the headers of at most ``MAX_TAGS`` ID3 tags before it and its first block, however much
    metadata there is, and judges nothing else."""
    f = _File(fd)
    s = Structure(f.size)
    _leading_id3(f, s)
    head = f.at(s.start, 42)
    # The first block is STREAMINFO (0, last or not) of 34 bytes.
    if len(head) < 42 or head[:4] != b"fLaC" or head[4] & 0x7F or head[5:8] != b"\0\0\x22":
        return None
    return _streaminfo(head[8:])


def structure(fd, deadline=None):
    """Raises TimeoutError once ``deadline`` (time.monotonic) has passed."""
    f = _File(fd, deadline)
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
        _account(f, s, s.start, s.end)          # what follows the last FLAC frame is judged by the decoders
    else:
        walk_mpeg(f, s)
        s.kind = "mpeg" if s.facts["frames"] >= 3 else "unknown"
        if s.kind == "mpeg":
            _account(f, s, s.facts["first_frame"], s.facts["frames_end"])
    return s
