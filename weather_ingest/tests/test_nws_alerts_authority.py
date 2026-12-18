"""What may end a warning: whole VTEC elements only (NWSI 10-1703), each for its own event and area, within an answer
and, in an incomplete answer, for the records of earlier answers -- never at the cost of another event that is still
in effect."""
import importlib.util
import itertools
import json
import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from weather_ingest.tests.nws_support import NOW, PollerHarness, feature, iso, nws_alerts, update_local_wx_data

SPAN = "261113T2200Z-261113T2345Z"


def ago(minutes):
    return NOW - timedelta(minutes=minutes)


def element(action, event="KTOP.TO.W.0001", span=SPAN, product_class="O"):
    return f"/{product_class}.{action}.{event}.{span}/"


def message(ident, *elements, event="Tornado Warning", raw=None, **fields):
    f = feature(event, ident=ident, **fields)
    f["properties"]["parameters"] = {"VTEC": list(elements) if raw is None else raw}
    return f


def timeless(value):
    """``value`` without the times a complete answer takes from the wall clock."""
    if isinstance(value, list):
        return [timeless(v) for v in value]
    if isinstance(value, dict):
        return {k: timeless(v) for k, v in value.items() if k not in ("evidence_at", "valid_until", "detail_until")}
    return value


class AuthorityHarness(PollerHarness):
    def setUp(self):
        super().setUp()
        self.snapshot_path = self.tmp / "active_watches_warnings.json"
        self.counties("KSC143", "KSC169")
        self.forget()

    def forget(self):
        """A station that has seen one answer, without alerts."""
        for path in self.tmp.iterdir():
            path.unlink()
        self.cycle()

    def both(self, *features):
        """The same messages in a complete and in a partial answer, in every order, each after the current state."""
        stored = {p: p.read_bytes() for p in self.tmp.iterdir()}
        for kind, poll in (("complete", self.cycle), ("partial", self.partial)):
            for order in itertools.permutations(features):
                self.forget()
                for path, content in stored.items():
                    path.write_bytes(content)
                yield kind, poll(*order)

    def areas(self, entries):
        return {e["key"]: e["ugc"] for e in entries}

    def beeping(self, at=None):
        return nws_alerts.beep_due(self.tmp, at or NOW)


