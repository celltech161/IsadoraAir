"""Inspect and prune STATIC_ROOT's content generations (r0157, roadmap 1.29).

    manage.py static_generations                 # read-only inventory (default)
    manage.py static_generations --prune         # dry run: what would be pruned, and why the rest is kept
    manage.py static_generations --prune --execute

The retention policy is fixed (isadoraair/static_generations.py): the current
generation, the ten most recently superseded ones, anything superseded less
than 180 days ago, and anything a live process holds a lease on are always
kept. Collectstatic already runs the same pass after each publication; this
command never weakens it.
"""
from datetime import datetime, timezone

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from isadoraair import static_generations as sg


def _when(value):
    if value is None:
        return "-"
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


class Command(BaseCommand):
    help = "List STATIC_ROOT content generations; --prune shows (and with --execute performs) retention pruning."

    def add_arguments(self, parser):
        parser.add_argument("--prune", action="store_true", help="evaluate pruning (dry run unless --execute)")
        parser.add_argument("--execute", action="store_true", help="with --prune: remove what the policy allows")

    def handle(self, *args, prune=False, execute=False, **options):
        if execute and not prune:
            raise CommandError("--execute is only valid with --prune")
        root = str(settings.STATIC_ROOT)
        if prune and execute:
            try:
                report = sg.housekeeping(root, prune=True)
            except (OSError, ValueError) as exc:
                raise CommandError(f"pruning did not run: {exc}") from exc
            for note in report.notes + report.problems:
                self.stdout.write(f"note: {note}")
            self.stdout.write(f"pruned: {', '.join(report.pruned) or 'nothing'}")
            for name, reasons in report.kept:
                self.stdout.write(f"kept {name}: {'; '.join(reasons)}")
            if report.dead_leases_removed:
                self.stdout.write(f"dead leases removed: {report.dead_leases_removed}")
            return
        statuses, problem, sizes = sg.inventory(root)
        if problem:
            self.stdout.write(f"WARNING: {problem} -- nothing would be pruned")
        if not statuses:
            self.stdout.write(f"no content generations under {root}")
            return
        self.stdout.write(f"{'generation':<22} {'state':<10} {'files':>5} {'bytes':>10} "
                          f"{'superseded':<21} keep/prune")
        for status in statuses:
            files, size = sizes.get(status.name, (0, 0))
            state = "current" if status.current else "previous"
            verdict = ("WOULD PRUNE" if prune else "prunable") if status.prunable else \
                "keep: " + "; ".join(status.keep_reasons)
            self.stdout.write(f"{status.name:<22} {state:<10} {files:>5} {size:>10} "
                              f"{_when(status.superseded_at):<21} {verdict}")
        if prune:
            self.stdout.write("dry run: nothing was removed (add --execute to prune)")
