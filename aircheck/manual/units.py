"""Streaming codec-unit delimiters with per-unit sample accounting.

A delimiter consumes the encoder's output bytes in arbitrary pieces and yields
complete codec units: ADTS frames (AAC), MPEG audio frames (MP3), FLAC frames
(plus the stream header as a zero-sample unit) or fixed PCM blocks. Segment
rotation happens only between units, so concatenating every committed segment
of a generation reproduces the encoder's byte stream exactly.

Bytes that do not parse as the expected unit raise DelimiterError. The
exception carries units completed earlier in the same feed. finish()
returns any incomplete trailing bytes; they are preserved, never discarded,
and never counted as complete audio.

Derived from the 1.23-B2 feasibility parsers (tooling/adts.py, tooling/units.py),
reviewed: bounds-checked, stateful (no rescans) and fail-closed on any
unexpected configuration change inside a stream.
"""

ADTS_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]


class DelimiterError(Exception):
    def __init__(self, message, offset, completed=()):
        super().__init__(f"{message} at stream offset {offset}")
        self.offset = offset
        self.completed = tuple(completed)


class Unit:
    __slots__ = ("data", "samples", "kind", "info")

    def __init__(self, data, samples, kind="audio", info=None):
        self.data, self.samples, self.kind, self.info = data, samples, kind, info


class _Base:
    def __init__(self):
        self._buf = bytearray()
        self._consumed = 0          # absolute stream offset of _buf[0]
        self.units = 0
        self.samples = 0
        self.first_info = None
        self.failed = False

    def _take(self, n):
        data = bytes(self._buf[:n])
        del self._buf[:n]
        self._consumed += n
        return data

    def finish(self):
        """Returns (units, trailing_bytes). Trailing bytes are an incomplete unit."""
        units = [] if self.failed else self._final_units()
        trailing = bytes(self._buf)
        self._consumed += len(trailing)
        self._buf.clear()
        return units, trailing

    def _invalid(self, message, completed=()):
        self.failed = True
        return DelimiterError(message, self._consumed, completed)

    def _final_units(self):
        return []

    def _account(self, unit):
        self.units += 1
        self.samples += unit.samples
        return unit


# ----------------------------------------------------------------------- ADTS

def parse_adts_header(b):
    if len(b) < 7 or b[0] != 0xFF or (b[1] & 0xF0) != 0xF0 or ((b[1] >> 1) & 3) != 0:
        return None
    sf = (b[2] >> 2) & 0xF
    if sf >= len(ADTS_RATES):
        return None
    hdr = 7 if (b[1] & 1) else 9
    length = ((b[3] & 3) << 11) | (b[4] << 3) | ((b[5] >> 5) & 7)
    if length < hdr:
        return None
    return {"aot": ((b[2] >> 6) & 3) + 1, "core_rate": ADTS_RATES[sf],
            "channels": ((b[2] & 1) << 2) | ((b[3] >> 6) & 3), "len": length, "blocks": (b[6] & 3) + 1,
            "protection_absent": b[1] & 1}


