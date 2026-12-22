"""Deterministic media fixtures for the integrity service: generated audio only, one known condition each.

``build(folder)`` returns ``{file: (expected "completeness/method", codes that must be found, what is true about it)}``.
The method is ``file`` (the strict decode of the whole file passes), ``range`` or ``none``.  Not a test module.
"""
import subprocess
from io import BytesIO
from pathlib import Path

from library.services.media_structure import mpeg_frame


def ff(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)], check=True)


def syncsafe(n):
    return bytes(n >> shift & 0x7F for shift in (21, 14, 7, 0))


def id3v2(frames, version=3):
    body = b"".join(name + (len(data).to_bytes(4, "big") if version == 3 else syncsafe(len(data))) + b"\0\0" + data
                    for name, data in frames)
    return b"ID3" + bytes((version, 0, 0)) + syncsafe(len(body)) + body


def id3v1(title=b"Fixture"):
    return b"TAG" + title.ljust(30, b"\0") + b"Artist".ljust(30, b"\0") + b"\0" * 64 + b"\xff"


def lyrics3v2(fields=((b"IND", b"00"), (b"ETT", b"Fixture title"))):
    body = b"LYRICSBEGIN" + b"".join(k + b"%05d" % len(v) + v for k, v in fields)
    return body + b"%06d" % len(body) + b"LYRICS200"


def lyrics3v1(text=b"[00:01]la la la"):
    return b"LYRICSBEGIN" + text + b"LYRICSEND"


def ape(items=((b"Title", b"Fixture"), (b"REPLAYGAIN_TRACK_GAIN", b"-6.1 dB")), header=True):
    body = b"".join(len(v).to_bytes(4, "little") + b"\0" * 4 + k + b"\0" + v for k, v in items)

    def mark(flags):
        return b"APETAGEX" + (2000).to_bytes(4, "little") + (len(body) + 32).to_bytes(4, "little") + \
            len(items).to_bytes(4, "little") + flags.to_bytes(4, "little") + b"\0" * 8
    return (mark(0xA0000000) if header else b"") + body + mark(0x80000000 if header else 0)


def frames_of(data):
    """Offsets of the frames of a bare MPEG stream."""
    offsets, pos = [], 0
    while pos < len(data) and (frame := mpeg_frame(data[pos:pos + 4])):
        offsets.append(pos)
        pos += frame[0]
    assert pos == len(data), "the base stream must be whole"
    return offsets