class VtecElementTests(AuthorityHarness):
    """B2: an element that is not complete and valid is no authority for anything."""

    DAMAGED = {
        "cut off": "/O.{a}.KTOP.TO.W.0001.truncated", "no times": "/O.{a}.KTOP.TO.W.0001./",
        "prefix": "/O.{a}.KTOP.TO.W.0001.",
        "one time": "/O.{a}.KTOP.TO.W.0001.261113T2200Z/", "no final slash": "/O.{a}.KTOP.TO.W.0001." + SPAN,
        "no first slash": "O.{a}.KTOP.TO.W.0001." + SPAN + "/", "text after it": "/O.{a}.KTOP.TO.W.0001." + SPAN + "/x",
        "two in one": "/O.{a}.KTOP.TO.W.0001." + SPAN + "/ /O.NEW.KTOP.TO.W.0002." + SPAN + "/",
        "month 13": "/O.{a}.KTOP.TO.W.0001.261313T2200Z-261313T2345Z/",
        "hour 25": "/O.{a}.KTOP.TO.W.0001.261113T2500Z-261113T2345Z/",
        "no Z": "/O.{a}.KTOP.TO.W.0001.261113T2200-261113T2345/",
        "half zero": "/O.{a}.KTOP.TO.W.0001.000000T0100Z-261113T2345Z/",
        "short number": "/O.{a}.KTOP.TO.W.001." + SPAN + "/", "significance": "/O.{a}.KTOP.TO.Q.0001." + SPAN + "/",
        "lower case": "/O.{a}.ktop.to.w.0001." + SPAN + "/",
        "other digits": "/O.{a}.KTOP.TO.W.\u0660\u0660\u0660\u0661." + SPAN + "/",
        "not text": None, "a list": ["x"], "empty": "",
    }

    def warned(self):
        self.forget()
        self.cycle(message("A", element("NEW"), sent=ago(30), expires=NOW + timedelta(minutes=30)))

    def test_the_reviewed_reproducer(self):
        self.at(NOW)
        self.warned()
        entries = self.partial(message("B", "/O.CAN.KTOP.TO.W.0001.truncated", message_type="Update", sent=ago(1)))
        self.assertEqual(list(self.areas(entries)), ["KTOP.TO.W.0001"])
        self.assertTrue(self.beeping())
        self.assertFalse(self.beeping(NOW + timedelta(minutes=30)))           # its own end still applies
        self.at(NOW + timedelta(minutes=31))
        self.assertEqual(self.partial(), [])

    def test_no_damaged_ending_removes_a_warning(self):
        for (name, template), action, message_type in itertools.product(
                self.DAMAGED.items(), ("CAN", "EXP", "UPG"), ("Alert", "Update", "Cancel")):
            with self.subTest(element=name, action=action, message_type=message_type):
                value = template.format(a=action) if isinstance(template, str) else template
                self.warned()
                for kind, entries in self.both(message("B", value, message_type=message_type, sent=ago(1))):
                    self.assertIn("KTOP.TO.W.0001", self.areas(entries), kind)
                    self.assertTrue(self.beeping())
                    self.assertEqual((self.status()["ok"], self.status()["kind"]), (False, "partial"))

    def test_vtec_that_is_not_a_list_is_damaged_not_absent(self):
        for raw in ("", element("CAN"), {}, 0, False, {"0": element("CAN")}):
            with self.subTest(vtec=raw):
                self.warned()
                self.assertIn("KTOP.TO.W.0001", self.areas(self.cycle(message("B", raw=raw, sent=ago(1)))))
                self.assertIs(self.status()["ok"], False)

    def test_complete_endings_still_end_it(self):
        for action, span in itertools.product(("CAN", "EXP", "UPG"), (
                SPAN, "000000T0000Z-261113T2345Z", "261113T2200Z-000000T0000Z", "000000T0000Z-000000T0000Z",
                "261114T0600Z-261113T2345Z")):                # NWS really sends a begin after the end at times
            with self.subTest(action=action, span=span):
                self.warned()
                for _kind, entries in self.both(message("B", element(action, span=span), sent=ago(1),
                                                        message_type="Update")):
                    self.assertEqual(entries, [])
                    self.assertFalse(self.beeping())

    def test_a_damaged_ending_is_not_announced_as_a_warning(self):
        self.assertEqual(self.cycle(message("B", "/O.CAN.KTOP.TO.W.0001.truncated", message_type="Update")), [])
        self.assertEqual(len(self.cycle(message("C", "/O.NEW.KTOP.TO.W.0001.truncated"))), 1)

    def test_each_element_counts_for_itself(self):
        for elements in itertools.permutations([element("CAN"), "/O.CAN.KTOP.TO.W.0002.truncated"]):
            with self.subTest(elements=elements):
                self.forget()
                self.cycle(message("A", element("NEW"), sent=ago(30)),
                           message("B", element("NEW", "KTOP.TO.W.0002"), sent=ago(30), what="Second."))
                for kind, entries in self.both(message("C", *elements, message_type="Update", sent=ago(1))):
                    self.assertEqual(list(self.areas(entries)), ["KTOP.TO.W.0002"], kind)

    def test_a_cap_cancellation_that_names_its_message_needs_no_vtec(self):
        damaged = "/O.CAN.KTOP.TO.W.0001.truncated"
        for message_type, references, expected in (("Cancel", ["A"], []), ("Cancel", ["other"], ["KTOP.TO.W.0001"]),
                                                   ("Update", ["A"], ["KTOP.TO.W.0001"])):
            with self.subTest(message_type=message_type, references=references):
                self.warned()
                for _kind, entries in self.both(message("B", damaged, message_type=message_type, references=references,
                                                        sent=ago(1))):
                    self.assertEqual(list(self.areas(entries)), expected)

    def test_a_cancel_that_declares_the_event_in_effect_needs_the_reference(self):
        for references, expected in (((), ["KTOP.TO.W.0001"]), (("A",), [])):
            with self.subTest(references=references):
                self.warned()
                self.assertEqual(list(self.areas(self.partial(message(
                    "B", element("CON"), message_type="Cancel", references=references, sent=ago(1))))), expected)

    def test_a_routine_element_is_no_event(self):
        routine = element("ROU", "KTOP.HY.S.0000", "000000T0000Z-000000T0000Z")
        self.cycle(*(message(i, routine, event="Flood Statement", headline=f"Gauge {i}.", sent=ago(n))
                     for n, i in enumerate("AB", 1)))
        self.assertIs(self.status()["ok"], True)
        self.assertEqual(len(self.snapshot()), 2)