class AdtsDelimiter(_Base):
    """fdkaac -f 2 output. For HE-AAC (SBR, implicit signalling) the ADTS
    header carries the core rate (half the output rate); each raw data block
    then decodes to 2048 output samples, and 1024 for AAC-LC.

    `expect_channel_config` is the ADTS channel configuration the requested
    profile must produce: 1 for HE-AACv2 (mono core + parametric stereo,
    decoded as stereo), 2 for HE-AACv1 and AAC-LC."""

    def __init__(self, output_rate, expect_channel_config=2):
        super().__init__()
        self.output_rate, self.expect_channels = output_rate, expect_channel_config
        self._config = None

    def feed(self, data):
        self._buf += data
        out = []
        while True:
            if len(self._buf) < 7:
                return out
            h = parse_adts_header(self._buf)
            if h is None:
                raise self._invalid("invalid ADTS header", out)
            cfg = (h["aot"], h["core_rate"], h["channels"])
            if self._config is None:
                if h["channels"] != self.expect_channels:
                    raise self._invalid(f"ADTS channel configuration {h['channels']}", out)
                if self.output_rate % h["core_rate"] != 0 or self.output_rate // h["core_rate"] not in (1, 2):
                    raise self._invalid(f"ADTS core rate {h['core_rate']} incompatible with output rate "
                                        f"{self.output_rate}", out)
                self._config = cfg
                self.first_info = {"aot": h["aot"], "core_rate": h["core_rate"], "channels": h["channels"],
                                   "sbr_ratio": self.output_rate // h["core_rate"]}
            elif cfg != self._config:
                raise self._invalid(f"ADTS configuration changed {self._config} -> {cfg}", out)
            if len(self._buf) < h["len"]:
                return out
            ratio = self.output_rate // h["core_rate"]
            out.append(self._account(Unit(self._take(h["len"]), h["blocks"] * 1024 * ratio)))


# ------------------------------------------------------------------------ MP3

_MP3_BR = {3: [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0],
           2: [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0]}
_MP3_BR[0] = _MP3_BR[2]
_MP3_SR = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def parse_mp3_header(b):
    if len(b) < 4 or b[0] != 0xFF or (b[1] & 0xE0) != 0xE0:
        return None
    ver, layer = (b[1] >> 3) & 3, (b[1] >> 1) & 3
    bri, sri, pad = (b[2] >> 4) & 0xF, (b[2] >> 2) & 3, (b[2] >> 1) & 1
    if ver == 1 or layer != 1 or bri in (0, 15) or sri == 3:
        return None
    br, sr = _MP3_BR[ver][bri] * 1000, _MP3_SR[ver][sri]
    return {"len": (144 if ver == 3 else 72) * br // sr + pad, "samples": 1152 if ver == 3 else 576,
            "rate": sr, "bitrate": br, "mode": (b[3] >> 6) & 3}


class Mp3Delimiter(_Base):
    def __init__(self, output_rate):
        super().__init__()
        self.output_rate = output_rate
        self._mode = None

    def feed(self, data):
        self._buf += data
        out = []
        while True:
            if len(self._buf) < 4:
                return out
            h = parse_mp3_header(self._buf)
            if h is None:
                raise self._invalid("invalid MPEG audio header", out)
            if h["rate"] != self.output_rate:
                raise self._invalid(f"MP3 sample rate {h['rate']} != {self.output_rate}", out)
            if self._mode is None:
                self._mode = h["mode"]
                self.first_info = {"rate": h["rate"], "mode": h["mode"], "first_bitrate": h["bitrate"],
                                   "channels": 1 if h["mode"] == 3 else 2}
            if len(self._buf) < h["len"]:
                return out
            out.append(self._account(Unit(self._take(h["len"]), h["samples"], info={
                "bitrate": h["bitrate"], "channels": 1 if h["mode"] == 3 else 2})))


# ----------------------------------------------------------------------- FLAC

def _crc_tables():
    t8, t16 = [], []
    for i in range(256):
        c = i
        for _ in range(8):
            c = ((c << 1) ^ 0x07) & 0xFF if c & 0x80 else (c << 1) & 0xFF
        t8.append(c)
        c = i << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x8005) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
        t16.append(c)
    return t8, t16


CRC8, CRC16 = _crc_tables()


def parse_flac_frame_header(buf, off):
    """Returns {'len', 'blocksize'} for a CRC-8-valid frame header at buf[off],
    'short' when more bytes are needed, or None when it is not a header."""
    n = len(buf)
    if n - off < 2:
        return "short"
    if buf[off] != 0xFF or (buf[off + 1] & 0xFE) != 0xF8:
        return None
    if n - off < 5:
        return "short"
    bs_code, sr_code = buf[off + 2] >> 4, buf[off + 2] & 0xF
    if bs_code == 0 or sr_code == 15 or (buf[off + 3] >> 4) > 10 or (buf[off + 3] & 1):
        return None
    p = off + 4
    first = buf[p]
    if first < 0x80:
        extra = 0
    elif first >= 0xC0 and first < 0xFE:
        extra = 1 if first < 0xE0 else 2 if first < 0xF0 else 3 if first < 0xF8 else 4 if first < 0xFC else 5
    elif first == 0xFE:
        extra = 6
    else:
        return None
    need = p + 1 + extra + 2 + 2 + 1      # utf8 + up to 2 blocksize + up to 2 rate + crc8
    if n < min(need, p + 1 + extra) or n - p < 1 + extra:
        return "short"
    number = first & ((1 << (6 - extra)) - 1) if extra else first
    for i in range(extra):
        continuation = buf[p + 1 + i]
        if (continuation & 0xC0) != 0x80:
            return None
        number = (number << 6) | (continuation & 63)
    if extra and number < (0x80, 0x800, 0x10000, 0x200000, 0x4000000, 0x80000000)[extra - 1]:
        return None
    p += 1 + extra
    if bs_code == 1:
        bs = 192
    elif 2 <= bs_code <= 5:
        bs = 576 << (bs_code - 2)
    elif bs_code == 6:
        if n - p < 1:
            return "short"
        bs = buf[p] + 1
        p += 1
    elif bs_code == 7:
        if n - p < 2:
            return "short"
        bs = ((buf[p] << 8) | buf[p + 1]) + 1
        p += 2
    else:
        bs = 256 << (bs_code - 8)
    rate_values = (None, 88200, 176400, 192000, 8000, 16000, 22050, 24000, 32000, 44100, 48000, 96000)
    rate_size = 1 if sr_code == 12 else 2 if sr_code in (13, 14) else 0
    if n - p < rate_size + 1:
        return "short"
    if rate_size:
        rate = int.from_bytes(buf[p:p + rate_size], "big") * {12: 1000, 13: 1, 14: 10}[sr_code]
        p += rate_size
    else:
        rate = rate_values[sr_code]
    c = 0
    for x in buf[off:p]:
        c = CRC8[c ^ x]
    if c != buf[p]:
        return None
    mode = buf[off + 3] >> 4
    bps = (None, 8, 12, 0, 16, 20, 24, 32)[(buf[off + 3] >> 1) & 7]
    return {"len": p + 1 - off, "blocksize": bs, "rate": rate, "bps": bps,
            "number": number, "variable_block": bool(buf[off + 1] & 1),
            "channels": mode + 1 if mode < 8 else 2, "channel_mode": mode}


