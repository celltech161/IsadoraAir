"""PROTOTYPE.  Deterministic fixtures: generated audio only, one known condition each.  ``build(folder)`` returns
``{file: (expected audio verdict, codes that must be found, what is true about it)}``; the verdict is "complete",
"damaged" or "unproven"."""
import subprocess
from io import BytesIO
from pathlib import Path

from media_structure import mpeg_frame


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
    cases = {name: ("complete", (), "clean control") for name in (
        "base.mp3", "clean-mp2.mp2", "clean-mono-48k-vbr.mp3", "clean-mpeg2-22k.mp3", "clean-aac.m4a", "clean.wav",
        "clean.flac", "clean-96k-24bit.flac", "clean-mono.flac")}

    def add(name, data, verdict, codes, truth):
        (folder / name).write_bytes(data)
        cases[name] = (verdict, codes, truth)
    v2, v1 = id3v2([(b"TIT2", b"\0Fixture"), (b"TPE1", b"\0Artist")]), id3v1()
    # ---- metadata at the ends of an intact MPEG stream
    add("id3-both.mp3", v2 + audio + v1, "complete", (), "ordinary ID3v2 and ID3v1")
    add("lyrics3v2.mp3", v2 + audio + lyrics3v2() + v1, "complete", ("valid_historical_metadata",), "valid Lyrics3 v2")
    add("lyrics3v1.mp3", v2 + audio + lyrics3v1() + v1, "complete", ("valid_historical_metadata",), "valid Lyrics3 v1")
    add("apev2.mp3", v2 + audio + ape() + v1, "complete", ("valid_historical_metadata",), "valid APEv2")
    add("apev2-no-header.mp3", audio + ape(header=False), "complete", ("valid_historical_metadata",), "valid APEv2, footer only")
    add("stacked.mp3", v2 + audio + ape() + lyrics3v2() + v1, "complete", ("valid_historical_metadata",), "APEv2, Lyrics3 and ID3v1")
    add("id3v2-twice.mp3", v2 + v2 + audio + v1, "complete", (), "two leading ID3v2 tags")
    add("lyrics3v2-bad-size.mp3", v2 + audio + lyrics3v2()[:-15] + b"000999LYRICS200" + v1, "complete",
        ("malformed_lyrics3", "unparsed_metadata_after_audio"), "Lyrics3 v2 with a wrong size")
    add("lyrics3v1-no-start.mp3", v2 + audio + b"la la laLYRICSEND" + v1, "unproven",
        ("malformed_lyrics3", "unrecognized_bytes_after_audio"), "Lyrics3 v1 without its beginning")
    add("apev2-bad-count.mp3", v2 + audio + ape().replace(b"\x02\0\0\0\0\0\0\x80", b"\x09\0\0\0\0\0\0\x80") + v1, "complete",
        ("malformed_apev2", "unparsed_metadata_after_audio"), "APEv2 whose item count is wrong")
    add("zero-padding.mp3", v2 + audio + b"\0" * 700 + v1, "complete", ("padding_after_audio",), "zeros before ID3v1")
    add("id3v1-twice.mp3", v2 + audio + v1 + v1, "complete", ("unparsed_metadata_after_audio",), "two ID3v1 tags")
    add("junk-tail.mp3", v2 + audio + b"unknown trailing words " * 9 + v1, "unproven", ("unrecognized_bytes_after_audio",), "unknown bytes")
    add("bom.mp3", id3v2([(b"TIT2", b"\x01F\0i\0x\0")]) + audio + v1, "complete", (), "UTF-16 text without a byte order mark")
    add("bad-art.mp3", id3v2([(b"TIT2", b"\0Fixture"), (b"APIC", b"\0image/jpeg\0\x03\0" + jpeg("app"))]) + audio, "complete", (),
        "JPEG with a malformed APP segment in ID3v2")
    add("joined.mp3", v2 + audio + v1 + v2 + audio + v1, "unproven", ("metadata_between_frames",), "two whole files joined: tags inside the audio")
    # ---- damaged MPEG audio
    add("partial-last-frame.mp3", v2 + audio[:last + 200] + v1, "damaged", ("partial_final_frame",), "last frame cut")
    add("cut-mid-frame.mp3", v2 + audio[:middle + 90], "damaged", ("partial_final_frame",), "download stopped half way")
    add("cut-between-frames.mp3", v2 + audio[:middle], "complete", ("frame_count_differs",), "half the frames missing, cut exactly between two")
    add("hole.mp3", v2 + audio[:middle] + b"\0" * 2000 + audio[middle + 2000:] + v1, "damaged", ("audio_damaged",), "2,000 bytes zeroed")
    add("frames-removed.mp3", audio[:middle] + audio[offsets[len(offsets) // 2 + 5]:], "complete", ("frame_count_differs",),
        "five whole frames removed from the middle")
    damaged = bytearray(audio)
    damaged[middle + 40:middle + 120] = bytes(range(80))
    # Known limit: neither FFmpeg nor the frame headers can tell.  MPEG frames without a checksum prove nothing here.
    add("payload-changed.mp3", bytes(damaged), "complete", (), "NOT DETECTABLE: 80 bytes changed inside one frame")
    # ---- FLAC
    (folder / "clean.flac").write_bytes(flac)
    add("flac-id3-both.flac", v2 + flac + v1, "complete", ("foreign_metadata",), "native FLAC wrapped in ID3v2 and ID3v1")
    add("flac-id3-lead.flac", v2 + flac, "complete", ("foreign_metadata",), "leading ID3v2")
    add("flac-id3-tail.flac", flac + v1, "complete", ("foreign_metadata",), "trailing ID3v1")
    unsigned = bytearray(flac)
    unsigned[26:42] = bytes(16)
    add("flac-no-md5.flac", bytes(unsigned), "complete", ("no_streaminfo_md5",), "MD5 not recorded")
    add("flac-id3-no-md5.flac", v2 + bytes(unsigned) + v1, "complete", ("foreign_metadata", "no_streaminfo_md5"), "wrapped, MD5 not recorded")
    broken = bytearray(flac)
    broken[len(flac) // 2:len(flac) // 2 + 64] = bytes(64)
    add("flac-damaged.flac", bytes(broken), "damaged", ("flac_integrity_failed",), "64 bytes zeroed in the frames")
    add("flac-damaged-wrapped.flac", v2 + bytes(broken) + v1, "damaged", ("foreign_metadata", "flac_integrity_failed"), "damaged and wrapped")
    add("flac-cut.flac", flac[:len(flac) * 2 // 3], "damaged", ("flac_integrity_failed",), "last third missing")
    wrong = bytearray(flac)
    wrong[26] ^= 0xFF
    add("flac-wrong-md5-wrapped.flac", v2 + bytes(wrong), "damaged", ("flac_integrity_failed",), "MD5 contradicts the audio")
    for name, pictures, verdict, codes, truth in (
            ("flac-good-art.flac", [(3, "image/jpeg", "front", jpeg())], "complete", (), "valid JPEG"),
            ("flac-app-art.flac", [(3, "image/jpeg", "front", jpeg("app")), (4, "image/jpeg", "back", jpeg())], "complete",
             ("artwork_defect_readable",), "one malformed and one valid JPEG"),
            ("flac-cut-art.flac", [(3, "image/jpeg", "", jpeg("cut"))], "complete", ("artwork_unreadable",), "half a JPEG"),
            ("flac-noise-art.flac", [(3, "image/jpeg", "", jpeg("noise"))], "complete", ("artwork_unreadable",), "not an image")):
        with_pictures(folder / "clean.flac", folder / name, *pictures)
        cases[name] = (verdict, codes, truth)
    # ---- others
    aac = (folder / "clean-aac.m4a").read_bytes()
    add("aac-cut.m4a", aac[:len(aac) * 3 // 4], "damaged", (), "end of the file missing")
    ff("-i", folder / "clean-aac.m4a", "-c", "copy", "-movflags", "+faststart", folder / "aac-front.m4a")
    front = (folder / "aac-front.m4a").read_bytes()
    cases["aac-front.m4a"] = ("complete", (), "clean control, index first")
    add("aac-front-cut.m4a", front[:len(front) * 3 // 4], "damaged", ("audio_truncated",), "audio cut, index intact")
    add("mp3-named.flac", v2 + audio + v1, "complete", (), "MP3 with the wrong extension")
    add("not-audio.mp3", b"This is text, not audio.\n" * 400, "unproven", ("unsupported_or_ambiguous",), "text")
    add("empty.mp3", b"", "unproven", (), "empty file")
    return cases
