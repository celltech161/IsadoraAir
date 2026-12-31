"""Make Tracks of files that Library Reconciliation found registered to nobody (docs/LIBRARY_RECONCILIATION.md).

The file stays where it is, as it is: nothing is copied, moved, renamed or retagged. ``preview`` reads the tags of the selected files and
returns what would be recorded, with a signed token for exactly these files as the scan saw them (this operator, one hour).
``apply`` checks everything again for each file under the path's registration lock and makes the Track, as a browser upload does: not ready
for air, listed in Media Upload History, and analyzed once by the background analyzer, whose findings reach Media Review. No audio is decoded in
a web request. Each file succeeds or fails by itself."""
from __future__ import annotations

import os
import stat
import time
from pathlib import Path

from django.core import signing
from django.db import DatabaseError, transaction
from django.urls import reverse

from library.models import Album, Artist, Category, DeletedTrackFile, Genre, Track, UploadItem, UploadSession
from library.services import audio_identity, library_audit, library_reconciliation as reconciliation, media_publication, source_paths

TOKEN_SALT = "library.reconciliation.register.v1"
TOKEN_MAX_AGE_SECONDS = 60 * 60
MAX_SELECTIONS = 50
TEXTS = ("title", "artist", "album", "genre")


class Refused(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def outstanding(findings) -> list:
    """Without the unregistered files that have a Track by now, or were deleted here, so that neither needs a new scan."""
    paths = [f["file"]["path"] for f in findings if f["type"] == "unregistered" and f.get("file")]
    taken = set()
    for start in range(0, len(paths), 5000):
        taken.update(Track.objects.filter(filepath__in=paths[start:start + 5000]).values_list("filepath", flat=True))
        taken.update(path for path in DeletedTrackFile.objects.filter(
            filepath__in=paths[start:start + 5000], outcome__in=("removed", "missing")).values_list("filepath", flat=True)
            if not os.path.lexists(path))
    return [f for f in findings if not (f["type"] == "unregistered" and f.get("file") and f["file"]["path"] in taken)] if taken else findings


def _root() -> str:
    root = os.path.realpath(reconciliation.library_root())
    if not os.path.isdir(root):
        raise Refused("The Library storage is unavailable.", 503)
    return root


def _check(path, witness, root, path_owner) -> None:
    """Whether this may become a Track now. Status only."""
    from library.management.commands.import_songs import SUPPORTED_EXT
    if os.path.realpath(path) != path or not path.startswith(root + os.sep):
        raise Refused("The file is not at a plain path inside the Library.")
    if Path(path).suffix.lower() not in SUPPORTED_EXT:
        raise Refused("This file type is not imported.")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise Refused("The file is no longer there.") from None
    except OSError as exc:
        raise Refused(f"The file cannot be checked ({exc.strerror}).") from None
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        raise Refused("This is not a file with contents.")
    if reconciliation.stat_witness(info) != witness:
        raise Refused("The file changed since the scan. Run Reconciliation again.")
    if time.time_ns() - max(info.st_mtime_ns, info.st_ctime_ns) < reconciliation.FRESH_SECONDS * 1_000_000_000:
        raise Refused("The file changed within the last minute and may still be arriving.")
    known = Track.objects.filter(filepath=path).values_list("pk", flat=True).first()
    if known:
        raise Refused(f"The file is registered already, as Track #{known}.")
    if media_publication.private(path):
        raise Refused("The file belongs to a delivery that is still being checked.")
    if fenced := media_publication.blocked(path):
        raise Refused(fenced)
    if owner := path_owner(path, os.path.relpath(path, root), path):
        raise Refused(f"The file is managed by another part of the system ({owner}).")


def _described(path, root) -> dict:
    """What the tags, the name and the folder say."""
    from library.management.commands.analyze_tracks import TRANSCODE_TO_FLAC_EXTS
    from library.management.commands.import_songs import parse_tags
    from library.services.related_artists import resolve_fallback_metadata

    tags, info = parse_tags(path)

    def clean(value):
        return (value or "").replace("\x00", "").strip()
    title, artist = resolve_fallback_metadata(Path(path).stem, clean(tags.get("title")), clean(tags.get("artist")))
    folder = Path(path).relative_to(root).parts
    category = Category.objects.filter(code=folder[0]).first() if len(folder) > 1 else None
    notes = []
    if Path(path).suffix.lower() in TRANSCODE_TO_FLAC_EXTS:
        notes.append("Its analysis converts this file to FLAC, as for every imported WAV or AIFF. The original is removed once the FLAC is proven to hold "
                     "the same audio and has been analyzed.")
    if category is None:
        notes.append("Its folder is no Category. Choose one.")
    return {"rel": str(Path(path).relative_to(root)), "format": Path(path).suffix.lower().lstrip("."), "notes": notes,
            "title": title or "", "artist": artist or "", "album": clean(tags.get("album")), "genre": clean(tags.get("genre")),
            "year": tags.get("year"), "category": category.pk if category else None,
            "duration": info.get("duration_seconds"), "sample_rate": info.get("sample_rate"), "channels": info.get("channels"),
            "bit_depth": info.get("bit_depth"), "_tags": tags}


def preview(report, finding_ids, *, user) -> dict:
    ids = list(dict.fromkeys(finding_ids)) if isinstance(finding_ids, list) and all(isinstance(i, str) for i in finding_ids) else []
    if not ids:
        raise Refused("Select at least one file.", 400)
    if len(ids) > MAX_SELECTIONS:
        raise Refused(f"At most {MAX_SELECTIONS} files at a time.", 400)
    found = {f["id"]: f for f in report["findings"] if f["type"] == "unregistered"}
    if unknown := [i for i in ids if i not in found]:
        raise Refused(f"{len(unknown)} of the selected files are not in this scan's list of unregistered files.", 400)
    root, (path_owner, _), files, signed = _root(), reconciliation._protection_predicates(), [], []
    for finding_id in ids:
        file = found[finding_id]["file"]
        row = {"finding": finding_id, "rel": file["rel"], "size": file["size"]}
        try:
            if not file.get("witness"):
                raise Refused("This scan is from an earlier release. Run Reconciliation again.")
            _check(file["path"], file["witness"], root, path_owner)
            row.update({k: v for k, v in _described(file["path"], root).items() if not k.startswith("_")})
            if found[finding_id].get("relink_candidate"):
                row["notes"].append("This looks like the moved file of a Track whose file is missing. Relink that Track instead, "
                                    "unless you want a second one.")
            signed.append([finding_id, file["path"], file["witness"]])
        except Refused as exc:
            row["error"] = str(exc)
        files.append(row)
    return {"files": files, "max": MAX_SELECTIONS, "token": signing.dumps(
        {"u": user.pk, "scan": report["scan_id"], "files": signed}, salt=TOKEN_SALT, compress=True) if signed else None}


def _wanted(given) -> dict:
    """The operator's version of one file's details."""
    given = given if isinstance(given, dict) else {}
    out = {}
    for name in TEXTS:
        value = given.get(name, "")
        if not isinstance(value, str) or "\x00" in value:
            raise Refused(f"The {name} is not valid.", 400)
        out[name] = " ".join(value.split())
    for name, model, field in (("title", Track, "title"), ("artist", Artist, "name"), ("album", Album, "title"), ("genre", Genre, "name")):
        limit = model._meta.get_field(field).max_length
        if limit and len(out[name]) > limit:
            raise Refused(f"The {name} is longer than {limit} characters.", 400)
    if not out["title"] or not out["artist"]:
        raise Refused("A title and an artist are required.", 400)
    year = given.get("year")
    if year in ("", None):
        out["year"] = None
    elif isinstance(year, (str, int)) and not isinstance(year, bool) and str(year).isascii() and str(year).isdigit() \
            and 0 < int(year) < 10000:
        out["year"] = int(year)
    else:
        raise Refused("The year is not valid.", 400)
    category = given.get("category")
    out["category"] = Category.objects.filter(pk=category).first() if isinstance(category, int) and not isinstance(category, bool) else None
    if out["category"] is None:
        raise Refused("Choose a Category.", 400)
    return out


def _register(path, witness, wanted, item, *, root, path_owner, user) -> Track:
    """One file: the Track and its entry in the history, together or not at all."""
    from library.services import upload_history
    with transaction.atomic():
        source_paths.acquire(path, transaction.get_connection().alias, timeout_ms=source_paths.REGISTRATION_LOCK_TIMEOUT_MS)
        _check(path, witness, root, path_owner)
        facts = _described(path, root)
        tags = facts["_tags"]
        artist, _ = Artist.get_or_create_ci(wanted["artist"])
        album = genre = None
        if wanted["album"]:
            same = wanted["album"] == facts["album"]
            album, _ = Album.objects.get_or_create(
                title=wanted["album"], album_artist=(tags.get("album_artist") or "").replace("\x00", "").strip() if same else "",
                defaults={"year": wanted["year"]})
        if wanted["genre"]:
            genre, _ = Genre.objects.get_or_create(name=wanted["genre"])
        track = Track.objects.create(
            filepath=path, filename=os.path.basename(path), format=facts["format"], title=wanted["title"], artist=artist, album=album,
            genre=genre, year=wanted["year"], track_number=tags.get("track_number"), disc_number=tags.get("disc_number"),
            isrc=tags.get("isrc") or "", duration_seconds=facts["duration"], sample_rate=facts["sample_rate"], channels=facts["channels"],
            bit_depth=facts["bit_depth"], category=wanted["category"], uploaded_by=user, ready2air=False)
        if reconciliation.stat_witness(os.lstat(path)) != witness:
            raise Refused("The file changed while it was registered. Run Reconciliation again.")
        upload_history.imported(item, track, size=witness[2])
        return track


def apply(token, values, *, user) -> dict:
    """``values``: ``{finding: {title, artist, album, genre, year, category}}`` for the files to register."""
    from library.services import analysis_jobs, upload_history
    try:
        plan = signing.loads(token, salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE_SECONDS)
    except signing.SignatureExpired:
        raise Refused("This preview is more than an hour old. Open it again.") from None
    except (signing.BadSignature, TypeError, AttributeError):
        raise Refused("This request does not belong to a preview.", 400) from None
    if plan["u"] != user.pk:
        raise Refused("This preview belongs to someone else.", 403)
    if not isinstance(values, dict) or not values or set(values) - {finding for finding, *_ in plan["files"]}:
        raise Refused("Choose files of this preview.", 400)
    report = reconciliation.load_report()
    if report is None or report["scan_id"] != plan["scan"]:
        raise Refused("A newer scan replaced the one this preview was made from. Open it again.")
    root, (path_owner, _) = _root(), reconciliation._protection_predicates()
    chosen = [row for row in plan["files"] if row[0] in values]
    session = upload_history.register(user, [(os.path.basename(path), witness[2]) for _, path, witness in chosen],
                                      source=UploadSession.Source.REGISTER)
    results, items = [], {item.position: item for item in session.items.all()}
    for number, (finding, path, witness) in enumerate(chosen):
        row = {"finding": finding, "rel": os.path.relpath(path, root)}
        try:
            track = _register(path, witness, _wanted(values[finding]), items[number], root=root, path_owner=path_owner, user=user)
            row.update(track_id=track.pk, title=track.title)
        except Refused as exc:
            row["error"] = str(exc)
        except (OSError, DatabaseError) as exc:
            row["error"] = str(exc) if isinstance(exc, source_paths.PathFenced) else \
                f"It could not be registered now ({type(exc).__name__}). Try again."
        if "error" in row:
            upload_history.not_imported(UploadItem.objects.get(pk=items[number].pk), UploadItem.Result.REJECTED, row["error"])
        results.append(row)
    upload_history.settle(session)
    made = [row for row in results if "track_id" in row]
    if made:
        analysis_jobs.wake()
    library_audit.record(
        "reconciliation.register", user=user, outcome="applied" if made else "refused", level="info" if len(made) == len(results) else "warning",
        title=f"{len(made)} of {len(results)} unregistered file(s) became Tracks",
        detail={"scan_id": plan["scan"], "session": session.pk, "tracks": [row["track_id"] for row in made],
                "refused": [{"file": row["rel"], "reason": row["error"]} for row in results if "error" in row][:20]})
    return {"results": results, "registered": len(made), "history": f"{reverse('library:upload-history')}?session={session.key}"}
