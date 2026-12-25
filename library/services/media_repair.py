"""Staged lossless repairs of native FLAC (roadmap 2.29, FLAC-E/H).

``stage(source, staging_root, operation)`` writes a repaired *copy* into a new private folder outside the library:

  unwrap_flac      removes foreign metadata (ID3, APE, Lyrics3) from around a native FLAC stream
  replace_artwork  replaces each malformed but readable embedded JPEG by a PNG of the pixels it still yields

The original is opened read-only.  A stage is kept only if every proof in ``PROOFS`` holds; otherwise everything this
call made is removed and the reason is given.  Nothing here promotes, installs or replaces a library file.

The folder holds the staged file, ``evidence.json`` and, for ``unwrap_flac``, ``foreign-metadata.bin`` (every byte that
was removed).  A folder that exists already is never touched, so an earlier stage cannot be overwritten.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat as _stat
import time
from io import BytesIO
from pathlib import Path

from django.conf import settings

from library.services import audio_identity, media_integrity
from library.services.media_integrity import REPLACE_ARTWORK, UNWRAP_FLAC
from library.services.media_structure import structure

OPERATIONS = (UNWRAP_FLAC, REPLACE_ARTWORK)
STAGED, REFUSED = "verified_lossless", "refused"
DEFAULT_TIMEOUT_SECONDS = 3600
#: Free space that must remain beyond the copy itself.
RESERVE_BYTES = 256 << 20
PROOFS = ("payload_identical", "native_check", "strict_identity_equals_reference", "streaminfo_unchanged",
          "other_metadata_unchanged", "pictures_accounted_for", "nothing_foreign", "original_unchanged")
#: Station storage that must never hold a stage.
_NOT_HERE = ("LIBRARY_ROOT", "WAVEFORMS_DIR", "PRODUCTION_MEDIA_ROOT", "MEDIA_ROOT", "STATIC_ROOT")
#: Foreign tags compared with the native ones.  TLEN is never carried over or offered: it is routinely wrong.
_NATIVE = {"TIT2": "title", "TPE1": "artist", "TPE2": "albumartist", "TALB": "album", "TDRC": "date", "TYER": "date",
           "TCON": "genre", "TRCK": "tracknumber", "TPOS": "discnumber", "TSRC": "isrc", "TCOM": "composer",
           "TCOP": "copyright", "TPUB": "organization"}
_ID3V1 = {"title": (3, 33), "artist": (33, 63), "album": (63, 93), "date": (93, 97)}


class Refused(Exception):
    pass


def _blocks_of(fd, start, end, left):
    position = start
    while position < end:
        left()
        block = os.pread(fd, min(1 << 20, end - position), position)
        if not block:
            raise Refused("the source ended early")
        yield block
        position += len(block)


def _sha(fd, start, end, left):
    digest = hashlib.sha256()
    for block in _blocks_of(fd, start, end, left):
        digest.update(block)
    return digest.hexdigest()


def private_root(path, *, control=False):
    """The staging folder, created if missing: ours alone, and not inside station storage. ``control``: the caller is
    ``media_remediation``, whose candidates lie in the Library's own private control folder."""
    path = Path(path)
    if not path.is_absolute():
        raise Refused("the staging folder must be an absolute path")
    real = Path(os.path.realpath(path))
    if control:
        from library.services import media_publication
        if not media_publication.private(real):
            raise Refused("the staging folder must be inside the private control folder")
    for name in () if control else _NOT_HERE:
        root = getattr(settings, name, None)
        if root and real.is_relative_to(os.path.realpath(root)):
            raise Refused(f"the staging folder must be outside {name}")
    try:
        real.mkdir(mode=0o700, exist_ok=True)
    except OSError as exc:
        raise Refused(f"the staging folder cannot be made: {exc.strerror}") from None
    info = os.stat(real)
    if info.st_uid != os.geteuid() or _stat.S_IMODE(info.st_mode) & 0o077:
        raise Refused("the staging folder must belong to this account and be closed to all others (mode 700)")
    return real


