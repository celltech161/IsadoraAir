"""Shared support for the NWS alert tests: recorded answers, a controlled clock and a sandboxed poller."""
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from weather_ingest.tests.test_alert_sources import (  # noqa: F401  (re-exported)
    NOW, FakeResponse, NwsHarness, envelope, feature, iso, nws_alerts, update_local_wx_data,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "nws"
WRJE_COUNTIES = ["MOC087", "MOC003", "MOC021", "MOC165", "KSC043", "KSC005", "KSC103", "KSC209"]


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class Clock(datetime):
    """datetime whose now() is the test's time."""
    at = None

    @classmethod
    def now(cls, tz=None):
        return cls.at.astimezone(tz) if tz else cls.at.astimezone().replace(tzinfo=None)


class PollerHarness(NwsHarness):
    """The real poller on a private directory, for a given county list and time."""

    def setUp(self):
        super().setUp()
        self.status_path = self.tmp / "nws_alert_fetch_status.json"
        self.state_path = self.tmp / "nws_alert_state.json"

    def counties(self, *codes, source="counties", problems=()):
        p = patch.object(update_local_wx_data, "ALERT_COVERAGE", (list(codes), source, list(problems)))
        p.start()
        self.addCleanup(p.stop)

    def at(self, moment):
        Clock.at = datetime.fromisoformat(moment) if isinstance(moment, str) else moment
        if update_local_wx_data.datetime is not Clock:
            p = patch.object(update_local_wx_data, "datetime", Clock)
            p.start()
            self.addCleanup(p.stop)

    def body(self, body, status_code=200):
        self.response = FakeResponse(status_code, body)
        update_local_wx_data.update_wx_alerts()

    def partial(self, *features):
        """An answer that NWS marks as having further pages."""
        self.body(envelope(features, pagination={"next": "https://api.weather.gov/alerts/active?cursor=x"}))
        return self.snapshot()

    def status(self):
        return json.loads(self.status_path.read_text())

    def stored(self):
        """The newest revision of the state."""
        return json.loads(self.state_path.read_text())["revisions"][0]

    def spoken(self):
        return [(e["key"], e["text"]) for e in self.snapshot()]