class SeveralEventsTests(AuthorityHarness):
    """B5: one message can end one event and start another (NWSI 10-1703, 3.1 and 3.2)."""

    TROPICAL, WATCH, HURRICANE = "KLIX.TR.W.0001", "KLIX.HU.A.0001", "KLIX.HU.W.0001"
    AREAS = dict(ugc=["KSC143", "KSC169"], same=["020143", "020169"])

    def storm(self):
        return message("T", element("NEW", self.TROPICAL), event="Tropical Storm Warning", sent=ago(60), what="Storm.",
                       **self.AREAS)

    def before(self):
        self.forget()
        return self.cycle(
            self.storm(),
            message("H", element("NEW", self.WATCH), event="Hurricane Watch", sent=ago(60), what="Watch.",
                    **self.AREAS),
            message("O", element("NEW"), sent=ago(60), what="Tornado.", **self.AREAS))

    def upgrade(self, *elements, **fields):
        return message("U", *elements, event="Hurricane Warning", sent=ago(5), what="Hurricane.", message_type="Update",
                       **{**self.AREAS, **fields})

    def test_an_upgrade_ends_the_old_event_in_any_order_of_elements_and_messages(self):
        old = self.storm()
        for elements in itertools.permutations([element("UPG", self.TROPICAL), element("NEW", self.HURRICANE)]):
            self.before()
            for kind, entries in self.both(self.upgrade(*elements), old):
                with self.subTest(elements=elements, kind=kind):
                    areas = self.areas(entries)
                    self.assertNotIn(self.TROPICAL, areas)
                    self.assertEqual(areas[self.HURRICANE], ["KSC143", "KSC169"])
                    self.assertEqual(len(entries), 3 if kind == "partial" else 1)     # nothing unrelated is lost

    def test_several_events_upgraded_into_one(self):
        results = set()
        for elements in itertools.permutations([element("UPG", self.TROPICAL), element("UPG", self.WATCH),
                                                element("NEW", self.HURRICANE)]):
            self.before()
            entries = self.partial(self.upgrade(*elements))
            self.assertEqual(sorted(self.areas(entries)), [self.HURRICANE, "KTOP.TO.W.0001"])
            # Each before() is a complete answer at its own wall-clock time: only that time may differ.
            results.add(json.dumps(timeless(entries)))
        self.assertEqual(len(results), 1)

    def test_every_documented_pair(self):
        for first, second in itertools.product(("UPG", "CAN"), ("NEW", "EXA", "EXB", "CON", "COR", "EXT")):
            with self.subTest(pair=(first, second)):
                self.before()
                entries = self.partial(self.upgrade(element(first, self.TROPICAL), element(second, self.HURRICANE)))
                self.assertEqual(sorted(self.areas(entries)), [self.WATCH, self.HURRICANE, "KTOP.TO.W.0001"])

    def test_only_the_upgraded_area_changes(self):
        self.before()
        entries = self.partial(self.upgrade(element("UPG", self.TROPICAL), element("NEW", self.HURRICANE),
                                            ugc=["KSC169"], same=["020169"]))
        self.assertEqual(self.areas(entries), {
            self.HURRICANE: ["KSC169"], self.TROPICAL: ["KSC143"], self.WATCH: ["KSC143", "KSC169"],
            "KTOP.TO.W.0001": ["KSC143", "KSC169"]})

    def test_the_upgraded_event_stays_ended_in_later_incomplete_answers(self):
        self.before()
        self.partial(self.upgrade(element("UPG", self.TROPICAL), element("NEW", self.HURRICANE)))
        for poll in (self.partial, self.partial):
            self.assertNotIn(self.TROPICAL, self.areas(poll()))

    def test_an_unreadable_replacement_does_not_end_the_old_event(self):
        damaged = "/O.NEW.KLIX.HU.W.0001.trunc"
        for elements, kept in (([element("UPG", self.TROPICAL), damaged], True),
                               ([element("UPG", self.TROPICAL), element("NEW", self.HURRICANE), damaged], False),
                               ([element("UPG", self.TROPICAL), "/O.CAN.KTOP.TO.W.0001.trunc"], False),
                               ([element("UPG", self.TROPICAL)], False),
                               ([element("CAN", self.TROPICAL), damaged], False)):      # complete on its own
            for order in itertools.permutations(elements):
                with self.subTest(elements=order):
                    self.before()
                    areas = self.areas(self.partial(self.upgrade(*order)))
                    self.assertEqual(self.TROPICAL in areas, kept)
                    self.assertIn("KTOP.TO.W.0001", areas)

    def test_contradictory_actions_for_one_event_keep_it(self):
        self.before()
        for elements in itertools.permutations([element("CAN", self.TROPICAL), element("CON", self.TROPICAL)]):
            self.assertIn(self.TROPICAL, self.areas(self.partial(message(
                "X", *elements, event="Tropical Storm Warning", what="Still a storm.", sent=ago(5),
                message_type="Update", **self.AREAS))))

    def test_a_message_about_two_events_stays_until_both_have_ended(self):
        for order in itertools.permutations([element("CON", self.TROPICAL), element("NEW", self.WATCH)]):
            self.forget()
            entry, = self.cycle(message("T", *order, event="Tropical Storm Warning", sent=ago(60), **self.AREAS))
            self.assertEqual(entry["key"], self.TROPICAL)                     # the one its event name states
            self.partial(message("C1", element("CAN", self.TROPICAL), sent=ago(9), message_type="Update", **self.AREAS))
            self.assertEqual(len(self.partial()), 1)
            self.assertEqual(self.partial(message("C2", element("CAN", self.WATCH), sent=ago(8),
                                                  message_type="Update", **self.AREAS)), [])