def _foreign_values(fd, s, native):
    """``(same, conflicting, unique)`` foreign tag values against the native Vorbis comments."""
    from mutagen.id3 import ID3
    same, conflicting, unique = {}, {}, {}

    def compare(name, value, source, cut=None):
        mine = [str(v).strip() for v in native.get(name, [])] if name else []
        value = value.strip()
        if not value:
            return
        if any(value == v or cut and v[:cut].strip() == value for v in mine):
            same[f"{source}:{name}"] = value
        elif mine:
            conflicting[f"{source}:{name}"] = {"foreign": value, "native": mine}
        else:
            unique[f"{source}:{name}"] = value
    for label, offset, length in s.leading + s.trailing:
        raw = os.pread(fd, length, offset)
        if label == "zero padding":
            continue
        if label.startswith("ID3v2"):
            for key, frame in ID3(BytesIO(raw)).items():
                if key == "TLEN":
                    continue
                text = "/".join(map(str, frame.text)) if hasattr(frame, "text") else f"({len(repr(frame))} characters)"
                if key[:4] in _NATIVE:
                    compare(_NATIVE[key[:4]], text, "ID3v2")
                else:
                    unique[f"ID3v2:{key}"] = text[:200]
        elif label == "ID3v1":
            for name, (a, b) in _ID3V1.items():
                compare(name, raw[a:b].split(b"\0")[0].decode("latin1"), "ID3v1", cut=b - a)
        else:
            unique[label] = f"{length} bytes"
    return same, conflicting, unique


def _png_blocks(blocks, left):
    """The metadata blocks with each malformed but readable JPEG replaced by a PNG of the same pixels."""
    from mutagen.flac import Picture
    from PIL import Image
    out, replaced = [], []
    for kind, body in blocks:
        if kind == 6:
            picture = Picture(body)
            if not media_integrity.ffmpeg_reads_image(picture.data, left()):
                with Image.open(BytesIO(picture.data)) as image:
                    if image.format != "JPEG":
                        raise Refused("only JPEG artwork is handled")
                    image.load()                # raises if any of it cannot be read
                    mode, size, pixels, profile = image.mode, image.size, image.tobytes(), image.info.get("icc_profile")
                    if mode not in ("RGB", "L"):
                        raise Refused(f"artwork in {mode} would need a colour conversion")
                    if image.getexif().get(0x0112, 1) != 1:
                        raise Refused("the artwork is stored rotated; a PNG would show it differently")
                    png = BytesIO()
                    Image.frombytes(mode, size, pixels).save(png, "PNG", optimize=True, icc_profile=profile)
                with Image.open(BytesIO(png.getvalue())) as again:
                    if (again.mode, again.size, again.tobytes()) != (mode, size, pixels):
                        raise Refused("the PNG does not hold the same pixels")
                if not media_integrity.ffmpeg_reads_image(png.getvalue(), left()):
                    raise Refused("the replacement is not clean either")
                replaced.append({"type": int(picture.type), "description": picture.desc, "size": list(size),
                                 "old_sha256": hashlib.sha256(picture.data).hexdigest(),
                                 "new_sha256": hashlib.sha256(png.getvalue()).hexdigest()})
                picture.data, picture.mime = png.getvalue(), "image/png"
                picture.width, picture.height = size
                picture.depth, picture.colors = 24 if mode == "RGB" else 8, 0
                body = picture.write()
                if len(body) >= 1 << 24:
                    raise Refused("the replacement is too large for a FLAC block")
        out.append((kind, body))
    return out, replaced


def _write(path, chunks):
    with open(path, "xb") as out:
        for chunk in chunks:
            out.write(chunk)
        out.flush()
        os.fsync(out.fileno())


def _metadata(fd, s):
    return [(kind, os.pread(fd, length - 4, offset + 4)) for kind, offset, length in s.facts["blocks"]]


