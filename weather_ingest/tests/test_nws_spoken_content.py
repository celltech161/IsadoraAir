"""iWeather spoken content: the hazard, this station's affected areas, the end, what NWS says and its instructions --
from recorded tornado and severe thunderstorm warnings -- and what is material for a new announcement."""
import copy
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from isadoraair import nws_counties
from weather_ingest.tests.nws_support import NOW, PollerHarness, feature, fixture, nws_alerts, update_local_wx_data

RECORDED = fixture("recorded_convective_warnings.json")


def recorded(name):
    return copy.deepcopy(RECORDED[name]["features"])


def at(text):
    return datetime.fromisoformat(text).astimezone(timezone.utc)


class Harness(PollerHarness):
    def zone(self, name):
        p = patch.object(update_local_wx_data, "STATION_TZ", ZoneInfo(name))
        p.start()
        self.addCleanup(p.stop)

    def spoken(self):
        return [e for e in self.snapshot() if e["text"]]


class SevereThunderstormTests(Harness):
    """KPHI.SV.W.0389, 15 December 2026: Delaware and Maryland; Maryland cancelled at 9:42 PM, the rest at 9:57 PM."""

    def setUp(self):
        super().setUp()
        self.zone("America/New_York")
        self.alert, self.cancel_md, self.update_de, self.cancel_de = recorded("severe_thunderstorm")

    def test_hazard_areas_end_source_and_instructions_are_spoken(self):
        self.counties("DEC001", "DEC005", "MDC011", "MDC041")
        self.at(at("2026-12-15T21:25:00-05:00"))
        entry, = self.cycle(self.alert)
        self.assertTrue(entry["text"].startswith(
            "A Severe Thunderstorm Warning is in effect for Kent and Sussex counties in Delaware and Caroline and "
            "Talbot counties in Maryland until 10:15 PM. "), entry["text"])
        for words in ("At 9:23 PM Eastern Standard Time, a severe thunderstorm was located over Agner", "60 mph wind gusts",
                      "radar indicated", "Damage to roofs", "move to an interior room on the lowest floor"):
            self.assertIn(words, entry["text"])
        for absent in ("EST", "923", "SVRPHI"):
            self.assertNotIn(absent, entry["text"])
        self.assertEqual(entry["reminder"], entry["text"].split(". ")[0] + ".")
        self.assertTrue(entry["beep"])

    def test_the_partial_cancellation_leaves_only_the_areas_still_warned(self):
        self.counties("DEC001", "DEC005", "MDC011", "MDC041")
        self.at(at("2026-12-15T21:25:00-05:00"))
        before, = self.cycle(self.alert)
        self.at(at("2026-12-15T21:44:00-05:00"))
        after, = self.cycle(self.cancel_md, self.update_de)
        self.assertEqual(after["areas"], ["DEC001", "DEC005"])
        self.assertTrue(after["text"].startswith(
            "A Severe Thunderstorm Warning is in effect for Kent and Sussex counties until 10:15 PM. "
            "At 9:42 PM Eastern Standard Time, a "
            "severe thunderstorm was located near Milford"), after["text"])
        # Smaller area, newer position, the same hazard, advice and end: nothing new to announce.
        self.assertEqual({k: after["material"][k] for k in ("event", "description", "ends")},
                         {k: before["material"][k] for k in ("event", "description", "ends")})
        self.assertLess(set(after["material"]["ugc"]), set(before["material"]["ugc"]))
        self.at(at("2026-12-15T21:58:00-05:00"))
        self.assertEqual(self.cycle(self.cancel_de), [])

    def test_a_station_in_maryland_only_hears_the_end(self):
        self.counties("MDC011", "MDC041")
        self.at(at("2026-12-15T21:25:00-05:00"))
        entry, = self.cycle(self.alert)
        self.assertIn("for Caroline and Talbot counties until 10:15 PM.", entry["text"])
        self.at(at("2026-12-15T21:44:00-05:00"))
        self.assertEqual(self.cycle(self.cancel_md), [])          # what NWS answers for these two counties


class TornadoTests(Harness):
    """KMRX.TO.W.0012, 14 December 2026: a confirmed tornado in Marion County, Tennessee, then radar-indicated."""

    def setUp(self):
        super().setUp()
        self.zone("America/Chicago")
        self.counties("TNC115")
        self.messages = recorded("tornado")

    def poll(self, index, minutes=1):
        message = self.messages[index]
        self.at(at(message["properties"]["sent"]) + timedelta(minutes=minutes))
        return self.cycle(message)

    def test_the_confirmed_tornado(self):
        entry, = self.poll(0)
        self.assertTrue(entry["text"].startswith(
            "A Tornado Warning is in effect for Marion County until 7:45 PM. "
            "At 7:01 PM Central Standard Time, a confirmed tornado was "
            "located near South Pittsburg"), entry["text"])
        for words in ("damaging tornado", "law enforcement confirmed tornado", "Flying debris",
                      "To repeat, a tornado is on the ground. TAKE COVER NOW!"):
            self.assertIn(words, entry["text"])

    def test_updates_speak_the_current_position_and_only_a_changed_threat_is_material(self):
        materials, texts = [], []
        for index in range(4):
            entry, = self.poll(index)
            materials.append(json.dumps(entry["material"], sort_keys=True))
            texts.append(entry["text"])
        self.assertIn("At 7:06 PM Central Standard Time, a severe thunderstorm capable of producing a tornado was located over South "
                      "Pittsburg", texts[1])
        self.assertIn("located over Jasper", texts[2])
        self.assertIn("located near Whitwell", texts[3])
        self.assertNotEqual(materials[0], materials[1])        # confirmed -> radar indicated, other instructions
        self.assertEqual(len(set(materials[1:])), 1)            # then only the storm moves
        self.assertEqual(len(set(texts)), 4)

    def test_the_expiring_statement_ends_it(self):
        self.poll(3)
        self.assertEqual(self.poll(4), [])

    def test_recorded_tornado_keeps_source_time_zone_with_eastern_station_end(self):
        with patch.object(update_local_wx_data, "STATION_TZ", ZoneInfo("America/New_York")):
            entry, = self.poll(0)
        self.assertIn("for Marion County until 8:45 PM.", entry["text"])
        self.assertIn("At 7:01 PM Central Standard Time", entry["text"])

    def test_narrative_time_zones_are_spoken_with_the_original_times(self):
        for zone, spoken in (("EDT", "Eastern Daylight Time"), ("MST", "Mountain Standard Time"),
                             ("PDT", "Pacific Daylight Time"), ("AKST", "Alaska Standard Time"),
                             ("ChST", "Chamorro Standard Time")):
            with self.subTest(zone=zone):
                message = feature(what=f"At 512 AM {zone} the storm was moving north.",
                                  instruction=f"Remain sheltered until 615 AM {zone}.")
                description = update_local_wx_data.build_watch_warning_text(message["properties"])
                self.assertIn(f"At 5:12 AM {spoken}", description["text"])
                self.assertIn(f"until 6:15 AM {spoken}", description["text"])


