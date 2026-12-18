"""iWeather: the one NWS snapshot -- how long an alert counts without a complete answer, what the station's alert types
and the new-station gate put into it, its order, and coverage with forecast zones."""
import json
import unittest
from datetime import timedelta
from unittest.mock import patch

from weather_ingest.tests.nws_support import NOW, PollerHarness, feature, nws_alerts, update_local_wx_data

HOUR = timedelta(hours=1)


class Outputs:
    def outputs(self, at):
        """(spoken keys, reminder text, beep) as every consumer sees them at ``at``."""
        entries = nws_alerts.read_records(self.tmp)
        return ([e["key"] for e in nws_alerts.effective_entries(entries, at)],
                nws_alerts.active_headlines(self.tmp, at), nws_alerts.beep_due(self.tmp, at))


class StaleCeilingTests(Outputs, PollerHarness):
    """Message freshness, event end and the 24-hour limit are separate."""

    def long_event(self, **fields):
        return feature(**{"sent": NOW - timedelta(minutes=5), "expires": NOW + 30 * HOUR, "ends": NOW + 48 * HOUR,
                          **fields})

    def test_a_complete_answer_confirms_an_alert_for_24_hours_at_most(self):
        self.at(NOW)
        entry, = self.cycle(self.long_event(expires=NOW + HOUR))
        self.assertEqual(nws_alerts.until(entry, "detail_until"), NOW + HOUR)        # its message
        self.assertEqual(nws_alerts.until(entry, "valid_until"), NOW + 24 * HOUR)    # not its end, 48 h away
        self.assertEqual(nws_alerts.wx_alert_state.parse_ts(entry["evidence_at"]), NOW)

    def test_after_its_message_expires_only_the_reminder_and_beep_continue(self):
        self.at(NOW)
        self.cycle(self.long_event(expires=NOW + HOUR, ends=NOW + 3 * HOUR))
        self.assertEqual(self.outputs(NOW)[0], ["KTOP.TO.W.0042"])
        spoken, reminder, beep = self.outputs(NOW + 2 * HOUR)
        self.assertEqual((spoken, beep), ([], True))
        self.assertIn("Tornado Warning", reminder)
        self.assertEqual(self.outputs(NOW + 3 * HOUR), ([], "", False))

    def test_the_same_information_in_incomplete_answers_does_not_extend_it(self):
        self.at(NOW)
        self.cycle(self.long_event())
        for hours in (6, 12, 20, 23.9):
            self.at(NOW + timedelta(hours=hours))
            entry, = self.partial(self.long_event())
            self.assertEqual(nws_alerts.wx_alert_state.parse_ts(entry["evidence_at"]), NOW, hours)
        self.at(NOW + 24 * HOUR)
        self.assertEqual(self.partial(self.long_event()), [])
        self.assertEqual(self.outputs(NOW + 24 * HOUR), ([], "", False))
        self.at(NOW + 25 * HOUR)                                    # also without any earlier record
        self.assertEqual(self.partial(self.long_event()), [])

    def test_a_newer_message_in_an_incomplete_answer_confirms_it(self):
        self.at(NOW)
        self.cycle(self.long_event())
        self.at(NOW + 20 * HOUR)
        update = self.long_event(ident="U", sent=NOW + 20 * HOUR - timedelta(minutes=2), what="Still a tornado.",
                                 message_type="Update", action="CON")
        entry, = self.partial(update)
        self.assertEqual(nws_alerts.until(entry, "valid_until"), NOW + 44 * HOUR - timedelta(minutes=2))
        self.assertIn("Still a tornado.", entry["text"])

    def test_a_new_warning_counts_although_answers_have_been_incomplete_for_days(self):
        self.at(NOW)
        self.cycle(self.long_event())
        for hours in range(1, 50, 7):
            self.at(NOW + hours * HOUR)
            self.partial()
        later = NOW + 50 * HOUR
        self.at(later)
        fresh = feature(etn="0077", ident="F", sent=later - timedelta(minutes=2), expires=later + HOUR,
                        what="A new tornado.")
        self.assertEqual([e["key"] for e in self.partial(fresh)], ["KTOP.TO.W.0077"])
        spoken, reminder, beep = self.outputs(later)
        self.assertEqual((spoken, beep), (["KTOP.TO.W.0077"], True))
        self.assertIn("Tornado Warning", reminder)
        self.assertEqual((self.status()["ok"], self.status()["kind"]), (False, "partial"))

    def test_a_complete_answer_after_incomplete_ones_replaces_everything(self):
        self.at(NOW)
        self.cycle(self.long_event())
        self.at(NOW + 6 * HOUR)
        self.partial(feature(etn="0077", ident="F", sent=NOW + 6 * HOUR, expires=NOW + 8 * HOUR, what="Other."))
        self.assertEqual(len(self.snapshot()), 2)
        entry, = self.cycle(self.long_event())
        self.assertEqual(nws_alerts.wx_alert_state.parse_ts(entry["evidence_at"]), NOW + 6 * HOUR)
        self.assertIs(self.status()["ok"], True)


