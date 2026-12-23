"""Snow and ice in the spoken report, with KDOT's own records of December 22, 2026 (contacts removed)."""
import json
import re
from pathlib import Path
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from road_conditions import surface
from road_conditions.models import RoadConditionsConfiguration, RoadEvent
from road_conditions.report import _format_counties, build_event_scripts, select_events
from road_conditions.services import normalize_event

STORM = json.loads((Path(__file__).parent / "fixtures" / "storm_2026_12_22.json").read_text())


def record(description, **fields):
    values = dict(external_id="KSSEG-1", headline_category="pavement-condition", routes=["US 81"], primary_route="US 81",
                  primary_direction="NOT_DIRECTIONAL", start_time=None, counties=["Ottawa"], raw_payload={}, priority=3,
                  description=description)
    return SimpleNamespace(**{**values, **fields})


SNOW = "US 81: Roadway is completely covered with snow. Between US 24 (near the Minneapolis area) and KS 9. "


class StormTests(TestCase):
    def setUp(self):
        config = RoadConditionsConfiguration.load()
        config.counties = "Ottawa"
        config.save()
        for raw in STORM:
            RoadEvent.objects.create(**{**normalize_event(raw), "raw_payload": raw}, last_seen_at=timezone.now(),
                                     source_active=True, in_scope=True)
        self.events = select_events()
        self.scripts = build_event_scripts(self.events)

    def test_home_county_first_then_the_worst_and_construction_last(self):
        surfaces = [e for e in self.events if e.headline_category in surface.CATEGORIES]
        self.assertEqual(self.events[:len(surfaces)], surfaces)
        home = ["Ottawa" in e.counties for e in surfaces]
        self.assertEqual(home, sorted(home, reverse=True))
        for group in (True, False):
            priorities = [e.priority for e, h in zip(surfaces, home) if h is group]
            self.assertEqual(priorities, sorted(priorities))
        self.assertIn("completely covered with snow", self.scripts[0])
        self.assertTrue(all("Bridge construction" in s for s in self.scripts[-2:]))

    def test_one_item_for_each_highway_and_condition(self):
        self.assertEqual((len(self.events), len(self.scripts)), (19, 13))
        heads = [re.match(r"On (.+?), in .+?, (?:the roadway is|there are) ([a-z ]+?)(?: from|:)", s) for s in self.scripts[:-2]]
        self.assertTrue(all(heads))
        self.assertEqual(len({h.groups() for h in heads}), 11)

    def test_every_stretch_and_every_detail_is_spoken(self):
        for event in self.events:
            stretch = surface.parse(event)
            if stretch is None:
                self.assertEqual(event.headline_category, "roadwork")
                continue
            script = next(s for s in self.scripts if s.startswith("On " + surface.normalize_route_notation(stretch.route) + ",")
                          and f" {stretch.condition}" in s)
            for place in (stretch.start, stretch.end):
                self.assertIn(place.rstrip(","), script)
            for county in event.counties:
                self.assertIn(county, script)
            adjectives, nouns, other = surface._split(stretch.details)
            for words in (*adjectives, *nouns, *other):
                self.assertIn(words, script)

    def test_shorter_and_without_the_old_county_line_wording(self):
        text = " ".join(self.scripts)
        self.assertLess(len(text.split()), 700)
        self.assertNotIn("County Line", text)


class StretchTests(SimpleTestCase):
    def script(self, *events):
        return surface.build_script([surface.parse(e) for e in events], _format_counties)

    def test_a_detail_of_one_stretch_is_not_said_of_the_other(self):
        text = self.script(
            record(SNOW + "Look out for icy bridges. Expect blowing snow."),
            record("US 81: Roadway is completely covered with snow. Between KS 9 and KS 148. Expect blowing snow."))
        self.assertEqual(text, "On U.S. 81, in Ottawa County, the roadway is completely covered with snow: from U.S. 24 near "
                               "Minneapolis to Kansas Highway 9, with icy bridges; then on to Kansas Highway 148. "
                               "Expect blowing snow throughout.")

    def test_an_unknown_sentence_is_kept_with_its_stretch(self):
        text = self.script(record(SNOW + "Drifts are forming."), record(SNOW.replace("KS 9", "KS 148")))
        self.assertIn("to Kansas Highway 9, where KDOT says: Drifts are forming; from", text)

    def test_anything_but_the_fixed_form_keeps_its_own_wording(self):
        self.assertIsNotNone(surface.parse(record(SNOW)))
        for event in (
            record(SNOW, headline_category="closure"), record(SNOW, routes=["US 81", "US 24"]),
            record(SNOW, primary_direction="N"), record(SNOW, start_time=timezone.now()),
            record(SNOW + "Comment: Use caution."), record("US 81: Travel is not advised. Between US 24 and KS 9."),
            record("US 81: Roadway is completely covered with snow. Near KS 9."),
            record("US 81: Roadway is completely covered with snow. Between US 24 and KS 9 and KS 148."),
        ):
            self.assertIsNone(surface.parse(event), event.description)