def _prove(staged, reference, evidence, head, fd, source, left):
    """Every proof, on the staged file as it is on disk and on the original."""
    report = media_integrity.inspect(staged, timeout=left())
    if report.status != media_integrity.INSPECTED:
        raise Refused(f"the stage could not be inspected: {report.reason}")
    out = os.open(staged, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        t = structure(out)
        usable = t.kind == "flac" and not t.problems
        again = _metadata(out, t) if usable else []
        old, new = [b for b in head if b[0] == 6], [b for b in again if b[0] == 6]
        proofs = {
            "payload_identical": usable and _sha(out, t.facts["frames_start"], t.end, left) == evidence["payload_sha256"],
            "native_check": usable and "flac_integrity_failed" not in report.codes,
            "strict_identity_equals_reference": report.method == media_integrity.STRICT_FILE
            and audio_identity.same_audio(report.identity, reference),
            "streaminfo_unchanged": again[:1] == head[:1],
            "other_metadata_unchanged": [b for b in again if b[0] != 6] == [b for b in head if b[0] != 6],
            "pictures_accounted_for": len(old) == len(new)
            and sum(a != b for a, b in zip(old, new)) == len(evidence.get("artwork", ())),
            "nothing_foreign": usable and not t.regions,
        }
        evidence["staged_sha256"] = _sha(out, 0, t.size, left)
    finally:
        os.close(out)
    proofs["original_unchanged"] = (
        _sha(fd, 0, evidence["witness"]["size"], left) == evidence["original_sha256"]
        and all(audio_identity.same_witness(evidence["witness"], now) for now in (
            audio_identity.stat_source(source), audio_identity.stat_source_fd(fd, source))))
    evidence["proofs"] = {name: bool(proofs[name]) for name in PROOFS}
    failed = [name for name in PROOFS if not proofs[name]]
    if failed:
        raise Refused(f"not proven: {', '.join(failed)}")


def stage(source, staging_root, operation, *, accept_metadata_loss=False, timeout=DEFAULT_TIMEOUT_SECONDS,
          control=False):
    """Stage one repair.  Returns the evidence; ``result`` is "verified_lossless" or "refused" (with ``reason``)."""
    source, deadline = Path(source), time.monotonic() + timeout
    evidence = {"operation": operation, "source": str(source), "result": REFUSED}
    folder, made, fd = None, [], None

    def left():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise Refused(f"not finished in {round(timeout, 1):g} s")
        return seconds

    def discard():
        if folder is not None:                  # made by this call, and only by it
            for path in made:
                path.unlink(missing_ok=True)
            folder.rmdir()
    try:
        if operation not in OPERATIONS:
            raise Refused("unknown operation")
        root = private_root(staging_root, control=control)
        # 1. the reference: the original's own audio, proven complete
        report = media_integrity.inspect(source, timeout=left())
        if report.status != media_integrity.INSPECTED:
            raise Refused(f"{report.status}: {report.reason}")
        evidence.update(findings=report.findings, completeness=report.completeness, method=report.method)
        if report.repair["operation"] != operation:
            raise Refused("this operation does not apply to the file")
        if not report.repair["eligible"]:
            raise Refused(f"not eligible: {', '.join(report.repair['blocked_by'])}")
        reference = report.identity
        fd = os.open(source, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        if not audio_identity.same_witness(report.witness, audio_identity.stat_source_fd(fd, source)):
            raise Refused("the source changed")
        s = structure(fd)
        if shutil.disk_usage(root).free < s.size + RESERVE_BYTES:
            raise Refused("not enough scratch space")
        head = blocks = _metadata(fd, s)
        evidence.update(witness=report.witness, original_sha256=_sha(fd, 0, s.size, left),
                        payload_sha256=_sha(fd, s.facts["frames_start"], s.end, left),
                        md5_recorded=bool(int(s.facts["md5"], 16)), reference=reference)
        # 2. what will change
        if operation == UNWRAP_FLAC:
            from mutagen.flac import VCFLACDict
            native = {}
            for kind, body in head:
                if kind == 4:
                    native = {k.lower(): v for k, v in VCFLACDict(body).as_dict().items()}
            same, conflicting, unique = _foreign_values(fd, s, native)
            evidence["foreign"] = {"same": same, "conflicting": conflicting, "unique": unique,
                                   "loss_accepted": bool(accept_metadata_loss)}
            if (conflicting or unique) and not accept_metadata_loss:
                raise Refused("the foreign metadata holds values the native tags do not: an operator must decide")
        else:
            blocks, evidence["artwork"] = _png_blocks(head, left)
        # 3. the stage, in a folder nobody has used
        folder = root / f"{source.stem}.{operation}"
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError:
            folder = None
            raise Refused("a stage of this name exists already; it was not touched") from None
        if operation == UNWRAP_FLAC:
            removed = folder / "foreign-metadata.bin"
            made.append(removed)
            _write(removed, (b for _n, o, n, _s in s.regions for b in _blocks_of(fd, o, o + n, left)))
            evidence["foreign"]["kept_copy_sha256"] = hashlib.sha256(removed.read_bytes()).hexdigest()

        def content():
            yield b"fLaC"
            for number, (kind, body) in enumerate(blocks, 1):
                yield bytes((kind | (0x80 if number == len(blocks) else 0),)) + len(body).to_bytes(3, "big") + body
            yield from _blocks_of(fd, s.facts["frames_start"], s.end, left)
        staged = folder / source.name
        made.append(staged)
        _write(staged, content())
        _prove(staged, reference, evidence, head, fd, source, left)
        evidence.update(result=STAGED, staged=str(staged))
        record = folder / "evidence.json"
        made.append(record)
        _write(record, [(json.dumps(evidence, indent=1) + "\n").encode()])
        return evidence
    except Exception as exc:  # noqa: BLE001 -- a parser's surprise is a refusal, never a stage
        discard()
        reason = str(exc) if isinstance(exc, Refused) else getattr(exc, "strerror", None) or f"failed ({type(exc).__name__})"
        evidence.pop("staged", None)
        return {**evidence, "result": REFUSED, "reason": reason}
    except BaseException:                       # interrupted by the operator
        discard()
        raise
    finally:
        if fd is not None:
            os.close(fd)
