import os
import stat
import struct
import re
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from mutagen import File as MutagenFile
from mutagen.mp4 import MP4Info

from library.models import Album, Artist, Category, Genre, Track
from library.services import audio_identity, media_publication, source_paths
from library.services.related_artists import resolve_fallback_metadata

_PROJECTED_SPOKEN = re.compile(r"spoken-[0-9a-f]{32}\.flac")
SUPPORTED_EXT = {".mp3", ".flac", ".wav", ".m4a", ".ogg", ".oga", ".aiff", ".aif", ".mp2", ".alac"}
# r0131: macOS archive/packaging metadata, never audio -- AppleDouble "._*"
# companions and the directories that carry them (zip "__MACOSX", netatalk
# ".AppleDouble"). Their names often end in a supported extension.
_PACKAGING_DIRS = {"__MACOSX", ".AppleDouble"}


def _packaging_artifact(relative_path):
    return (relative_path.name.startswith("._")
            or any(part in _PACKAGING_DIRS for part in relative_path.parts[:-1]))


def _content_witness(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


NOT_DECODABLE = "not decodable audio"
NOT_DECODED = "not decoded now"
#: How audio_identity begins a reason that says nothing about the file: a program is missing or took too long.
_NOT_THE_FILE = ("ffprobe unavailable", "ffmpeg unavailable", "ffprobe timed out", "decoding took longer", "the time allowed")


def read_decodable(path, found=None):
    """r0131: ``(tags, info, "")`` for a regular file whose audio decodes
    cleanly, or ``(None, None, reason)``. An extension or readable tags never
    establish that a file is audio; the strict decoder of
    library.services.audio_identity does (one probe and one full decode of
    the open file). The tags are read while the file stays the same: if it
    disappears, is replaced or changes during validation, it is refused.
    ``found``: a dict that is given the ``identity`` of the decoded audio."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError as exc:
        return None, None, f"cannot be opened ({exc.strerror})"
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            return None, None, "not a regular file"
        identity, problem = audio_identity.compute_fd_or_none(fd)
        if identity is None:
            return None, None, f"{NOT_DECODED if problem.startswith(_NOT_THE_FILE) else NOT_DECODABLE} ({problem})"
        if found is not None:
            found["identity"] = identity
        tags, info = parse_tags(path)
        after = os.fstat(fd)
        try:
            current = os.stat(path)
        except OSError:
            return None, None, "disappeared during validation"
    finally:
        os.close(fd)
    if (_content_witness(before) != _content_witness(after)
            or (current.st_dev, current.st_ino) != (after.st_dev, after.st_ino)):
        return None, None, "changed during validation"
    return tags, info, ""

# WAV files can carry metadata in either an ID3 chunk (which mutagen
# reads) OR a LIST INFO chunk (which mutagen does NOT), and some CD
# rippers / ffmpeg -metadata write only the LIST INFO form. Without
# this fallback, RIFF-only WAVs would land as "Unknown Artist" and
# the auto-transcode-to-FLAC step would then bake that name into the
# new file's tags, silently losing the operator's original metadata.
_RIFF_INFO_KEYS = {
    b"INAM": "title",
    b"IART": "artist",
    b"IPRD": "album",
    b"IGNR": "genre",
    b"ICRD": "year",
    b"ITRK": "track_number",
}


def _read_wav_riff_info_tags(path):
    """Read the RIFF LIST INFO chunk from a WAV file. Best-effort:
    swallows all errors and returns whatever it managed to parse.
    Never raises. Returns a `{title, artist, album, genre, year,
    track_number}` dict populated only with keys that were present
    and non-empty in the file."""
    tags = {}
    try:
        with open(path, "rb") as f:
            header = f.read(12)
            if (len(header) < 12
                    or header[:4] != b"RIFF"
                    or header[8:12] != b"WAVE"):
                return tags
            while True:
                chunk_hdr = f.read(8)
                if len(chunk_hdr) < 8:
                    break
                chunk_id = chunk_hdr[:4]
                chunk_size = struct.unpack("<I", chunk_hdr[4:8])[0]
                if chunk_id == b"LIST":
                    list_type = f.read(4)
                    if list_type == b"INFO":
                        end = f.tell() + chunk_size - 4
                        while f.tell() < end:
                            sub_hdr = f.read(8)
                            if len(sub_hdr) < 8:
                                break
                            sub_id = sub_hdr[:4]
                            sub_size = struct.unpack("<I", sub_hdr[4:8])[0]
                            value_bytes = f.read(sub_size)
                            # RIFF sub-chunks pad to even byte boundary.
                            if sub_size % 2:
                                f.read(1)
                            if sub_id in _RIFF_INFO_KEYS:
                                try:
                                    val = (value_bytes
                                           .rstrip(b"\x00")
                                           .decode("utf-8", errors="replace")
                                           .strip())
                                    if val:
                                        tags[_RIFF_INFO_KEYS[sub_id]] = val
                                except Exception:
                                    pass
                        continue
                    # Not an INFO LIST -- rewind the 4-byte type peek
                    # so the following seek skips the whole chunk.
                    f.seek(-4, 1)
                # Skip chunk data + pad byte if odd.
                f.seek(chunk_size + (chunk_size % 2), 1)
    except Exception:
        pass
    return tags


# MP4-family audio codecs whose container sample-size field is the real encoded precision. Anything else in an
# MP4 (AAC, AC-3, E-AC-3, MP3-in-MP4, a codec nobody has identified) stores a fixed or nominal number there that
# says nothing about the audio, so it is not recorded.
LOSSLESS_MP4_CODECS = frozenset({"alac"})


def encoded_bit_depth(info):
    """The precision the file's own stream is encoded at, or None where it has none.

    Mutagen reports it for the lossless formats (FLAC, WAV, AIFF, WavPack), and nothing for MP3, Ogg Vorbis or
    Opus. For MP4 it reports the container's sample-size field; that is a real precision only for a codec
    positively identified as lossless (ALAC). The test is for the codec being known to carry it, never for it
    being something other than AAC."""
    if isinstance(info, MP4Info) and getattr(info, "codec", None) not in LOSSLESS_MP4_CODECS:
        return None
    return getattr(info, "bits_per_sample", None) or None


def parse_tags(path):
    try:
        audio = MutagenFile(str(path), easy=False)
    except Exception as exc:
        print(f"  [WARN] Failed to open {path}: {exc}")
        return {}, {}

    if audio is None:
        return {}, {}

    tags = {}
    info = {}

    if getattr(audio, "info", None) is not None:
        try:
            info["duration_seconds"] = round(getattr(audio.info, "length", 0) or 0, 3)
        except Exception:
            info["duration_seconds"] = None
        info["sample_rate"] = getattr(audio.info, "sample_rate", None)
        info["channels"] = getattr(audio.info, "channels", None)
        info["bit_depth"] = encoded_bit_depth(audio.info)

    def first(tag_names):
        # mutagen's Vorbis __contains__ raises ValueError for non-Vorbis
        # keys (e.g. ID3 "TIT2" against a FLAC); guard so a single bad
        # key doesn't abort the whole tag lookup.
        for name in tag_names:
            try:
                if name not in audio:
                    continue
                value = audio.get(name)
            except Exception:
                continue
            if isinstance(value, list) and value:
                return str(value[0])
            if value is not None:
                return str(value)
        return None

    tags["title"] = first(["TIT2", "TITLE", "\xa9nam"])
    tags["artist"] = first(["TPE1", "ARTIST", "\xa9ART", "aART"])
    tags["album"] = first(["TALB", "ALBUM", "\xa9alb"])
    tags["album_artist"] = first(["TPE2", "ALBUMARTIST", "ALBUM ARTIST", "aART"])
    tags["genre"] = first(["TCON", "GENRE", "\xa9gen"])

    year_raw = first(["TDRC", "TYER", "YEAR", "\xa9day"])
    try:
        tags["year"] = int(str(year_raw)[:4]) if year_raw else None
    except Exception:
        tags["year"] = None

    def parse_num(value):
        if not value:
            return None
        try:
            return int(str(value).split("/")[0])
        except Exception:
            return None

    tags["track_number"] = parse_num(first(["TRCK", "TRACKNUMBER", "trkn"]))
    tags["disc_number"] = parse_num(first(["TPOS", "DISCNUMBER", "disk"]))
    # ISRC: TSRC in ID3v2, ISRC in Vorbis/FLAC. MP4 uses a freeform
    # atom (----:com.apple.iTunes:ISRC) with a different value shape --
    # not tried here; those tracks stay empty and can be backfilled via
    # `backfill_isrc` (mutagen direct) or Phase 5 MusicBrainz lookup.
    # Validated against ISO 3901: 2 alpha country + 3 alphanumeric
    # registrant + 7 digits. Non-conforming values (sloppy taggers,
    # garbage appended past a newline, wrapper-type stringifications)
    # fall through to empty rather than into the DB.
    import re as _re
    _isrc_raw = first(["TSRC", "ISRC"])
    if _isrc_raw:
        _isrc_norm = _re.sub(r"[\s\-]+", "", str(_isrc_raw)).upper()
        tags["isrc"] = _isrc_norm if _re.match(r"^[A-Z]{2}[A-Z0-9]{3}\d{7}$", _isrc_norm) else ""
    else:
        tags["isrc"] = ""

    # WAV RIFF-INFO fallback -- see _RIFF_INFO_KEYS comment.
    if str(path).lower().endswith(".wav") and any(
        tags.get(k) is None for k in ("title", "artist", "album", "genre", "year", "track_number")
    ):
        riff = _read_wav_riff_info_tags(path)
        for key in ("title", "artist", "album", "genre"):
            if tags.get(key) is None and key in riff:
                tags[key] = riff[key]
        if tags.get("year") is None and "year" in riff:
            try:
                tags["year"] = int(str(riff["year"])[:4])
            except Exception:
                pass
        if tags.get("track_number") is None and "track_number" in riff:
            tags["track_number"] = parse_num(riff["track_number"])

    return tags, info


class Command(BaseCommand):
    help = "Scan a directory tree for audio files and import them into the library."
    history = None                        # Media Upload History of this run; not for --dry-run
    analyzed = False                      # it had the analyzer's lock at least once
    refused = None                        # why it did not have it for the last file

    def add_arguments(self, parser):
        parser.add_argument(
            "path",
            nargs="?",
            default=None,
            help="Directory to scan. Defaults to LIBRARY_ROOT from settings.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be created/updated without writing to the DB.",
        )
        parser.add_argument(
            "--category",
            help="Assign every imported file to this existing Category code.",
        )

    def handle(self, *args, **options):
        scan_path = options["path"] or getattr(settings, "LIBRARY_ROOT", None)
        if not scan_path:
            self.stderr.write("No path given and LIBRARY_ROOT is not set in settings.")
            return

        root = Path(scan_path)
        if not root.is_dir():
            self.stderr.write(f"Not a directory: {root}")
            return
        # Under any name: the walk below only skips the staging folder it meets on its way down.
        if media_publication.private(root):
            raise CommandError(f"{root} holds deliveries that are still being validated; it is never imported.")

        category_override = None
        category_code = options["category"]
        if category_code is not None:
            try:
                category_override = Category.objects.get(code=category_code)
            except Category.DoesNotExist as exc:
                raise CommandError(
                    f"No Category exists with code '{category_code}'."
                ) from exc

        dry_run = options["dry_run"]
        if dry_run:
            self.stdout.write("DRY RUN — no changes will be written.\n")

        inserted = 0
        updated = 0
        skipped = 0
        total = 0

        self.stdout.write(f"Scanning: {root}\n")
        if not dry_run:
            # Imported here: other ingest tools import parse_tags from this module.
            from library.services import upload_history
            self.history = upload_history.CommandImport()

        for dirpath, dirnames, filenames in os.walk(root):
            # Deliveries still being validated, never Library files (library.services.media_publication).
            dirnames[:] = [name for name in dirnames if name != media_publication.CONTROL_DIRNAME]
            for name in filenames:
                filepath = Path(dirpath) / name
                ext = filepath.suffix.lower()
                total += 1

                if ext not in SUPPORTED_EXT or _PROJECTED_SPOKEN.fullmatch(name):
                    # spoken-<uuid>.flac is a spoken projection's file: its
                    # Track is the projection's (spoken.delivery), never an import.
                    skipped += 1
                    continue

                if _packaging_artifact(filepath.relative_to(root)):
                    self.stderr.write(f"  [WARN] Skipping {filepath}: macOS archive metadata, not audio")
                    skipped += 1
                    continue

                try:
                    ok, status = self._process_file(
                        filepath, root, dry_run, category_override
                    )
                except Exception as exc:
                    self.stderr.write(f"  [ERROR] {filepath}: {exc}")
                    skipped += 1
                    continue

                if ok:
                    if status == "inserted":
                        inserted += 1
                    elif status == "updated":
                        updated += 1
                else:
                    skipped += 1

                processed = inserted + updated + skipped
                if processed % 50 == 0:
                    self.stdout.write(
                        f"  ... total={total} inserted={inserted} "
                        f"updated={updated} skipped={skipped}"
                    )

        if self.history:
            self.history.finish()
        if not dry_run and (inserted or self.analyzed):
            # Also for requests of others that arrived while this command had the analyzer's lock.
            from library.services import analysis_jobs
            analysis_jobs.wake()
        self.stdout.write(
            f"\nDone. Files seen: {total}, "
            f"inserted: {inserted}, updated: {updated}, skipped: {skipped}"
        )

    def _process_file(self, filepath, root, dry_run, category_override=None):
        """The analysis of one file is the analyzer's work, done here: one file at a time, so that neither an update nor the
        background analyzer waits for the whole run. Without its lock the file is only validated and registered, as strictly,
        and the background analyzer does the rest."""
        from library.services import analyzer_admission, media_import
        if dry_run or not media_import.applies(filepath):
            return self._import_file(filepath, root, dry_run, category_override, analyze=False)
        try:
            with analyzer_admission.admitted(patience=0 if self.refused else None):
                self.analyzed, self.refused = True, None
                return self._import_file(filepath, root, dry_run, category_override, analyze=True)
        except analyzer_admission.NotAdmitted as exc:
            if self.refused != str(exc):
                self.stderr.write(f"  [WARN] {exc} Files are validated and registered meanwhile; the background analyzer "
                                  "analyzes them later.")
            self.refused = str(exc)
        return self._import_file(filepath, root, dry_run, category_override, analyze=False)

    def _to_be_deleted(self, filepath) -> bool:
        from library.services import track_deletion
        note = track_deletion.left_behind(filepath)
        if note is None:
            return False
        self.stderr.write(f"  [WARN] Skipping {filepath}: it was to be deleted with Track {note.deleted_track_id}, by "
                          f"{note.requested_by_name or 'a program'}. Library Reconciliation lists it; keep it there to import it."
                          if note.deleted_track_id else
                          f"  [WARN] Skipping {filepath}: it is to be deleted. Library Reconciliation lists it.")
        return True

    def _import_file(self, filepath, root, dry_run, category_override, *, analyze):
        # The same eligibility for --dry-run and a real import, before any
        # database write: an invalid file never creates or updates a Track
        # (an existing Track keeps its metadata, relationships and readiness).
        fenced = media_publication.blocked(filepath)
        if fenced:
            self.stderr.write(f"  [WARN] Skipping {filepath}: {fenced}")
            return False, "skipped"
        # Imported here: other ingest tools import parse_tags from this module.
        from library.services import media_analysis, media_import
        track = Track.objects.select_related("analysis_job").filter(filepath=str(filepath)).first()
        if track is None and self._to_be_deleted(filepath):
            return False, "skipped"
        # One decode for validation and analysis, or none if this very file has been analyzed.
        reading = (media_import.read if analyze else media_import.read_only)(filepath, track)
        read, tags, info, problem = reading.source, reading.tags, reading.info, reading.problem
        if problem:
            existing = track.pk if track else None
            self.stderr.write(
                f"  [WARN] Skipping {filepath}: {problem}"
                + ("; the existing Track is left unchanged" if existing else "")
            )
            if existing and not dry_run and problem.startswith((NOT_DECODABLE, NOT_DECODED)):
                # The file behind the Track is not the one it was made from, and nobody else would notice.
                from library.services import integrity_checks
                integrity_checks.request_after_refusal(existing, read, problem=problem if problem.startswith(NOT_DECODABLE) else "")
                self.stderr.write(f"         Track {existing}: the result of an integrity check will be in Library "
                                  f"Reconciliation, Media review")
            if self.history and not existing:
                self.history.rejected(filepath, problem)
            return False, "skipped"

        def clean(val):
            return val.replace("\x00", "").strip() if val else val

        # filepath.stem here is the file's real on-disk name (this
        # command imports an existing directory tree, no upload-time
        # sanitization step), but it can still be underscore-laden if
        # that's simply how the file arrived on disk -- humanize it
        # before using it as fallback metadata, same as every other
        # ingest path.
        title, artist_name = resolve_fallback_metadata(
            filepath.stem, clean(tags.get("title")), clean(tags.get("artist")),
        )
        album_title = clean(tags.get("album")) or ""
        album_artist_name = clean(tags.get("album_artist")) or ""
        genre_name = clean(tags.get("genre")) or ""
        fmt = filepath.suffix.lstrip(".").lower()

        category_obj = category_override
        if category_obj is None:
            rel = filepath.relative_to(root)
            parts = rel.parts
            category_name = parts[0] if len(parts) > 1 else ""
        else:
            category_name = ""

        if dry_run:
            existing = Track.objects.filter(filepath=str(filepath)).exists()
            status = "updated" if existing else "inserted"
            self.stdout.write(f"  [{status}] {filepath}")
            return True, status

        artist_obj, _ = Artist.get_or_create_ci(artist_name)

        album_obj = None
        if album_title:
            album_obj, _ = Album.objects.get_or_create(
                title=album_title,
                album_artist=album_artist_name,
                defaults={"year": tags.get("year")},
            )

        genre_obj = None
        if genre_name:
            genre_obj, _ = Genre.objects.get_or_create(name=genre_name)

        if category_obj is None and category_name:
            category_obj = Category.objects.filter(code=category_name).first()
            if category_obj is None:
                # Category.kind is a required FK (CategoryKind) that can't
                # be inferred from a folder name alone -- silently
                # get_or_create()-ing one here used to hit an IntegrityError
                # on the very first file, aborting the whole run. Skip just
                # this file/folder and keep going; `check_categories` finds
                # folders like this proactively instead of failing mid-import.
                self.stderr.write(
                    f"  [WARN] Skipping {filepath}: no Category exists for "
                    f"folder '{category_name}'. Create it in admin (with a "
                    f"kind) first, or run `check_categories` to see all "
                    f"folders missing a matching category."
                )
                if self.history and not Track.objects.filter(filepath=str(filepath)).exists():
                    self.history.rejected(filepath, f"No Category exists for folder '{category_name}'.")
                return False, "skipped"

        defaults = {
            "filename": clean(filepath.name),
            "format": fmt,
            "title": clean(title),
            "artist": artist_obj,
            "album": album_obj,
            "genre": genre_obj,
            "year": tags.get("year"),
            "track_number": tags.get("track_number"),
            "disc_number": tags.get("disc_number"),
            "duration_seconds": info.get("duration_seconds"),
            "sample_rate": info.get("sample_rate"),
            "channels": info.get("channels"),
            "bit_depth": info.get("bit_depth"),
            "category": category_obj,
        }
        # Only overwrite isrc if the file actually carries one -- a
        # re-import of a file whose ISRC tag has been stripped must
        # NOT wipe a MusicBrainz backfill or a manual admin entry
        # already sitting in the DB.
        if tags.get("isrc"):
            defaults["isrc"] = tags["isrc"]

        how = problem = ""
        with media_analysis.publishing() as held:
            # The path lock orders this with a recurring delivery of the same file (PathFenced while one is
            # unsettled); a file replaced since its tags were read keeps the Track that delivery wrote.
            source_paths.acquire(filepath, transaction.get_connection().alias,
                                 timeout_ms=source_paths.REGISTRATION_LOCK_TIMEOUT_MS)
            now = audio_identity.stat_source(filepath)
            if read is not None and not audio_identity.same_witness(read, now):
                self.stderr.write(f"  [WARN] Skipping {filepath}: it changed while it was read; import it again")
                return False, "skipped"
            track = Track.objects.select_for_update(of=("self",)).filter(filepath=str(filepath)).first()
            if track is None and self._to_be_deleted(filepath):
                return False, "skipped"                  # its Track was deleted while the file was read
            how = media_import.relation(track, reading)
            if track and track.next_start_seconds is not None:
                if reading.measured or how != media_import.REPLACED:
                    # Measured by the analysis; what a file's header says about its length is often only an estimate.
                    defaults.pop("duration_seconds")
            _obj, created = Track.objects.update_or_create(
                filepath=str(filepath),
                defaults=defaults,
            )
            if how and reading.measured:
                problem = media_import.analyze(_obj.pk, reading, how, held)
            elif track:
                media_import.defer(_obj, how)
            media_import.review(track, reading, how, analyzed=bool(reading.measured) and not problem)

        if created and self.history:
            self.history.imported(filepath, _obj)
            if reading.measured:
                media_import.settle(_obj.pk)
        for said in filter(None, (problem, media_import.SAID.get(how) if track else "")):
            self.stderr.write(f"  [WARN] {filepath}: Track {_obj.pk}: {said}")
        return True, "inserted" if created else "updated"
