from pathlib import Path

from django.core.management.base import BaseCommand
from django.db import transaction

from library.models import Artist, Track
from library.services import analyzer_admission, flac_conversion, media_publication
# parse_artist_title used to be defined here; it's now the single
# shared implementation in related_artists.py (also used by the
# upload/import fallback-metadata path) -- re-imported under the same
# name so the rest of this file, and anything else that referenced
# fix_unknown_artists.parse_artist_title, is unaffected.
from library.services.related_artists import humanize_filename_stem, parse_artist_title

# Formats we can tag directly with mutagen.
TAGGABLE_EXTS = {'.flac', '.mp3', '.m4a', '.ogg', '.oga'}
# Formats without native tag support -- transcode to FLAC first.
TRANSCODE_EXTS = {'.wav', '.aif', '.aiff'}


def write_tags(path, artist, title):
    """Write artist + title tags on a directly-taggable audio file
    (formats listed in TAGGABLE_EXTS). Raises on unsupported extension
    or on mutagen write failure -- caller catches."""
    from mutagen.easyid3 import EasyID3
    from mutagen.flac import FLAC
    from mutagen.id3 import ID3NoHeaderError
    from mutagen.mp4 import MP4
    from mutagen.oggvorbis import OggVorbis

    ext = Path(path).suffix.lower()
    if ext == '.flac':
        audio = FLAC(path)
        audio['artist'] = artist
        audio['title'] = title
        audio.save()
    elif ext == '.mp3':
        try:
            audio = EasyID3(path)
        except ID3NoHeaderError:
            audio = EasyID3()
        audio['artist'] = artist
        audio['title'] = title
        audio.save(path)
    elif ext == '.m4a':
        audio = MP4(path)
        audio['\xa9ART'] = [artist]
        audio['\xa9nam'] = [title]
        audio.save()
    elif ext in ('.ogg', '.oga'):
        audio = OggVorbis(path)
        audio['artist'] = artist
        audio['title'] = title
        audio.save()
    else:
        raise ValueError(f"Unsupported taggable format: {ext}")


