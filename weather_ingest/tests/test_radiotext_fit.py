"""iWeather RadioText fitting (isadoraair/wx_radiotext.py): the 64-character limit never costs an alert its hazard
name or its deadline, whatever the place is called.

Uses the bundled NWS county and zone catalogues and the supported alert-type catalogue.  Time is simulated."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from isadoraair import nws_alert_types, nws_counties, wx_radiotext
from rbds.services.charset import normalize_text

CENTRAL_NAME = "America/Chicago"
from zoneinfo import ZoneInfo  # noqa: E402

CENTRAL = ZoneInfo(CENTRAL_NAME)
ALASKA = ZoneInfo("America/Anchorage")
NOW = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc)
EVENTS = tuple(e for e in nws_alert_types.NWS_EVENT_TYPES if e not in nws_alert_types.EXCLUDED)


def iso(moment):
    return moment.isoformat()


def entry(event, areas, ends, **more):
    row = {"key": f"K.{event}", "event": event, "areas": list(areas), "ugc": list(areas), "ends": iso(ends),
           "expires": iso(ends), "valid_until": iso(ends), "detail_until": iso(ends), "home": True, "rank": 0}
    row.update(more)
    return row


def longest(names, count):
    return sorted(names, key=lambda code: -len(wx_radiotext._place(code)[0]))[:count]


def hazard_in(line, event):
    """Whole hazard name, in the plain or an approved abbreviated form (never a partial word)."""
    return any(line.startswith(f"{name}: ") or line.startswith(f"{name} until ")
               for name in wx_radiotext._event_options(event))


class SingleAreaFittingTests(TestCase):
    def test_the_workorder_example_keeps_the_whole_hazard_and_deadline(self):
        """A real catalogued county whose name used to cut "until 9 PM" to "until 9 P"."""
        self.assertEqual(wx_radiotext._place("AKC198"), ("Prince of Wales-Hyder", "AK"))
        end = datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc)                   # 9 PM Saturday, Alaska
        now = datetime(2026, 12, 24, 20, 0, tzinfo=timezone.utc)
        line = wx_radiotext.nws_line({"event": "Hurricane Force Wind Warning", "areas": ["AKC198"], "ends": iso(end)},
                                     now, ALASKA, ("AKC198",))
        self.assertLessEqual(len(line), 64)
        self.assertTrue(line.endswith(" until 9 PM Sat"), line)
        self.assertTrue(line.startswith("Hurricane-Force Wind Warning: ") or line.startswith("Hurricane Force Wind Warning: "))
        self.assertIn("AKC198", line)                       # the identifier, before any area count
        self.assertNotRegex(line, r"\d area")

    def test_a_name_that_fits_is_still_named_in_full(self):
        end = NOW + timedelta(hours=2)
        line = wx_radiotext.nws_line({"event": "Tornado Warning", "areas": ["MOC021"], "ends": iso(end)}, NOW, CENTRAL,
                                     ("MOC021",))
        self.assertEqual(line, "Tornado Warning: Buchanan MO until 2 PM")

    def test_a_shorter_spelling_of_the_place_comes_before_its_identifier(self):
        self.assertEqual(wx_radiotext._compact("South and Southeast Grand/West Central"), "S & SE Grand/W Central")
        self.assertEqual(wx_radiotext._compact("Fort Bend"), "Ft Bend")
        options = wx_radiotext.place_options(["COZ034"])
        self.assertTrue(options[0].startswith("South and Southeast Grand"))
        self.assertTrue(options[1].startswith("S & SE Grand/W Central"))
        self.assertEqual(options[-1], "COZ034")                                    # the identifier, last of the names

    def test_every_event_with_the_longest_county_and_zone_names_and_every_kind_of_deadline(self):
        counties = longest(list(nws_counties._counties()), 25)
        zones = longest(list(nws_counties._zones()), 25)
        ends = (NOW + timedelta(hours=1, minutes=30),            # minutes
                NOW + timedelta(hours=3),                         # on the hour
                NOW + timedelta(hours=40, minutes=45),            # weekday
                NOW + timedelta(days=9, hours=11),                # month and day
                NOW + timedelta(hours=19))                        # noon-ish / midnight forms vary with the zone
        checked = 0
        for event in EVENTS:
            for code in counties + zones:
                for end in ends:
                    line = wx_radiotext.nws_line({"event": event, "areas": [code], "ends": iso(end)}, NOW, CENTRAL, (code,))
                    deadline = f" until {wx_radiotext.format_end(end, NOW, CENTRAL)}"
                    self.assertLessEqual(len(line), 64, line)
                    self.assertTrue(line.endswith(deadline), (event, code, line))
                    self.assertTrue(hazard_in(line, event), (event, code, line))
                    self.assertEqual(line, normalize_text(line))
                    checked += 1
        self.assertEqual(checked, len(EVENTS) * 50 * 5)

    def test_a_hazard_name_no_abbreviation_can_fit_is_never_cut(self):
        end = NOW + timedelta(hours=2)
        long_name = "Extraordinarily Long Hypothetical Hazard Advisory Statement For Testing"
        line = wx_radiotext.nws_line({"event": long_name, "areas": ["KSC143"], "ends": iso(end)}, NOW, CENTRAL,
                                     ("KSC143",))
        self.assertEqual(line, "Weather Alert until 2 PM")                      # whole and honest, not a cut name

    def test_the_final_line_is_the_normalized_text_and_its_length_is_the_normalized_length(self):
        end = NOW + timedelta(hours=2)
        # Typographic characters that normalize to more characters would push a "fitting" line over the limit.
        entry_ = {"identifier": "x", "event": "Child Abduction Emergency", "event_code": "CAE",
                  "sender_name": "Kansas Bureau of Investigation\u2026\u2026\u2026\u2026\u2026\u2026",
                  "expires": iso(end)}
        raw = f"AMBER Alert ({entry_['sender_name']}) until 2 PM"
        self.assertLessEqual(len(raw), 64)                                         # fits as typed
        self.assertGreater(len(normalize_text(raw)), 64)                           # but not as transmitted
        line = wx_radiotext.amber_line(entry_, NOW, CENTRAL)
        self.assertEqual(line, "AMBER Alert until 2 PM")
        self.assertLessEqual(len(normalize_text(line)), 64)


class MultipleAreaFittingTests(TestCase):
    def test_several_areas_prefer_names_then_the_first_place_then_identifiers_then_a_count(self):
        end = NOW + timedelta(hours=2)
        codes = ["MOC021", "MOC003", "KSC043", "MOC087", "MOC165", "KSC005"]
        self.assertEqual(wx_radiotext.place_options(["MOC021", "MOC003"])[0], "Buchanan, Andrew MO")
        options = wx_radiotext.place_options(codes)
        self.assertEqual(options[-1], "6 counties")
        self.assertIn("Buchanan MO +5 counties", options)
        self.assertLess(options.index("Buchanan MO +5 counties"), options.index(", ".join(codes)))
        self.assertLess(options.index(", ".join(codes)), options.index("6 counties"))
        for event in EVENTS:
            line = wx_radiotext.nws_line({"event": event, "areas": codes, "ends": iso(end)}, NOW, CENTRAL, tuple(codes))
            self.assertLessEqual(len(line), 64, line)
            self.assertTrue(line.endswith(" until 2 PM"), line)
            self.assertTrue(hazard_in(line, event), line)

    def test_zones_are_counted_as_areas_not_counties(self):
        options = wx_radiotext.place_options(["COZ034", "KSC143", "KSC027"])
        self.assertEqual(options[-1], "3 areas")
        self.assertTrue(all("counties" not in option for option in options))

    def test_the_home_area_comes_first_and_an_uncatalogued_code_is_counted_never_dropped(self):
        self.assertEqual(wx_radiotext.place_options(["ZZC999", "KSC143"]), ["2 areas"])
        self.assertTrue(wx_radiotext.place_options(["KSC143", "KSC027"])[0].startswith("Ottawa, Clay KS")
                        or wx_radiotext.place_options(["KSC143", "KSC027"])[0].startswith("Ottawa"))


class SegmentsAndCompositionTests(TestCase):
    def compose(self, entries, **changes):
        with TemporaryDirectory() as tmp:
            Path(tmp, "active_watches_warnings.json").write_text(json.dumps(list(entries)))
            arguments = dict(now=NOW, tz=CENTRAL, data_dir=Path(tmp), nws_enabled=True, amber_enabled=False, types={},
                             critical_first=True, codes=("KSC143", "KSC027"))
            arguments.update(changes)
            return wx_radiotext.compose(**arguments)

    def test_geographic_segments_keep_their_own_deadlines_and_each_line_is_whole(self):
        first, second = NOW + timedelta(hours=2), NOW + timedelta(hours=5, minutes=15)
        result = self.compose([
            entry("Hurricane Force Wind Warning", ["AKC198"], first, key="PAFC.HF.W.0001"),
            entry("Hurricane Force Wind Warning", ["AKZ328"], second, key="PAFC.HF.W.0002", home=False)],
            codes=("AKC198", "AKZ328"))
        self.assertEqual(len(result.lines), 2)
        for line in result.lines:
            self.assertLessEqual(len(line), 64)
            self.assertTrue(hazard_in(line, "Hurricane Force Wind Warning"), line)
        self.assertTrue(result.lines[0].endswith(" until 2 PM"), result.lines[0])
        self.assertTrue(result.lines[1].endswith(" until 5:15 PM"), result.lines[1])
        self.assertEqual(result.expires_at, first)                 # recomputed no later than the first deadline

    def test_a_line_is_dropped_at_its_own_deadline_and_the_other_segment_carries_on(self):
        first, second = NOW + timedelta(hours=2), NOW + timedelta(hours=5)
        entries = [entry("Tornado Warning", ["KSC143"], first, key="a"),
                   entry("Tornado Warning", ["KSC027"], second, key="b", home=False)]
        after_first = self.compose(entries, now=first + timedelta(minutes=1))
        self.assertEqual(len(after_first.lines), 1)
        self.assertIn("Clay KS", after_first.lines[0])
        self.assertEqual(self.compose(entries, now=second + timedelta(minutes=1)).alerts, 0)

    def test_priority_and_the_overflow_count_are_unchanged(self):
        ends = NOW + timedelta(hours=3)
        entries = [entry("Winter Weather Advisory", ["KSC143"], ends, key="adv", critical=False),
                   entry("Tornado Warning", ["KSC143"], ends, key="tor", critical=True)]
        result = self.compose(entries, types={"Winter Weather Advisory": {"radiotext": True}})
        self.assertTrue(result.lines[0].startswith("Tornado Warning"))
        self.assertTrue(result.lines[1].startswith("Winter Weather Advsry") or result.lines[1].startswith("Winter Weather Advisory"))

    def test_every_composed_line_survives_the_transmission_path_unchanged(self):
        ends = NOW + timedelta(hours=4, minutes=30)
        zones = longest(list(nws_counties._zones()), 6)
        result = self.compose([entry("Hurricane Force Wind Warning", [zone], ends, key=zone, home=False, critical=False)
                               for zone in zones], codes=tuple(zones))
        self.assertTrue(result.lines)
        for line in result.lines:
            self.assertEqual(normalize_text(line)[:64], line)          # what _resolve_rt_content sends is the line itself