class MaterialTests(Harness):
    def setUp(self):
        super().setUp()
        self.at(NOW)
        self.counties("KSC169", "KSC143")

    def material(self, **fields):
        entry, = self.cycle(feature(**{"ident": "A", "ugc": ["KSC169"], **fields}))
        return entry["material"]

    def test_routine_metadata_is_not_material(self):
        first = self.material()
        self.assertEqual(self.material(ident="B", sent=NOW - timedelta(minutes=1),
                                       headline="Tornado Warning issued at 4:05PM CST until 6:00PM CST by NWS"), first)

    def test_hazard_advice_end_and_areas_are(self):
        first = self.material()
        for name, fields in {"description": dict(what="Large tornado."),
                             "instructions": dict(instruction="Get to a basement now."),
                             "end": dict(ends=NOW + timedelta(hours=2)),
                             "areas": dict(ugc=["KSC169", "KSC143"], same=["020169", "020143"])}.items():
            with self.subTest(name):
                self.assertNotEqual(self.material(**fields), first)

    def test_an_escalation_is_material(self):
        storm = self.material(event="Severe Thunderstorm Warning", phen="SV")
        self.assertNotEqual(self.material()["event"], storm["event"])           # a warning of another hazard


class WordingTests(Harness):
    def setUp(self):
        super().setUp()
        self.zone("America/Chicago")
        self.counties("KSC169")

    def test_after_its_message_expires_the_reminder_says_where_it_comes_from(self):
        noon = datetime(2026, 12, 17, 18, 0, tzinfo=timezone.utc)     # noon in Kansas
        self.at(noon)
        entry, = self.cycle(feature("Winter Storm Warning", phen="WS", sent=noon - timedelta(minutes=5),
                                    expires=noon + timedelta(hours=1), ends=noon + timedelta(hours=30)))
        self.assertEqual(entry["reminder"], "A Winter Storm Warning is in effect for Saline County until 6 PM "
                                            "Friday.")
        self.assertEqual(entry["reminder_stale"], "According to the last update from the National Weather Service, "
                                                  "a Winter Storm Warning remains in effect for Saline County until "
                                                  "6 PM Friday.")
        self.assertEqual(nws_alerts.current_headlines([entry], noon), [entry["reminder"]])
        self.assertEqual(nws_alerts.current_headlines([entry], noon + timedelta(hours=2)), [entry["reminder_stale"]])

    def test_the_end_as_it_is_heard(self):
        now = datetime(2026, 12, 17, 18, 0, tzinfo=timezone.utc)      # Thursday noon, Central
        for hours, words in ((6.75, "6:45 PM"), (12, "midnight"), (24, "noon Friday"), (30, "6 PM Friday"),
                             (24 * 9, "noon December 26"), (0.5, "12:30 PM")):
            with self.subTest(words):
                self.assertEqual(update_local_wx_data._spoken_end((now + timedelta(hours=hours)).isoformat(), now),
                                 words)
        self.assertEqual(update_local_wx_data._spoken_end(None, now), "")

    def test_an_alert_without_a_catalogued_area_names_none(self):
        self.counties("KSC169", "KSZ033")
        self.at(NOW)
        entry, = self.cycle(feature(ugc=["KSC143"], same=["020143"]))
        self.assertRegex(entry["text"], r"^A Tornado Warning is in effect until [0-9:]+ [AP]M\. ")


class SpokenAreaTests(unittest.TestCase):
    def test_names(self):
        for codes, words in (
                (["KSC169"], "Saline County"),
                (["KSC169", "KSC143", "KSC041"], "Saline, Ottawa, and Dickinson counties"),
                (["MOC021", "MOC003", "KSC043"], "Buchanan and Andrew counties in Missouri and Doniphan County in "
                                                 "Kansas"),
                (["LAC071", "LAC051"], "Orleans and Jefferson parishes"),
                (["VAC510", "VAC059"], "City of Alexandria and Fairfax County"),
                (["KSC169", "KSZ034"], "Saline County and the Ottawa area"),
                (["AKC020"], "Anchorage"), (["GUC010"], "Guam"),
                (["XXC999"], ""), ([], "")):
            with self.subTest(codes=codes):
                self.assertEqual(nws_counties.spoken_areas(codes), words)


if __name__ == "__main__":
    unittest.main()
