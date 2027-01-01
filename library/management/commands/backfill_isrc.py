"""Take the ISRC that a Track's own file carries into the Library, for Tracks that have none (docs/ISRC.md).

    manage.py backfill_isrc                          preview: read tags, change nothing
    manage.py backfill_isrc --apply                  the same, and fill the Tracks that have no ISRC
        [--limit N] [--after-track ID]               at most N Tracks (500; 0: all), continuing after this Track
        [--missing-only]                             only Tracks without an ISRC; without it, disagreements are found as well
        [--list N] [--pause SECONDS] [--json]

Only tags are read: ID3 TSRC, Vorbis ISRC, and for MP4 the ISRC atom or an Apple "xid" that names an ISRC. No audio is decoded, no
media file is written, and nothing else about a Track changes. A Track that has an ISRC keeps it: where the file says another one,
both are listed and a person decides. Repeating the command is harmless.

The command lowers its own CPU and disk priority and rests between files. Plays that are already logged keep what was known when
they aired; the codes count for the plays after this."""
import json
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError, router, transaction

from library.management.commands.check_media_integrity import lower_priority
from library.models import Track
from library.services import audio_identity, isrc, library_audit, media_publication, source_paths

DEFAULT_LIMIT = 500
#: outcome -> what the summary says
OUTCOMES = {
    "fillable": "have no ISRC and could take the file's",
    "filled": "took the file's ISRC",
    "matching": "have the same ISRC as their file",
    "conflict": "have another ISRC than their file (kept)",
    "only_in_library": "have an ISRC, their file has none",
    "none": "have none, and their file neither",
    "invalid": "carry something that is not a valid ISRC",
    "ambiguous": "carry several different ISRCs",
    "missing": "have no file",
    "unreadable": "have a file whose tags cannot be read",
    "unsupported": "have a file of a kind that is not read here",
    "changed": "changed while they were read, or are being delivered; run the command again",
}
LISTED = ("fillable", "filled", "conflict", "invalid", "ambiguous", "changed")


class Command(BaseCommand):
    help = "Show, and with --apply fill in, ISRCs that the files of Tracks carry in their tags."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Fill the Tracks that have no ISRC. Without it nothing changes.")
        parser.add_argument("--dry-run", action="store_true", help="What happens without --apply anyway.")
        parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help=f"At most this many Tracks ({DEFAULT_LIMIT}; 0: all).")
        parser.add_argument("--after-track", type=int, default=0, help="Continue after this Track id.")
        parser.add_argument("--missing-only", action="store_true", help="Only Tracks without an ISRC.")
        parser.add_argument("--list", type=int, default=50, help="Name at most this many Tracks (0: all).")
        parser.add_argument("--pause", type=float, default=0.02, help="Seconds of rest between files.")
        parser.add_argument("--json", action="store_true", help="One JSON object per line.")

    def handle(self, *args, **options):
        if options["apply"] and options["dry_run"]:
            raise CommandError("--apply and --dry-run exclude each other")
        if min(options["limit"], options["after_track"], options["list"], options["pause"]) < 0:
            raise CommandError("the numbers must not be negative")
        lower_priority()
        tracks = Track.objects.filter(pk__gt=options["after_track"]).order_by("pk")
        if options["missing_only"]:
            tracks = tracks.filter(isrc="")
        ids = list(tracks.values_list("pk", flat=True)[:options["limit"] or None])
        counts, listed, began = dict.fromkeys(OUTCOMES, 0), 0, time.monotonic()
        for position, pk in enumerate(ids):
            if position:
                time.sleep(options["pause"])
            track = Track.objects.select_related("artist").only("pk", "title", "filepath", "isrc", "artist__name").filter(pk=pk).first()
            if track is None:
                continue                                     # deleted meanwhile
            outcome, found = self._examine(track, options["apply"])
            counts[outcome] += 1
            if outcome in LISTED and (not options["list"] or listed < options["list"]):
                listed += 1
                self._say(track, outcome, found, options["json"])
        examined = sum(counts.values())
        following = ids[-1] if ids and Track.objects.filter(pk__gt=ids[-1]).exists() else None
        if options["apply"] and counts["filled"]:
            library_audit.record("backfill_isrc", user=None, outcome="applied", title=f"ISRCs filled in for {counts['filled']} Track(s)",
                                 detail={"examined": examined, "counts": counts})
        if options["json"]:
            self.stdout.write(json.dumps({"summary": {"examined": examined, "applied": options["apply"], **counts,
                                                      "after_track": following, "seconds": round(time.monotonic() - began, 1)}}))
            return
        named = sum(counts[name] for name in LISTED)
        if named > listed:
            self.stdout.write(f"  ... and {named - listed} more (--list 0 names all)")
        self.stdout.write(f"{examined} Track(s) examined in {time.monotonic() - began:.0f} s:")
        for name, about in OUTCOMES.items():
            if counts[name]:
                self.stdout.write(f"  {counts[name]:6} {about}")
        if following:
            self.stdout.write(f"More Tracks follow: --after-track {following}")
        if counts["fillable"]:
            self.stdout.write("Nothing was changed. --apply fills in the ISRCs of the Tracks that have none.")

    def _say(self, track, outcome, found, as_json):
        if as_json:
            self.stdout.write(json.dumps({"track": track.pk, "outcome": outcome, "library": track.isrc, "file": found.code or list(found.seen)}))
        else:
            self.stdout.write(f"  {outcome:10} Track {track.pk} ({track.artist.name} - {track.title}): "
                              f"file {found.code or ' / '.join(map(repr, found.seen)) or '-'}"
                              + (f", Library {track.isrc}" if track.isrc else ""))

    def _examine(self, track, apply):
        witness = audio_identity.stat_source(track.filepath)
        if witness is None:
            return "missing", isrc.Found(isrc.NONE)
        found = isrc.read(track.filepath)
        if not audio_identity.same_witness(witness, audio_identity.stat_source(track.filepath)):
            return "changed", found
        if found.status != isrc.VALID:
            return ("only_in_library" if track.isrc else "none") if found.status == isrc.NONE else found.status, found
        if track.isrc:
            return "matching" if isrc.normalize(track.isrc) == found.code else "conflict", found
        if not apply:
            return "fillable", found
        return self._fill(track, witness, found), found

    @staticmethod
    def _fill(track, witness, found):
        """Under the lock that every delivery and move of this file takes, and only where nobody entered a code meanwhile."""
        using = router.db_for_write(Track)
        try:
            with transaction.atomic(using=using):
                source_paths.acquire(track.filepath, using, timeout_ms=source_paths.REGISTRATION_LOCK_TIMEOUT_MS)
                if media_publication.blocked(track.filepath) or not audio_identity.same_witness(
                        witness, audio_identity.stat_source(track.filepath)):
                    return "changed"
                done = Track.objects.using(using).filter(pk=track.pk, filepath=track.filepath, isrc="").update(isrc=found.code)
                return "filled" if done else "changed"
        except OperationalError:                             # the file is being delivered or moved
            return "changed"