class PolicyTests(Outputs, PollerHarness):
    """The station's alert types and the new-station gate."""

    TYPES = [
        {"name": "Tornado Warning", "announce": True, "reminder": True, "beep": True, "critical": True},
        {"name": "Flood Watch", "announce": False, "reminder": True, "beep": False, "critical": False},
        {"name": "Wind Advisory", "announce": False, "reminder": False, "beep": False, "critical": False},
    ]

    def setUp(self):
        super().setUp()
        self.at(NOW)
        self.types(self.TYPES)

    def types(self, types, critical_first=False, enabled=True):
        for name, value in (("ALERT_TYPES", types), ("CRITICAL_FIRST", critical_first), ("ALERTS_ENABLED", enabled)):
            p = patch.object(update_local_wx_data, name, value)
            p.start()
            self.addCleanup(p.stop)

    def alerts(self):
        return (feature(ident="T", ugc=["KSC169"]),
                feature("Flood Watch", phen="FA", sig="A", etn="0005", ident="F", ugc=["KSC143"], what="Rain."),
                feature("Wind Advisory", phen="WI", sig="Y", etn="0006", ident="W", ugc=["KSC143"], what="Wind."))

    def test_each_type_is_spoken_mentioned_and_beeped_as_listed(self):
        self.counties("KSC169", "KSC143")
        entries = {e["event"]: e for e in self.cycle(*self.alerts())}
        self.assertEqual({name: (bool(e["text"]), bool(e["reminder"]), e["beep"]) for name, e in entries.items()},
                         {"Tornado Warning": (True, True, True), "Flood Watch": (False, True, False),
                          "Wind Advisory": (False, False, False)})
        spoken, reminder, beep = self.outputs(NOW)
        self.assertEqual((spoken, beep), (["KTOP.TO.W.0042"], True))
        self.assertIn("Flood Watch", reminder)
        self.assertNotIn("Wind Advisory", reminder)

    def test_the_home_county_first_then_the_station_order(self):
        self.counties("KSC143", "KSC169")
        self.assertEqual([e["event"] for e in self.cycle(*self.alerts())],
                         ["Flood Watch", "Wind Advisory", "Tornado Warning"])
        self.counties("KSC169", "KSC143")
        self.assertEqual([e["event"] for e in self.cycle(*self.alerts())],
                         ["Tornado Warning", "Flood Watch", "Wind Advisory"])

    def test_critical_types_anywhere_come_first_when_configured(self):
        self.counties("KSC143", "KSC169")
        self.types(self.TYPES, critical_first=True)
        self.assertEqual([e["event"] for e in self.cycle(*self.alerts())],
                         ["Tornado Warning", "Flood Watch", "Wind Advisory"])

    def test_a_station_whose_areas_are_not_confirmed_records_alerts_but_says_nothing(self):
        self.counties("KSC169", "KSC143")
        self.types(self.TYPES, enabled=False)
        entries = self.cycle(*self.alerts())
        self.assertEqual(len(entries), 3)                            # polled and recorded for Weather Health
        self.assertTrue(all(not e["text"] and not e["reminder"] and not e["reminder_stale"] and not e["headline"]
                            and e["beep"] is False for e in entries))
        self.assertEqual(self.outputs(NOW), ([], "", False))
        self.assertEqual((self.tmp / "warn.txt").read_text(), "")
        self.assertFalse((self.tmp / "alert.txt").exists())
        self.assertIs(self.status()["ok"], True)


class ZoneCoverageTests(PollerHarness):
    """A configured forecast zone: no catalogue says which zones lie in a county."""

    def test_a_county_warning_for_a_monitored_zone_is_kept_and_carried(self):
        self.at(NOW)
        self.counties("KSC169", "KSZ033")
        warning = feature(ident="K", ugc=["KSC143"], same=["020143"], what="Tornado in Ottawa County.")
        entry, = self.cycle(warning)                                 # NWS selected it for the zone
        self.assertEqual((entry["areas"], entry["home"]), ([], False))
        self.assertEqual(len(self.partial()), 1)                     # not provably outside: carried
        self.counties("KSC169")
        self.assertEqual(self.partial(), [])                          # provably outside the remaining county

    def test_a_zone_alert_for_another_zone_is_provably_outside(self):
        self.at(NOW)
        self.counties("KSC169", "KSZ034")
        self.cycle(feature("Winter Storm Warning", phen="WS", ident="Z", ugc=["KSZ034"], same=["020143"]))
        self.assertEqual(len(self.partial()), 1)
        self.counties("KSC169", "KSZ035")
        self.assertEqual(self.partial(), [])

    def test_without_usable_areas_nothing_is_removed(self):
        self.at(NOW)
        self.cycle(feature())
        before = json.loads((self.tmp / "active_watches_warnings.json").read_text())
        self.counties(problems=["no home county"])
        update_local_wx_data.update_wx_alerts()
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
