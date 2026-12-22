"""PROTOTYPE, not production code (FLAC-E/H).  Staged lossless repairs of native FLAC.

Writes only into a private staging folder; the original is opened read-only and proven unchanged afterwards.  Nothing
is ever promoted from here.  A stage is kept only if every proof holds; otherwise it is deleted and the reason given.
"""
import hashlib
import json
import os
import shutil
from io import BytesIO
from pathlib import Path

from library.services import audio_identity
from media_inspect import flac_test, inspect, strict, view
from media_structure import structure

RESERVE_BYTES = 256 << 20
#: Foreign tags compared with the native ones.  TLEN is never carried over: it is routinely wrong.
_NATIVE = {"TIT2": "title", "TPE1": "artist", "TPE2": "albumartist", "TALB": "album", "TDRC": "date", "TYER": "date",
           "TCON": "genre", "TRCK": "tracknumber", "TPOS": "discnumber", "TSRC": "isrc", "TCOM": "composer",
           "TCOP": "copyright", "TPUB": "organization"}
_ID3V1 = {"title": (3, 33), "artist": (33, 63), "album": (63, 93), "date": (93, 97)}


class Refused(Exception):
    pass


def _sha(fd, start, end):
    digest, position = hashlib.sha256(), start
    while position < end:
        block = os.pread(fd, min(1 << 20, end - position), position)
        if not block:
            raise Refused("the source ended early")
        digest.update(block)
        position += len(block)
    return digest.hexdigest()


def _copy(fd, start, end, out):
    position = start
    while position < end:
        block = os.pread(fd, min(1 << 20, end - position), position)
        if not block:
            raise Refused("the source ended early")
        out.write(block)
        position += len(block)


def foreign_values(fd, s, native):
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


def _png_blocks(fd, s):
    """The metadata blocks with each readable but malformed JPEG replaced by a PNG of the same pixels."""
    import subprocess
    from mutagen.flac import Picture
    from PIL import Image
    out, replaced = [], []
    for kind, offset, length in s.facts["blocks"]:
        body = os.pread(fd, length - 4, offset + 4)
        if kind == 6:
            picture = Picture(body)
            probe = subprocess.run(["ffprobe", "-v", "error", "-f", "image2pipe", "-i", "pipe:0"], input=picture.data,
                                   capture_output=True)
            if probe.stderr or probe.returncode:
                with Image.open(BytesIO(picture.data)) as image:
                    if image.format != "JPEG":
                        raise Refused("only JPEG artwork is handled")
                    image.load()                # raises if any of it cannot be read
                    pixels, mode, size = image.tobytes(), image.mode, image.size
                    if mode not in ("RGB", "L"):
                        raise Refused(f"artwork in {mode} would need a colour conversion")
                    png = BytesIO()
                    Image.frombytes(mode, size, pixels).save(png, "PNG", optimize=True)
                with Image.open(BytesIO(png.getvalue())) as again:
                    if (again.mode, again.size, again.tobytes()) != (mode, size, pixels):
                        raise Refused("the PNG does not hold the same pixels")
                check = subprocess.run(["ffprobe", "-v", "error", "-f", "image2pipe", "-i", "pipe:0"],
                                       input=png.getvalue(), capture_output=True)
                if check.stderr or check.returncode:
                    raise Refused("the replacement is not clean either")
                replaced.append({"type": picture.type, "description": picture.desc, "size": list(size),
                                 "old_sha256": hashlib.sha256(picture.data).hexdigest(),
                                 "new_sha256": hashlib.sha256(png.getvalue()).hexdigest()})
                picture.data, picture.mime = png.getvalue(), "image/png"
                picture.width, picture.height, picture.depth, picture.colors = *size, 24 if mode == "RGB" else 8, 0
                body = picture.write()
                if len(body) >= 1 << 24:
                    raise Refused("the replacement is too large for a FLAC block")
        out.append((kind, body))
    if not replaced:
        raise Refused("no malformed but readable JPEG")
    return out, replaced