class _FlacBits:
    def __init__(self, data, start, stop):
        self.data = data
        self.position, self.limit = start * 8, stop * 8

    def skip(self, bits):
        self.position += bits
        if self.position > self.limit:
            raise ValueError("subframe exceeds the CRC boundary")

    def read(self, bits):
        first = self.position // 8
        self.skip(bits)
        last = (self.position + 7) // 8
        shift = last * 8 - self.position
        return (int.from_bytes(self.data[first:last], "big") >> shift) & ((1 << bits) - 1)

    def unary(self):
        start = self.position
        while self.position < self.limit:
            byte, offset = divmod(self.position, 8)
            remaining = self.data[byte] & (255 >> offset)
            if remaining:
                self.position = byte * 8 + 9 - remaining.bit_length()
                return self.position - start - 1
            self.position = (byte + 1) * 8
        raise ValueError("subframe contains an unterminated unary code")


def _skip_flac_subframe(bits, samples, width):
    header = bits.read(8)
    kind = header >> 1
    if header & 1:
        width -= bits.unary() + 1
    if width < 1:
        raise ValueError("invalid subframe width")
    if kind == 0:
        bits.skip(width)
        return
    if kind == 1:
        bits.skip(width * samples)
        return
    if 8 <= kind <= 12:
        order = kind - 8
        bits.skip(width * order)
    elif 32 <= kind <= 63:
        order = kind - 31
        bits.skip(width * order)
        precision = bits.read(4) + 1
        if precision == 16 or bits.read(5) >= 16:
            raise ValueError("invalid linear predictor")
        bits.skip(precision * order)
    else:
        raise ValueError("reserved subframe type")
    method = bits.read(2)
    partitions = 1 << bits.read(4)
    partition_size, remainder = divmod(samples, partitions)
    if method > 1 or remainder or partition_size < order:
        raise ValueError("invalid residual partitions")
    rice_bits = 4 + method
    escape = (1 << rice_bits) - 1
    for partition in range(partitions):
        count = partition_size if partition else partition_size - order
        rice = bits.read(rice_bits)
        if rice == escape:
            bits.skip(bits.read(5) * count)
        else:
            for _ in range(count):
                bits.unary()
                bits.skip(rice)


def _flac_subframes_end_at(data, header, bps, boundary):
    """Check framing without decoding samples when the following sync is absent."""
    bits = _FlacBits(data, header["len"], boundary - 2)
    mode = header["channel_mode"]
    try:
        _skip_flac_subframe(bits, header["blocksize"], bps + (mode == 9))
        _skip_flac_subframe(bits, header["blocksize"], bps + (mode in (8, 10)))
        padding = -bits.position % 8
        return bits.position + padding == bits.limit and bits.read(padding) == 0
    except ValueError:
        return False


