"""Report whether the Weather/AMBER announcement generation published at a given time has aired.

The combined alert coordinator (weather_ingest/wx_alert.py, its own virtualenv without Django) runs it while a
generation is pending: the actual air start of an occurrence claimed for that generation is what makes an
announcement delivered (it is then never read in full again, and timed reminders count from it).  Read-only: one
indexed query.  Prints one JSON line: {"aired_at": ISO-8601 or null}.
"""
import json

from django.core.management.base import BaseCommand, CommandError

from isadoraair import wx_alert_state
from library.services import wx_alert_playout


class Command(BaseCommand):
    help = "Print when the WxAlert generation published at --published-at first aired (JSON; null = not yet)."

    def add_arguments(self, parser):
        parser.add_argument("--published-at", required=True, help="the generation's published_at (ISO 8601)")

    def handle(self, *args, **options):
        published_at = wx_alert_state.parse_ts(options["published_at"])
        if published_at is None:
            raise CommandError("--published-at must be an ISO 8601 time with a time zone")
        aired = wx_alert_playout.generation_aired_at(published_at)
        self.stdout.write(json.dumps({"aired_at": wx_alert_state.format_ts(aired) if aired else None}))