BOTH = ["KSC143", "KSC169"]
KEY = "KTOP.TO.W.0001"


def original(**fields):
    return message("A", element("NEW"), **{"sent": ago(30), "ugc": BOTH, "expires": NOW + timedelta(hours=3), **fields})


def cancel(*ugc, **fields):
    return message("C", element("CAN"), **{"sent": ago(10), "message_type": "Cancel", "ugc": list(ugc), **fields})


class SuppliedVtecTests(AuthorityHarness):
    """C (R2): absent, valid and invalid VTEC are three different things."""

    def test_supplied_but_empty_vtec_is_invalid(self):
        for raw, event, message_type in itertools.product(
                (None, [], [None], "", [[]]), ("Tornado Warning", "Special Weather Statement"), ("Update", "Alert")):
            with self.subTest(vtec=raw, event=event, message_type=message_type):
                self.forget()
                self.cycle(original())
                f = message("B", event=event, sent=ago(1), message_type=message_type, references=["A"], ugc=BOTH)
                f["properties"]["parameters"]["VTEC"] = raw
                self.assertIn(KEY, self.areas(self.partial(f)))
                self.assertTrue(self.beeping())
                self.assertIs(self.status()["ok"], False)

    def test_invalid_parameters_are_not_absent_parameters(self):
        for parameters in (None, [], "x"):
            with self.subTest(parameters=parameters):
                self.forget()
                self.cycle(original())
                f = message("B", sent=ago(1), message_type="Update", references=["A"], ugc=BOTH)
                f["properties"]["parameters"] = parameters
                self.cycle(f)
                self.assertIs(self.status()["ok"], False)
                self.assertIn(KEY, self.areas(self.snapshot()))

    def test_an_update_without_vtec_replaces_only_the_same_kind_of_alert(self):
        for event, message_type, kept in (("Special Weather Statement", "Update", True), ("Tornado Warning", "Update",
                                          False), ("Special Weather Statement", "Cancel", False)):
            with self.subTest(event=event, message_type=message_type):
                self.forget()
                self.cycle(original())
                entries = self.partial(feature(event, ident="B", vtec=False, sent=ago(1), message_type=message_type,
                                               references=["A"], ugc=BOTH, what="Other."))
                self.assertEqual(KEY in self.areas(entries), kept)

    def test_a_reference_does_not_carry_over_to_another_event(self):
        self.cycle(original())
        other = message("B", element("NEW", "KTOP.SV.W.0007"), event="Severe Thunderstorm Warning", sent=ago(1),
                        message_type="Update", references=["A"], ugc=BOTH, what="Hail.")
        self.assertEqual(set(self.areas(self.partial(other))), {KEY, "KTOP.SV.W.0007"})