def jpeg(defect=""):
    from PIL import Image
    image = Image.linear_gradient("L").resize((200, 200)).convert("RGB")
    out = BytesIO()
    image.save(out, "JPEG", quality=90)
    data = out.getvalue()
    return {"": data, "app": data[:2] + b"\xff\xee\x00\x04Ad" + data[2:], "cut": data[:len(data) // 2],
            "noise": b"\xff\xd8\xff\xe0" + bytes(range(256)) * 12}[defect]


def with_pictures(source, target, *pictures):
    from mutagen.flac import FLAC, Picture
    target.write_bytes(source.read_bytes())
    tags = FLAC(target)
    tags["title"], tags["artist"], tags["comment"] = "Native title", "Native artist", "kept"
    for kind, mime, description, data in pictures:
        picture = Picture()
        picture.type, picture.mime, picture.desc, picture.data = kind, mime, description, data
        tags.add_picture(picture)
    tags.save()


def build(folder):
    folder = Path(folder)
    noise = ("-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=0.3:duration=8:sample_rate={r}:seed=3")

    def source(rate=44100):
        return [part.format(r=rate) for part in noise]
    ff(*source(), "-ac", 2, "-c:a", "libmp3lame", "-b:a", "128k", "-id3v2_version", 0, "-write_xing", 1, folder / "base.mp3")
    ff(*source(), "-ac", 2, "-c:a", "mp2", "-b:a", "192k", folder / "clean-mp2.mp2")
    ff(*source(48000), "-ac", 1, "-c:a", "libmp3lame", "-q:a", 4, "-id3v2_version", 0, folder / "clean-mono-48k-vbr.mp3")
    ff(*source(22050), "-ac", 2, "-c:a", "libmp3lame", "-b:a", "64k", "-id3v2_version", 0, folder / "clean-mpeg2-22k.mp3")
    ff(*source(), "-ac", 2, "-c:a", "aac", "-b:a", "128k", folder / "clean-aac.m4a")
    ff(*source(), "-ac", 2, folder / "clean.wav")
    ff(*source(), "-ac", 2, folder / "clean.flac")
    ff(*source(96000), "-ac", 2, "-sample_fmt", "s32", "-bits_per_raw_sample", 24, folder / "clean-96k-24bit.flac")
    ff(*source(48000), "-ac", 1, folder / "clean-mono.flac")
    audio = (folder / "base.mp3").read_bytes()
    flac = (folder / "clean.flac").read_bytes()
    offsets = frames_of(audio)
    middle, last = offsets[len(offsets) // 2], offsets[-1]
    cases = {name: (verdict, (), "clean control") for name, verdict in (
        ("base.mp3", "complete/file"), ("clean-mp2.mp2", "no_loss_found/file"), ("clean-mono-48k-vbr.mp3", "complete/file"),
        ("clean-mpeg2-22k.mp3", "complete/file"), ("clean-aac.m4a", "no_loss_found/file"), ("clean.wav", "not_assessed/file"),
        ("clean.flac", "complete/file"), ("clean-96k-24bit.flac", "complete/file"), ("clean-mono.flac", "complete/file"))}

    def add(name, data, verdict, codes, truth):
        (folder / name).write_bytes(data)
        cases[name] = (verdict, codes, truth)
    v2, v1 = id3v2([(b"TIT2", b"\0Fixture"), (b"TPE1", b"\0Artist")]), id3v1()
    old, ok, no = ("valid_historical_metadata",), "complete/range", "unproven/none"
    # ---- metadata at the ends of an intact MPEG stream
    add("id3-both.mp3", v2 + audio + v1, "complete/file", (), "ordinary ID3v2 and ID3v1")
    add("lyrics3v2.mp3", v2 + audio + lyrics3v2() + v1, ok, old, "valid Lyrics3 v2")
    add("lyrics3v1.mp3", v2 + audio + lyrics3v1() + v1, ok, old, "valid Lyrics3 v1")
    add("apev2.mp3", v2 + audio + ape() + v1, "complete/file", old, "valid APEv2")
    add("apev2-no-header.mp3", audio + ape(header=False), ok, old, "valid APEv2, footer only")
    add("stacked.mp3", v2 + audio + ape() + lyrics3v2() + v1, "complete/file", old, "APEv2, Lyrics3 and ID3v1")
    add("stacked-no-header.mp3", v2 + audio + ape(header=False) + lyrics3v2() + v1, ok, old, "the same, APEv2 with footer only")
    add("id3v2-twice.mp3", v2 + v2 + audio + v1, "complete/file", (), "two leading ID3v2 tags")
    add("id3v1-twice.mp3", v2 + audio + v1 + v1, "complete/file", (), "two ID3v1 tags")
    add("bom.mp3", id3v2([(b"TIT2", b"\x01F\0i\0x\0")]) + audio + v1, ok, (), "UTF-16 text without a byte order mark")
    add("bad-art.mp3", id3v2([(b"TIT2", b"\0Fixture"), (b"APIC", b"\0image/jpeg\0\x03\0" + jpeg("app"))]) + audio, ok, (),
        "JPEG with a malformed APP segment in ID3v2")
    # ---- malformed, but both ends are fixed by something else (B1)
    bounded = ("malformed_metadata_bounded",)
    add("lyrics3v2-bad-size.mp3", v2 + audio + lyrics3v2()[:-15] + b"000999LYRICS200" + v1, ok, bounded, "Lyrics3 v2 with a wrong size")
    add("apev2-bad-count.mp3", v2 + audio + ape().replace(b"\x02\0\0\0\0\0\0\x80", b"\x09\0\0\0\0\0\0\x80") + lyrics3v1() + v1,
        "complete/file", bounded, "APEv2 whose item count is wrong")
    broken_id3 = bytearray(id3v2([(b"TIT2", b"\x01F\0i\0x\0"), (b"TPE1", b"\0Artist")]))
    broken_id3[-16:-12] = b"\x01\x02\x03\x04"
    add("id3v2-bad-frame.mp3", bytes(broken_id3) + audio, ok, bounded, "ID3v2: one frame unreadable, size right")
    # ---- a signature proves nothing by itself (B1)
    unknown = ("unidentified_bytes",)
    add("sign-lyrics.mp3", v2 + audio + b"LYRICSBEGIN" + b"some words " * 40 + v1, no, unknown, "Lyrics3 beginning, no end")
    add("sign-ape.mp3", v2 + audio + b"APETAGEX" + b"some words " * 40, "unproven/file", unknown, "APE signature, nothing else")
    add("sign-tag.mp3", v2 + audio + b"TAG" + b"some words " * 40, "unproven/file", unknown, "ID3v1 signature, wrong length")
    add("lyrics3v1-no-start.mp3", v2 + audio + b"la la laLYRICSEND" + v1, no, unknown, "Lyrics3 v1 without its beginning")
    add("lyrics-around-audio.mp3", v2 + audio[:middle] + b"LYRICSBEGIN" + audio[middle:offsets[len(offsets) // 2 + 40]] + b"LYRICS200" + v1,
        "incomplete_or_damaged/none", unknown, "40 audio frames between Lyrics3 markers")
    add("junk-tail.mp3", v2 + audio + b"unknown trailing words " * 9 + v1, no, unknown, "unknown bytes after the audio")
    for n in (3, 4, 5, 9):                      # an ID3 header that ends early
        add(f"id3-stub-{n}.mp3", v2 + audio + b"ID3\x04\0\0\0\0\0"[:n], "unproven/none", unknown, f"only {n} bytes of a trailing ID3v2 header")
    # ---- zeros: every byte is read (B1)
    add("zero-padding.mp3", v2 + audio + b"\0" * 700 + v1, "complete/file", ("padding",), "zeros before ID3v1")
    add("zeros-long.mp3", v2 + audio + b"\0" * 200000 + lyrics3v2() + v1, ok, ("padding",), "200,000 zeros, then Lyrics3")
    add("zeros-then-data.mp3", v2 + audio + b"\0" * 70000 + b"not zero " * 60 + lyrics3v2() + v1, no, unknown, "70,000 zeros, then unknown bytes")
    add("zeros-behind-tag.mp3", v2 + audio + ape(header=False) + b"\0" * 500, ok, ("padding", *old), "APEv2, then zeros")
    # ---- before the audio (B3).  The Lyrics3 tag only makes today's decoder refuse the file.
    tail = lyrics3v2() + v1
    add("junk-lead.mp3", v2 + b"unknown leading words " * 9 + audio + tail, no, unknown, "unknown bytes before the audio")
    add("zeros-lead.mp3", v2 + b"\0" * 90000 + audio + tail, ok, ("padding",), "90,000 zeros before the audio")
    add("zeros-lead-data.mp3", v2 + b"\0" * 70000 + b"x" + b"\0" * 300 + audio + tail, no, unknown, "one byte among leading zeros")
    swallow = 12
    add("id3v2-swallows.mp3", b"ID3\3\0\0" + syncsafe(len(v2) - 10 + offsets[swallow]) + v2[10:] + audio + tail, no,
        ("malformed_id3v2", *unknown), "ID3v2 size reaches over 12 audio frames")
    add("joined.mp3", v2 + audio + v1 + v2 + audio + v1, "unproven/file", ("metadata_between_frames",), "two whole files joined")
    # ---- missing or damaged MPEG audio (B2)
    bad = "incomplete_or_damaged"
    add("partial-last-frame.mp3", v2 + audio[:last + 200] + v1, f"{bad}/file", ("partial_final_frame",), "last frame cut")
    add("cut-mid-frame.mp3", v2 + audio[:middle + 90], f"{bad}/file", ("partial_final_frame", "frames_missing"), "download stopped half way")
    add("cut-between-frames.mp3", v2 + audio[:middle], f"{bad}/file", ("frames_missing",), "half the frames missing, cut exactly between two")
    five = audio[:middle] + audio[offsets[len(offsets) // 2 + 5]:]
    add("frames-removed.mp3", five, f"{bad}/file", ("frames_missing",), "five whole frames removed from the middle")
    add("frames-removed-lyrics.mp3", v2 + five + tail, f"{bad}/none", ("frames_missing",), "the same, refused today because of Lyrics3")
    add("cut-lyrics.mp3", v2 + audio[:middle] + tail, f"{bad}/none", ("frames_missing",), "half the frames missing, refused today")
    add("one-frame-less-lyrics.mp3", v2 + audio[:last] + tail, "no_loss_found/range", ("frame_count_off_by_one",),
        "one frame missing: not separable from another way of counting")
    add("frames-added-lyrics.mp3", v2 + audio + audio[middle:] + tail, no, ("more_frames_than_declared",), "more frames than the encoder wrote")
    add("extra-partial-lyrics.mp3", v2 + audio + audio[middle:middle + 100] + tail, "unproven/file", ("extra_partial_frame",), "every frame, and a piece of another")
    add("hole.mp3", v2 + audio[:middle] + b"\0" * 2000 + audio[middle + 2000:] + v1, f"{bad}/none", ("audio_damaged",), "2,000 bytes zeroed")
    damaged = bytearray(audio)
    damaged[middle + 40:middle + 120] = bytes(range(80))
    # Known limit: neither FFmpeg nor the frame headers can tell.  MPEG frames without a checksum prove nothing here.
    add("payload-changed.mp3", bytes(damaged), "complete/file", (), "NOT DETECTABLE: 80 bytes changed inside one frame")
    # ---- an incomplete last frame and nothing else, as in 72 of WRJE's 200 sampled failures
    plain = bytearray(audio)                    # the same frames without the encoder's count
    at = plain.find(b"Info") if b"Info" in plain[:200] else plain.find(b"Xing")
    plain[at:at + 4] = b"\0" * 4
    plain = bytes(plain)
    cut = plain[:last + 300]
    end = ("partial_final_frame",)
    add("terminal-id3.mp3", v2 + cut + v1, f"{bad}/none", end, "last frame cut, ID3 only, no count")
    add("terminal-apev2.mp3", v2 + cut + ape() + v1, f"{bad}/file", end, "last frame cut, APEv2, no count")
    add("terminal-lyrics.mp3", v2 + cut + lyrics3v2() + v1, f"{bad}/none", end, "last frame cut, Lyrics3, no count")
    add("terminal-counted.mp3", v2 + audio[:last + 300] + lyrics3v2() + v1, f"{bad}/none", (*end, "frame_count_off_by_one"),
        "last frame cut; the encoder counted it")
    add("terminal-stub.mp3", v2 + cut[:last + 30] + lyrics3v2() + v1, f"{bad}/none", end, "only 30 bytes of the last frame")
    add("terminal-and-hole.mp3", v2 + plain[:middle] + b"\0" * 2000 + cut[middle + 2000:] + v1, f"{bad}/none", (*end, "audio_damaged"),
        "last frame cut and a hole")
    add("terminal-and-junk.mp3", v2 + b"unknown leading words " * 9 + cut + tail, f"{bad}/none", (*end, "unidentified_bytes"),
        "last frame cut and unknown bytes before the audio")
    add("terminal-truncated.mp3", v2 + audio[:middle + 90] + tail, f"{bad}/file", (*end, "frames_missing"), "cut half way, by the encoder's count")
    # ---- FLAC
    foreign = ("foreign_metadata",)
    add("flac-id3-both.flac", v2 + flac + v1, ok, foreign, "native FLAC wrapped in ID3v2 and ID3v1")
    add("flac-id3-lead.flac", v2 + flac, "complete/file", foreign, "leading ID3v2")
    add("flac-id3-tail.flac", flac + v1, ok, foreign, "trailing ID3v1")
    add("flac-id3-bad-frame.flac", bytes(broken_id3) + flac + v1, ok, bounded, "leading ID3v2 with an unreadable frame")
    add("flac-junk-tail.flac", flac + b"unknown trailing words " * 9, f"{bad}/none", ("flac_integrity_failed",),
        "LIMIT: whole FLAC, then unknown bytes; not told apart from damage")
    unsigned = bytearray(flac)
    unsigned[26:42] = bytes(16)
    add("flac-no-md5.flac", bytes(unsigned), "complete/file", ("no_streaminfo_md5",), "MD5 not recorded")
    add("flac-id3-no-md5.flac", v2 + bytes(unsigned) + v1, ok, ("foreign_metadata", "no_streaminfo_md5"), "wrapped, MD5 not recorded")
    broken = bytearray(flac)
    broken[len(flac) // 2:len(flac) // 2 + 64] = bytes(64)
    add("flac-damaged.flac", bytes(broken), f"{bad}/none", ("flac_integrity_failed",), "64 bytes zeroed in the frames")
    add("flac-damaged-wrapped.flac", v2 + bytes(broken) + v1, f"{bad}/none", ("foreign_metadata", "flac_integrity_failed"), "damaged and wrapped")
    add("flac-cut.flac", flac[:len(flac) * 2 // 3], f"{bad}/none", ("flac_integrity_failed",), "last third missing")
    wrong = bytearray(flac)
    wrong[26] ^= 0xFF
    add("flac-wrong-md5.flac", bytes(wrong), "unproven/file", ("flac_integrity_failed",), "MD5 contradicts the audio")
    add("flac-wrong-md5-wrapped.flac", v2 + bytes(wrong), "unproven/file", ("flac_integrity_failed",), "the same, leading ID3v2")
    for name, pictures, verdict, codes, truth in (
            ("flac-good-art.flac", [(3, "image/jpeg", "front", jpeg())], "complete/file", (), "valid JPEG"),
            ("flac-app-art.flac", [(3, "image/jpeg", "front", jpeg("app")), (4, "image/jpeg", "back", jpeg())], ok,
             ("artwork_defect_readable",), "one malformed and one valid JPEG"),
            ("flac-cut-art.flac", [(3, "image/jpeg", "", jpeg("cut"))], "complete/file", ("artwork_unreadable",), "half a JPEG"),
            ("flac-noise-art.flac", [(3, "image/jpeg", "", jpeg("noise"))], ok, ("artwork_unreadable",), "not an image")):
        with_pictures(folder / "clean.flac", folder / name, *pictures)
        cases[name] = (verdict, codes, truth)
    # ---- others
    aac = (folder / "clean-aac.m4a").read_bytes()
    add("aac-cut.m4a", aac[:len(aac) * 3 // 4], f"{bad}/none", ("audio_truncated",), "end of the file missing")
    ff("-i", folder / "clean-aac.m4a", "-c", "copy", "-movflags", "+faststart", folder / "aac-front.m4a")
    front = (folder / "aac-front.m4a").read_bytes()
    cases["aac-front.m4a"] = ("no_loss_found/file", (), "clean control, index first")
    add("aac-front-cut.m4a", front[:len(front) * 3 // 4], f"{bad}/none", ("audio_truncated",), "audio cut, index intact")
    add("mp3-named.flac", v2 + audio + v1, "complete/file", (), "MP3 with the wrong extension")
    add("not-audio.mp3", b"This is text, not audio.\n" * 400, no, ("unsupported_or_ambiguous",), "text")
    add("empty.mp3", b"", no, (), "empty file")
    return cases