class FlacDelimiter(_Base):
    """`flac ... -c -` output: 'fLaC' + metadata blocks (one zero-sample
    'header' unit), then frames. A frame ends where the running CRC-16 over
    the frame is zero AND a CRC-8-valid frame header starts. Stateful: each
    byte is examined once."""

    MAX_UNIT_BYTES = 128 * 1024

    def __init__(self, output_rate):
        super().__init__()
        self.output_rate = output_rate
        self._header_done = False
        self._scan = 0          # index into _buf of the next byte to fold into the CRC
        self._crc = 0
        self._cur = None        # current frame header info
        self._unconfirmed = 0   # cap structural checks without a following valid header

    def _parse_stream_header(self):
        b = self._buf
        if len(b) < 4:
            return None
        if bytes(b[:4]) != b"fLaC":
            raise self._invalid("missing fLaC stream marker")
        p = 4
        info = {}
        while True:
            if len(b) < p + 4:
                return None
            last, btype = b[p] >> 7, b[p] & 0x7F
            length = (b[p + 1] << 16) | (b[p + 2] << 8) | b[p + 3]
            if len(b) < p + 4 + length:
                return None
            if btype == 0 and length == 34 and p == 4:
                si = b[p + 4:p + 4 + 18]
                rate = (si[10] << 12) | (si[11] << 4) | (si[12] >> 4)
                info = {"rate": rate, "channels": ((si[12] >> 1) & 7) + 1,
                        "bps": (((si[12] & 1) << 4) | (si[13] >> 4)) + 1,
                        "min_block": (si[0] << 8) | si[1], "max_block": (si[2] << 8) | si[3]}
            p += 4 + length
            if last:
                break
        if info.get("rate") != self.output_rate or info.get("channels") != 2 or info.get("bps") != 16:
            raise self._invalid(f"FLAC STREAMINFO {info} does not match {self.output_rate} Hz stereo")
        self.first_info = info
        self._header_done = True
        return self._account(Unit(self._take(p), 0, kind="header", info=info))

    def feed(self, data):
        self._buf += data
        out = []
        if not self._header_done:
            u = self._parse_stream_header()
            if u is None:
                if len(self._buf) > self.MAX_UNIT_BYTES:
                    raise self._invalid("FLAC metadata exceeds the recorder stream limit")
                return out
            out.append(u)
        while True:
            b = self._buf
            if self._cur is None:
                h = parse_flac_frame_header(b, 0)
                if h == "short":
                    return out
                if h is None:
                    raise self._invalid("invalid FLAC frame header", out)
                if (h["channels"] != self.first_info["channels"]
                        or h["rate"] not in (None, self.output_rate)
                        or h["bps"] not in (None, self.first_info["bps"])
                        or h["blocksize"] > self.first_info["max_block"]):
                    raise self._invalid("FLAC audio frame geometry differs from STREAMINFO", out)
                self._cur, self._scan, self._crc, self._unconfirmed = h, 0, 0, 0
            n = len(b)
            i = self._scan
            c = self._crc
            minimum = self._cur["len"] + 2
            boundary = None
            while i < n:
                if i >= minimum and c == 0:
                    nh = parse_flac_frame_header(b, i) if b[i] == 0xFF else None
                    if nh not in (None, "short"):
                        boundary = i
                        break
                    if self._unconfirmed < 8:
                        self._unconfirmed += 1
                        if _flac_subframes_end_at(b, self._cur, self.first_info["bps"], i):
                            boundary = i
                            break
                    if nh == "short":
                        break           # wait for more bytes; do not fold b[i] yet
                c = ((c << 8) & 0xFFFF) ^ CRC16[((c >> 8) ^ b[i]) & 0xFF]
                i += 1
            self._scan, self._crc = i, c
            if boundary is None:
                if n > self.MAX_UNIT_BYTES:
                    raise self._invalid("FLAC audio frame exceeds the recorder stream limit", out)
                return out
            out.append(self._audio_unit(boundary))
            self._cur = None

    def _audio_unit(self, boundary):
        header = self._cur
        first = header["number"]
        if not header["variable_block"]:
            first *= self.first_info["max_block"]
        return self._account(Unit(self._take(boundary), header["blocksize"], info={"first_sample": first}))

    def _final_units(self):
        if self._cur is not None and self._crc == 0 and self._scan == len(self._buf) \
                and len(self._buf) >= self._cur["len"] + 2 \
                and _flac_subframes_end_at(self._buf, self._cur, self.first_info["bps"], len(self._buf)):
            u = self._audio_unit(len(self._buf))
            self._cur = None
            return [u]
        return []
