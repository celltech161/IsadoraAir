from pathlib import Path

from django.core.management.base import BaseCommand

from library.models import Track
from library.services import guarded_deletion
from library.services.bulk_remediation import _storage_problem


class Command(BaseCommand):
    help = (
        "Find Track rows whose filepath no longer exists on disk -- e.g. "
        "after manually deleting files outside the app (WinSCP, etc.) -- "
        "and remove those rows from the database. Defaults to a dry run "
        "that only reports what it would do; pass --apply to actually "
        "delete the Track rows. Historical LogItem play history is safe "
        "either way (track_title/track_artist are a snapshot, independent "
        "of the Track row -- see LogItem.track's SET_NULL). A Track that is "
        "in use (a playlist, a fixed rotation slot, a current or upcoming log, "
        "a deck, a repair) or belongs to another part of the system is left "
        "alone and reported as blocked, as in the Library, and nothing is "
        "deleted while the storage looks unmounted."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Actually delete the orphaned Track rows. Without this, only reports what would happen.",
        )
        parser.add_argument(
            "--category",
            action="append",
            default=None,
            help="Restrict the scan to this Category code (repeatable). Default: scan the whole library.",
        )

    def handle(self, *args, **options):
        apply = options["apply"]
        categories = options["category"]

        qs = Track.objects.select_related("artist", "category")
        if categories:
            qs = qs.filter(category__code__in=categories)

        if not apply:
            self.stdout.write(self.style.WARNING("DRY RUN -- pass --apply to actually delete anything.\n"))

        orphaned = [t for t in qs.iterator() if not t.filepath or not Path(t.filepath).is_file()]
        self.stdout.write(f"Scanned {qs.count()} track(s), found {len(orphaned)} orphaned (file missing on disk).\n")

        def check(track):
            """Again, with the Track locked, and what an operator's deletion in the Library is refused for."""
            reasons = [reason for reason in (guarded_deletion.repair_reason(track.pk),) if reason]
            if track.filepath and Path(track.filepath).is_file():
                reasons.append("its file is there again")
            elif track.filepath and (problem := _storage_problem(track.filepath)):
                reasons.append(problem)
            return reasons + guarded_deletion.blockers(track)

        deleted = 0
        blocked = 0
        for track in orphaned:
            label = f"{track} (id={track.id}, category={track.category.code if track.category else '—'})"
            self.stdout.write(f"  {label} -- file missing: {track.filepath}")
            if apply:
                cleanup, reasons = guarded_deletion.delete(track.pk, check=check, remove_source=False)
                if cleanup is None:
                    blocked += 1
                    self.stderr.write(f"    [BLOCKED] {'; '.join(reasons)}")
                else:
                    deleted += 1

        if apply:
            self.stdout.write(f"\nDeleted {deleted} track row(s). {blocked} blocked.")
        else:
            self.stdout.write(self.style.WARNING("\nNothing was actually deleted -- re-run with --apply to act on this."))
