"""iWeather diagnostics: the new-station gate, alerts in effect and those without a current NWS message, and the
coordinator's schema 2 record (pending, aired, the upgrade, a source that holds every alert back)."""
import json
import tempfile
from datetime import timedelta
from pathlib import Path

from django.test import TestCase
from django.utils import timezone

from isadoraair import wx_alert_state
from weather.diagnostics import get_weather_diagnostics
from weather.models import WeatherConfig


class Harness(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="isadoraair-iweather-diag-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.now = timezone.now()
        WeatherConfig.load()

    def fact(self, key):
        return get_weather_diagnostics(now=self.now, data_dir=self.dir).get(key)

    def iso(self, **delta):
        return (self.now + timedelta(**delta)).isoformat()

    def record(self, event, *, detail, valid):
        return {"event": event, "key": f"KTOP.{event[:2].upper()}.W.0001", "text": f"A {event} is in effect.",
                "detail_until": detail, "valid_until": valid, "expires": detail, "ends": valid}


class GateTests(Harness):
    def test_a_new_station_shows_that_automatic_alerts_are_held(self):
        WeatherConfig.objects.update(alert_confirmation_required=True, alerts_confirmed_at=None)
        fact = self.fact("nws_alert_coverage")
        self.assertEqual(fact.state, "degraded")
        self.assertIn("Automatic alerts are off until an operator confirms these areas", fact.summary)
        self.assertFalse(fact.evidence["alerts_enabled"])
        WeatherConfig.objects.update(alerts_confirmed_at=self.now)
        fact = self.fact("nws_alert_coverage")
        self.assertNotIn("Automatic alerts are off", fact.summary)
        self.assertTrue(fact.evidence["alerts_enabled"])


class WatchWarningTests(Harness):
    def write(self, *entries):
        (self.dir / "active_watches_warnings.json").write_text(json.dumps(list(entries)))

    def test_only_alerts_in_effect_are_counted(self):
        self.write(self.record("Tornado Warning", detail=self.iso(hours=1), valid=self.iso(hours=1)),
                   self.record("Flood Warning", detail=self.iso(minutes=-5), valid=self.iso(minutes=-5)))
        fact = self.fact("watch_warnings")
        self.assertEqual((fact.state, fact.count, fact.evidence["events"]), ("ready", 1, ["Tornado Warning"]))

    def test_an_alert_without_a_current_message_is_reported(self):
        self.write(self.record("Winter Storm Warning", detail=self.iso(minutes=-5), valid=self.iso(hours=6)))
        fact = self.fact("watch_warnings")
        self.assertEqual(fact.state, "degraded")
        self.assertIn("No current NWS message for Winter Storm Warning (only its short reminder airs", fact.summary)

    def test_local_publication_failure_is_visible_with_fresh_previous_snapshot_and_recovers(self):
        WeatherConfig.objects.update(alert_confirmation_required=False)
        self.write()
        status = self.dir / "nws_alert_fetch_status.json"
        status.write_text(json.dumps({"ok": False, "kind": "local", "status_code": 200,
                                      "checked_at": self.iso(), "failing_since": self.iso(),
                                      "error": "snapshot publication failed: disk error"}))
        for key in ("watch_warnings", "nws_alert_coverage"):
            fact = self.fact(key)
            self.assertEqual(fact.state, "needs_attention")
            self.assertIn("could not be processed or published", fact.summary)
        self.assertIn("Last committed snapshot", self.fact("watch_warnings").summary)
        self.assertEqual((self.dir / "active_watches_warnings.json").read_text(), "[]")
        status.write_text(json.dumps({"ok": True, "checked_at": self.iso()}))
        self.assertEqual(self.fact("watch_warnings").state, "ready")
        self.assertEqual(self.fact("nws_alert_coverage").state, "ready")


class CoordinatorRecordTests(Harness):
    def write(self, **state):
        wx_alert_state.write_state(wx_alert_state.state_path(self.dir), state)

    def test_an_r0165_record_waits_for_its_replacement(self):
        wx_alert_state.state_path(self.dir).write_text(json.dumps({"schema": 1, "generation": 4, "active": True}))
        fact = self.fact("wx_alert_state")
        self.assertEqual(fact.state, "degraded")
        self.assertIn("from before iWeather", fact.summary)

    def test_pending_and_aired(self):
        items = [{"source": "nws", "key": "K", "event": "Tornado Warning", "kind": "full", "deadline": None}]
        self.write(generation=3, active=True, alerts=items, valid_until=self.iso(hours=1),
                   published_at=self.iso(minutes=-1), delivered_at=None, last_error=None)
        fact = self.fact("wx_alert_state")
        self.assertEqual(fact.state, "ready")
        self.assertIn("is waiting to air with 1 item(s)", fact.summary)
        self.assertEqual(fact.evidence["items"], ["full:nws:Tornado Warning"])
        aired = self.iso(minutes=-1)
        self.write(generation=3, active=False, alerts=items, delivered_at=aired, last_delivered_at=aired,
                   last_error=None)
        self.assertIn(f"aired at {aired}", self.fact("wx_alert_state").summary)

    def test_a_source_without_a_snapshot_names_what_it_holds_back(self):
        self.write(generation=1, active=False,
                   last_error="source snapshot missing: {'nws': 'ok', 'amber': 'missing'}")
        fact = self.fact("wx_alert_state")
        self.assertEqual(fact.state, "needs_attention")
        self.assertIn("Nothing new can be announced", fact.summary)

    def test_one_unreadable_source_is_named_and_the_other_said_to_carry_on(self):
        for source, label in (("nws", "NWS"), ("amber", "AMBER")):
            with self.subTest(source=source):
                self.write(generation=1, active=False, sources={"nws": "ok", "amber": "ok", source: "missing"})
                fact = self.fact("wx_alert_state")
                self.assertEqual(fact.state, "needs_attention")
                self.assertIn(f"The {label} alert snapshot cannot be read", fact.summary)
                self.assertIn("the other source carries on", fact.summary)

    def test_pending_nudge_failure_is_attention_and_successful_retry_clears_it(self):
        fields = dict(generation=1, active=True, valid_until=self.iso(hours=1), published_at=self.iso(),
                      alerts=[{"kind": "full", "source": "nws", "key": "K", "event": "Tornado Warning"}])
        self.write(**fields, last_error="Engine synchronization nudge failed (queue full); retried next cycle.")
        fact = self.fact("wx_alert_state")
        self.assertEqual(fact.state, "needs_attention")
        self.assertIn("queue full", fact.summary)
        self.write(**fields, last_error=None)
        self.assertEqual(self.fact("wx_alert_state").state, "ready")