def stage(source, folder, operation, *, accept_metadata_loss=False, reserve=RESERVE_BYTES, before_verify=None):
    """Returns the evidence, with ``result`` "verified_lossless" or "refused".  ``before_verify`` is a test hook."""
    source, folder = Path(source), Path(folder)
    evidence, created = {"operation": operation, "file": source.name}, []
    try:
        fd = os.open(source, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError as exc:
        return {**evidence, "result": "refused", "reason": f"cannot be opened: {exc.strerror}"}
    try:
        witness = audio_identity.stat_source_fd(fd, source)
        s = structure(fd)
        if s.kind != "flac" or s.problems:
            raise Refused("not a native FLAC stream with a readable structure")
        if any(status not in ("parsed", "padding") for _n, _o, _l, status in s.regions):
            raise Refused("some bytes around the audio are not identified")
        if shutil.disk_usage(folder).free < s.size + reserve:
            raise Refused("not enough scratch space")
        from mutagen.flac import FLAC
        # 1. the reference: the original's own audio, complete by the native decoder and by the strict one
        good, reason = flac_test(fd, s)
        if not good:
            raise Refused(f"the original audio is not intact: {reason}")
        range_source, fds, keep = view(fd, s)
        reference, line, _status = strict(range_source, fds, s.facts["rate"])
        os.close(keep)
        if reference is None or s.facts["total_samples"] and reference["frames"] != s.facts["total_samples"]:
            raise Refused(f"the original audio could not be verified: {line or 'length'}")
        payload = _sha(fd, s.facts["frames_start"], s.end)
        evidence.update(original_sha256=_sha(fd, 0, s.size), payload_sha256=payload, md5_recorded=bool(int(s.facts["md5"], 16)),
                        reference={k: reference[k] for k in ("sha256", "frames", "sample_rate")})
        head = [(kind, os.pread(fd, length - 4, offset + 4)) for kind, offset, length in s.facts["blocks"]]
        blocks = head
        if operation == "unwrap_flac":
            if not s.leading and not s.trailing:
                raise Refused("nothing foreign around it")
            removed = folder / f"{source.name}.foreign.bin"
            with open(removed, "xb") as out:    # never over an earlier stage's files
                created.append(removed)
                for _name, offset, length in s.leading + s.trailing:
                    _copy(fd, offset, offset + length, out)
                out.flush()
                os.fsync(out.fileno())
        elif operation == "replace_artwork":
            blocks, evidence["artwork"] = _png_blocks(fd, s)
            if s.leading or s.trailing:
                raise Refused("foreign metadata must be dealt with first")
        else:
            raise Refused("unknown operation")
        staged = folder / f"{source.name}.staged"
        with open(staged, "xb") as out:
            created.append(staged)
            out.write(b"fLaC")
            for number, (kind, body) in enumerate(blocks):
                out.write(bytes((kind | (0x80 if number == len(blocks) - 1 else 0),)) + len(body).to_bytes(3, "big") + body)
            _copy(fd, s.facts["frames_start"], s.end, out)
            out.flush()
            os.fsync(out.fileno())
        if operation == "unwrap_flac":
            native = {k.lower(): v for k, v in (FLAC(staged).tags or {}).as_dict().items()} if FLAC(staged).tags else {}
            same, conflicting, unique = foreign_values(fd, s, native)
            evidence["foreign"] = {"same": same, "conflicting": conflicting, "unique": unique,
                                   "kept_copy_sha256": hashlib.sha256(removed.read_bytes()).hexdigest()}
            if (conflicting or unique) and not accept_metadata_loss:
                raise Refused("the foreign metadata holds values the native tags do not: an operator must decide")
        if before_verify:
            before_verify(staged)
        # 2. the proofs, on the stage itself
        out_fd = os.open(staged, os.O_RDONLY | os.O_CLOEXEC)
        try:
            t = structure(out_fd)
            again = [(kind, os.pread(out_fd, length - 4, offset + 4)) for kind, offset, length in t.facts.get("blocks", ())]
            identity, problem = audio_identity.compute_or_none(staged)
            proofs = {
                "payload_identical": not t.problems and _sha(out_fd, t.facts["frames_start"], t.end) == payload,
                "native_check": flac_test(out_fd, t)[0],
                "strict_identity_equals_reference": bool(identity) and audio_identity.same_audio(identity, reference),
                "streaminfo_unchanged": again[:1] == head[:1],
                "other_metadata_unchanged": [b for b in again if b[0] != 6] == [b for b in head if b[0] != 6],
                "nothing_foreign": not t.leading and not t.trailing,
            }
            old, new = [b for b in head if b[0] == 6], [b for b in again if b[0] == 6]
            changed = sum(a != b for a, b in zip(old, new))
            proofs["pictures_accounted_for"] = len(old) == len(new) and changed == len(evidence.get("artwork", ()))
            proofs["original_unchanged"] = audio_identity.same_witness(witness, audio_identity.stat_source(source)) and \
                _sha(fd, 0, s.size) == evidence["original_sha256"]
        finally:
            os.close(out_fd)
        evidence["proofs"] = proofs
        failed = [name for name, holds in proofs.items() if not holds]
        if failed:
            raise Refused(f"not proven: {', '.join(failed)}" + (f" ({problem})" if problem else ""))
        after = inspect(staged)
        evidence.update(result="verified_lossless", staged_sha256=hashlib.sha256(staged.read_bytes()).hexdigest(),
                        stage_findings=[f["code"] for f in after["findings"]])
        return evidence
    except (Refused, OSError, ValueError) as exc:
        for path in created:                    # only what this call made; a name already taken is left alone
            path.unlink(missing_ok=True)
        reason = str(exc) if isinstance(exc, Refused) else getattr(exc, "strerror", None) or \
            f"not readable ({type(exc).__name__})"     # no local path
        return {**evidence, "result": "refused", "reason": reason}
    except Exception as exc:  # noqa: BLE001 -- a parser's surprise is a refusal, never a stage
        for path in created:                    # only what this call made; a name already taken is left alone
            path.unlink(missing_ok=True)
        return {**evidence, "result": "refused", "reason": f"not readable ({type(exc).__name__})"}
    finally:
        os.close(fd)


if __name__ == "__main__":
    import sys
    print(json.dumps(stage(*sys.argv[1:4]), indent=1))
