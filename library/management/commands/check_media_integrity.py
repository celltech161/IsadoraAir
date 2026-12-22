"""Read-only: is the audio of these media files whole, and what surrounds it? (roadmap 2.29, FLAC-F/R10-A)

A thin caller of ``library.services.media_integrity``.  It never changes a media file, a Track, readiness, cue
markers, waveforms, queues or playout: the only query is one ``SELECT`` of ``id, filepath``, and files are opened
read-only.  See docs/MEDIA_INTEGRITY.md for what the words mean.

    manage.py check_media_integrity --track ID [--json]
    manage.py check_media_integrity --file /absolute/path [--json]
    manage.py check_media_integrity --category CODE [--limit N] [--after-track ID] [--json]
                                    [--minutes M] [--per-file SECONDS] [--pause SECONDS]

A category run is always limited (20 files and 10 minutes unless stated, at most 500 files and 120 minutes), lowers
its own CPU and disk priority, and prints each result as soon as it has it.  There is no way to name the whole library.
With ``--json`` every line is one JSON object: {"file": ...} per file, then {"summary": ...}.
"""
import json
import os
import subprocess
import time
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from library.models import Category, Track
from library.services import media_integrity

MAX_FILES, MAX_MINUTES = 500, 120
IONICE = "/usr/bin/ionice"
_ABOUT = {
    media_integrity.COMPLETE: "the audio is complete",
    media_integrity.NO_LOSS_FOUND: "no loss found (the file does not state its length)",
    media_integrity.INCOMPLETE: "the audio is INCOMPLETE OR DAMAGED",
    media_integrity.UNPROVEN: "completeness is UNPROVEN",
    media_integrity.NOT_ASSESSED: "completeness is not assessed for this format",
}


def lower_priority():
    """CPU niceness 19 and idle disk class for this process and every decoder it starts."""
    os.nice(19)
    subprocess.run([IONICE, "-c", "3", "-p", str(os.getpid())], check=False, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def describe(report):
    """The human-readable lines of one report."""
    if report.status != media_integrity.INSPECTED:
        return [f"  not answered: {report.status} ({report.reason})"]
    strict = "passes" if report.strict["verified"] else f"refuses it ({report.strict['reason']})"
    lines = [f"  {report.kind}: {_ABOUT[report.completeness]}", f"  strict decoder: {strict}"]
    if report.method == media_integrity.STRICT_RANGE:
        lines.append("  the audio alone, without the bytes around it, passes the same strict decoder")
    lines += [f"  {f['area']}: {f['code']}" + (f" ({f['detail']})" if f["detail"] else "") for f in report.findings]
    frame = report.terminal_frame
    if frame:
        lines.append("  the incomplete last frame is the only defect found" if frame["isolated"] else
                     f"  the incomplete last frame is not the only problem: {', '.join(frame['blocked_by'])}")
    repair = report.repair
    if repair["operation"]:
        lines.append(f"  staged repair {repair['operation']}: " + (
            "eligible" if repair["eligible"] else f"not eligible ({', '.join(repair['blocked_by'])})"))
    return lines


class Command(BaseCommand):
    help = "Read-only: check whether media files' audio is whole and what metadata or damage surrounds it."

    def add_arguments(self, parser):
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument("--track", type=int, help="One Track, by id.")
        target.add_argument("--file", help="One media file, by absolute path.")
        target.add_argument("--category", help="Tracks of one Category, by its code, in id order.")
        parser.add_argument("--limit", type=int, default=20, help=f"Category: at most this many files (1 to {MAX_FILES}).")
        parser.add_argument("--after-track", type=int, default=0, help="Category: continue after this Track id.")
        parser.add_argument("--minutes", type=float, default=10, help=f"Time for the whole run (up to {MAX_MINUTES}).")
        parser.add_argument("--per-file", type=float, default=300, help="Seconds for one file.")
        parser.add_argument("--pause", type=float, default=0.5, help="Category: seconds of rest between files.")
        parser.add_argument("--json", action="store_true", help="One JSON object per line.")

    def _targets(self, options):
        if options["file"]:
            path = Path(options["file"])
            if not path.is_absolute():
                raise CommandError("--file needs an absolute path")
            return [(None, str(path))]
        tracks = Track.objects.order_by("id").values_list("id", "filepath")
        if options["track"] is not None:
            found = list(tracks.filter(id=options["track"]))
            if not found:
                raise CommandError(f"no Track {options['track']}")
            return found
        if not Category.objects.filter(code=options["category"]).exists():
            raise CommandError(f"no Category with code {options['category']!r}")
        return list(tracks.filter(category__code=options["category"], id__gt=options["after_track"])[:options["limit"]])

    def handle(self, *args, **options):
        if not 1 <= options["limit"] <= MAX_FILES:
            raise CommandError(f"--limit must be from 1 to {MAX_FILES}")
        if not 0 < options["minutes"] <= MAX_MINUTES or options["per_file"] <= 0 or not 0 <= options["pause"] <= 60:
            raise CommandError(f"--minutes must be up to {MAX_MINUTES}, --per-file above 0 and --pause from 0 to 60")
        end = time.monotonic() + options["minutes"] * 60
        targets = self._targets(options)
        if options["category"]:
            lower_priority()
        counts, last, done = {}, None, 0
        for number, (track, path) in enumerate(targets):
            if number:
                time.sleep(max(0, min(options["pause"], end - time.monotonic())))
            left = end - time.monotonic()
            if left <= 0:
                break
            report = media_integrity.inspect(path, timeout=min(left, options["per_file"])) if path else \
                media_integrity.Report("", reason="the Track has no file")
            if report.status == media_integrity.TIME_LIMIT and time.monotonic() >= end:
                break                           # the run's time ended, not this file's: it is not counted as done
            answer = report.completeness or report.status
            counts[answer] = counts.get(answer, 0) + 1
            done, last = done + 1, track
            if options["json"]:
                self.stdout.write(json.dumps({"file": {"track": track, **report.as_dict()}}))
            else:
                self.stdout.write("\n".join([f"Track {track}  {path}" if track else path, *describe(report)]))
            self.stdout.flush()
        summary = {"selected": len(targets), "inspected": done, "stopped_early": done < len(targets),
                   "last_track": last, "answers": counts}
        if options["json"]:
            self.stdout.write(json.dumps({"summary": summary}))
            return
        words = ", ".join(f"{count} {answer}" for answer, count in sorted(counts.items())) or "none"
        self.stdout.write(f"{done} of {len(targets)} file(s) inspected: {words}. Nothing was changed.")
        if summary["stopped_early"]:
            self.stdout.write("The time limit was reached." + (f" Continue with --after-track {last}." if last else ""))