class Command(BaseCommand):
    help = (
        "Fix tracks with 'Unknown Artist' by parsing 'Artist - Title' from "
        "the DB title field, writing the split back to file metadata tags, "
        "and updating the Track row. WAV/AIF files can't carry tags -- "
        "for those, convert to FLAC, prove that the audio is identical, "
        "add an analyzed new Track with the original's readiness, and "
        "mark the original WAV Track ready2air=False. Its file and row "
        "stay until an operator removes them. Default is dry-run -- pass "
        "--apply to actually write."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true",
            help="Actually make changes. Without this flag the command "
                 "dry-runs and only prints what it would do.")
        parser.add_argument(
            "--limit", type=int, default=None,
            help="Only process the first N candidate tracks. Useful for "
                 "iterative dry-run tuning.")
        parser.add_argument(
            "--only-format", type=str, default=None,
            help="Only process tracks with this extension "
                 "(e.g. 'wav', 'flac').")

    def handle(self, *args, **options):
        apply = options["apply"]
        limit = options["limit"]
        only_fmt = (options["only_format"] or "").lstrip(".").lower() or None
        mode = "APPLY" if apply else "DRY RUN (pass --apply to write)"
        self.stdout.write(f"Mode: {mode}")
        if only_fmt:
            self.stdout.write(f"Filter: only .{only_fmt} files")

        qs = (Track.objects
                   .filter(artist__name="Unknown Artist")
                   .select_related("artist", "category", "album", "genre")
                   .order_by("id"))
        total = qs.count()
        self.stdout.write(f"Unknown Artist tracks in DB: {total}\n")

        counts = {
            "skipped_nomatch": 0, "skipped_ext": 0, "skipped_missing": 0,
            "skipped_target_exists": 0, "would_tag": 0, "would_transcode": 0,
            "tagged": 0, "transcoded": 0, "errors": 0,
        }

        processed = 0
        for track in qs.iterator():
            # Humanize before parsing so a legacy underscore-laden
            # fallback title (from before the upload/import paths
            # derived fallback metadata from the ORIGINAL filename --
            # e.g. "Pink_Floyd_-_Time", saved back when the sanitized
            # on-disk stem was used instead) is interpreted the same
            # way a normal "Pink Floyd - Time" title would be. A
            # no-underscore title passes through unchanged.
            artist_name, new_title = parse_artist_title(humanize_filename_stem(track.title))
            if not artist_name:
                counts["skipped_nomatch"] += 1
                continue

            path = Path(track.filepath)
            ext = path.suffix.lower()
            if only_fmt and ext.lstrip(".") != only_fmt:
                continue
            if ext not in TAGGABLE_EXTS and ext not in TRANSCODE_EXTS:
                self.stdout.write(
                    f"  [ext-skip] {track.id} unsupported {ext}: "
                    f"{track.filename}"
                )
                counts["skipped_ext"] += 1
                continue
            if not path.is_file():
                self.stdout.write(
                    f"  [missing] {track.id} file gone: {track.filepath}"
                )
                counts["skipped_missing"] += 1
                continue

            if ext in TAGGABLE_EXTS:
                self.stdout.write(
                    f"  [tag] {track.id} {ext} {track.title!r} "
                    f"-> artist={artist_name!r}, title={new_title!r}"
                )
                if not apply:
                    counts["would_tag"] += 1
                else:
                    try:
                        with media_publication.editing(path):
                            write_tags(str(path), artist_name, new_title)
                        with transaction.atomic():
                            artist_obj, _ = Artist.get_or_create_ci(artist_name)
                            Track.objects.filter(id=track.id).update(
                                artist=artist_obj, title=new_title,
                            )
                        counts["tagged"] += 1
                    except Exception as exc:
                        self.stdout.write(f"    [error] {exc}")
                        counts["errors"] += 1
            else:
                # Transcode path (WAV / AIF).
                flac_target = path.with_suffix(".flac")
                if flac_target.exists():
                    self.stdout.write(
                        f"  [skip] {track.id} target FLAC already exists: "
                        f"{flac_target.name}"
                    )
                    counts["skipped_target_exists"] += 1
                    continue
                self.stdout.write(
                    f"  [transcode+tag] {track.id} {ext} {track.title!r} "
                    f"-> {flac_target.name} artist={artist_name!r}, "
                    f"title={new_title!r}"
                )
                if not apply:
                    counts["would_transcode"] += 1
                else:
                    try:
                        # The analyzer's work, one file at a time, so that an update never waits for the whole run.
                        with analyzer_admission.admitted():
                            new = flac_conversion.convert(track, artist_name, new_title)
                        self.stdout.write(f"    new Track {new.pk}, {'ready to air' if new.ready2air else 'not ready to air'}; "
                                          f"the original stays, not ready to air")
                        counts["transcoded"] += 1
                    except analyzer_admission.NotAdmitted as exc:
                        self.stdout.write(f"    [error] not converted: {exc} Run the command again later.")
                        counts["errors"] += 1
                    except Exception as exc:
                        self.stdout.write(f"    [error] {exc}")
                        counts["errors"] += 1

            processed += 1
            if limit and processed >= limit:
                self.stdout.write(f"\nHit --limit={limit}, stopping.")
                break

        self.stdout.write("")
        self.stdout.write("=== Summary ===")
        if apply:
            from library.services import analysis_jobs
            analysis_jobs.wake()
            self.stdout.write(f"Tagged in place:      {counts['tagged']}")
            self.stdout.write(f"Transcoded to FLAC:   {counts['transcoded']}")
        else:
            self.stdout.write(f"Would tag in place:   {counts['would_tag']}")
            self.stdout.write(f"Would transcode:      {counts['would_transcode']}")
        self.stdout.write(f"Skipped (no match):   {counts['skipped_nomatch']}")
        self.stdout.write(f"Skipped (unsup ext):  {counts['skipped_ext']}")
        self.stdout.write(f"Skipped (missing):    {counts['skipped_missing']}")
        self.stdout.write(f"Skipped (target ok):  {counts['skipped_target_exists']}")
        if counts["errors"]:
            self.stdout.write(self.style.ERROR(f"Errors:               {counts['errors']}"))
