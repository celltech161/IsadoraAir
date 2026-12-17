"""What may end a warning: whole VTEC elements only (NWSI 10-1703), each for its own event and area, remembered across
polls, and never at the cost of another event that is still in effect."""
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


class AuthorityHarness(PollerHarness):
    def setUp(self):
        super().setUp()
        self.history_path = self.tmp / "nws_alert_history.json"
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
        return nws_alerts.beep_due(self.tmp, self.tmp / "alert.txt", at or NOW)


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
        self.assertEqual(len(nws_alerts.read_outputs(self.outputs_path)), 2)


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
            results.add(json.dumps(entries))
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

    def test_the_upgraded_event_does_not_come_back(self):
        first = self.storm()
        self.before()
        self.partial(self.upgrade(element("UPG", self.TROPICAL), element("NEW", self.HURRICANE)))
        for poll in (self.partial, self.partial, self.cycle, self.partial):
            self.assertNotIn(self.TROPICAL, self.areas(poll(first)))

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


class HistoryTests(AuthorityHarness):
    """B4: what NWS ended stays ended for every older message, in every later answer."""

    def original(self, **fields):
        return message("A", element("NEW"), sent=ago(30), **{"ugc": ["KSC143", "KSC169"], **fields})

    def cancel(self, *ugc, ident="C", minutes=10, **fields):
        return message(ident, element("CAN"), sent=ago(minutes), message_type="Cancel", ugc=list(ugc), **fields)

    def records(self):
        return json.loads(self.history_path.read_text())["messages"]

    def test_the_reviewed_reproducer(self):
        self.cycle(self.original())
        self.partial(self.cancel("KSC143"))
        for poll in (self.partial, self.partial, self.cycle, self.partial):
            self.assertEqual(self.areas(poll(self.original())), {"KTOP.TO.W.0001": ["KSC169"]})
            self.assertEqual([r["ugc"] for r in nws_alerts.read_outputs(self.outputs_path)], [["KSC169"]])
            self.assertTrue(self.beeping())

    def test_it_survives_a_restart(self):
        self.cycle(self.original())
        self.partial(self.cancel("KSC143"))
        spec = importlib.util.spec_from_file_location("nws_alerts_restarted", nws_alerts.__file__)
        fresh = importlib.util.module_from_spec(spec)
        with patch.dict("sys.modules", nws_alerts_restarted=fresh):
            spec.loader.exec_module(fresh)
            with patch.object(update_local_wx_data, "nws_alerts", fresh):
                self.assertEqual(self.areas(self.partial(self.original())), {"KTOP.TO.W.0001": ["KSC169"]})

    def test_a_full_cancellation_and_its_neighbours(self):
        other = message("O", element("NEW", "KTOP.TO.W.0002"), sent=ago(30), what="Second.", ugc=["KSC143"])
        self.cycle(self.original(), other)
        self.partial(self.cancel("KSC143", "KSC169"))
        for poll in (self.partial, self.cycle):
            self.assertEqual(self.areas(poll(self.original(), other)), {"KTOP.TO.W.0002": ["KSC143"]})

    def test_any_order_and_repetition_of_delivery_gives_the_same_result(self):
        messages = [self.original(), self.cancel("KSC143"),
                    message("E", element("CON"), sent=ago(5), ugc=["KSC169"], what="Continues.", message_type="Update")]
        results = set()
        for order in itertools.permutations(messages):
            for repeated in (order, order + order[:1]):
                self.forget()
                for m in repeated:
                    self.partial(m)
                results.add(json.dumps([(e["key"], e["ugc"], e["text"]) for e in self.partial()]))
        self.assertEqual(len(results), 1, results)

    def test_a_newer_message_restores_coverage(self):
        for action, event in (("EXA", "KTOP.TO.W.0001"), ("EXB", "KTOP.TO.W.0001"), ("NEW", "KTOP.TO.W.0003")):
            with self.subTest(action=action):
                self.forget()
                self.cycle(self.original())
                self.partial(self.cancel("KSC143"))
                again = message("R", element(action, event), sent=ago(2), ugc=["KSC143"], what="Again.")
                covered = {u for e in self.partial(again, self.original()) for u in e["ugc"]}
                self.assertEqual(covered, {"KSC143", "KSC169"})

    def test_a_newer_extension_replaces_and_keeps_replacing_the_original(self):
        longer = message("L", element("EXT"), sent=ago(5), ugc=["KSC143", "KSC169"], what="Longer.",
                         message_type="Update", expires=NOW + timedelta(hours=3))
        self.cycle(self.original())
        for poll in (self.cycle, self.partial):
            entry, = poll(longer, self.original())
            self.assertIn("Longer.", entry["text"])
        entry, = self.partial(self.original())
        self.assertEqual(entry["expires"], iso(NOW + timedelta(hours=3)))

    def test_an_older_message_cannot_outlive_a_shortened_warning(self):
        self.at(NOW)
        original = self.original(expires=NOW + timedelta(hours=3))
        shorter = message("S", element("EXT"), sent=ago(5), ugc=["KSC143", "KSC169"], what="Shorter.",
                          message_type="Update", expires=NOW + timedelta(minutes=20))
        self.cycle(original)
        self.assertEqual(len(self.cycle(shorter)), 1)
        self.at(NOW + timedelta(minutes=21))
        self.assertEqual(self.partial(original), [])
        self.assertFalse(self.beeping(NOW + timedelta(minutes=21)))

    def test_an_active_update_that_was_lost_locally_does_not_silence_the_original(self):
        update = message("S", element("CON"), sent=ago(5), ugc=["KSC143", "KSC169"], what="Updated.",
                         message_type="Update")
        self.cycle(update)
        self.snapshot_path.unlink()
        self.assertEqual(len(self.partial(self.original())), 1)

    def test_references_without_vtec(self):
        def fire(ident, minutes, **fields):
            return feature("Fire Warning", ident=ident, vtec=False, sent=ago(minutes),
                           **{"ugc": ["KSC143", "KSC169"], **fields})

        self.cycle(fire("A", 30), fire("Z", 30, what="Another fire."))
        self.partial(fire("B", 10, message_type="Cancel", references=["A"], ugc=["KSC143"]))
        for poll in (self.partial, self.cycle):
            self.assertEqual(self.areas(poll(fire("A", 30), fire("Z", 30, what="Another fire."))),
                             {"A": ["KSC169"], "Z": ["KSC143", "KSC169"]})

    def test_records_are_kept_long_enough_and_not_forever(self):
        cancels = [self.cancel("KSC143"), self.cancel("KSC169", ident="D", ends=NOW + timedelta(days=12)),
                   self.cancel("KSC161", ident="F", ends=NOW + timedelta(days=900))]
        replay = self.original(expires=NOW + timedelta(days=40))
        for days, kept, areas in ((6.9, "CDF", None), (7.1, "DF", ["KSC143"]), (11.9, "DF", ["KSC143"]),
                                  (12.1, "F", ["KSC143", "KSC169"]), (29.9, "F", ["KSC143", "KSC169"]),
                                  (30.1, "", ["KSC143", "KSC169"])):
            with self.subTest(days=days):
                self.at(NOW)
                self.forget()
                self.partial(*cancels)
                self.at(NOW + timedelta(days=days))
                self.partial()
                self.assertEqual("".join(sorted(r["id"] for r in self.records())), kept)
                self.assertEqual(self.areas(self.partial(replay)).get("KTOP.TO.W.0001"), areas)

    def test_the_number_of_records_is_limited(self):
        with patch.object(nws_alerts, "HISTORY_LIMIT", 3):
            self.partial(*(self.cancel("KSC143", ident=f"C{n}", minutes=20 - n) for n in range(6)))
        self.assertEqual([r["id"] for r in self.records()], ["C3", "C4", "C5"])

    def test_a_message_from_the_future_is_not_remembered(self):
        self.cycle(message("F", element("CAN"), sent=NOW + timedelta(days=300), message_type="Cancel", ugc=["KSC143"]))
        self.assertFalse(self.history_path.exists())

    def test_the_file_is_written_only_when_something_changed(self):
        self.cycle()
        self.assertFalse(self.history_path.exists())
        self.cycle(self.original())
        before = os.stat(self.history_path)
        self.cycle(self.original())
        self.partial()
        self.assertEqual((os.stat(self.history_path).st_ino, os.stat(self.history_path).st_mtime_ns),
                         (before.st_ino, before.st_mtime_ns))

    def test_a_damaged_history_never_costs_a_warning_and_is_rebuilt(self):
        self.cycle(self.original())
        self.partial(self.cancel("KSC143"))
        good = self.records()
        bad = [None, 3, "x", [], {}, dict(good[0], sent="soon"), dict(good[0], ugc="KSC143"), dict(good[0], closes=[1]),
               dict(good[0], id=None), dict(good[0], ended="no"), dict(good[0], ugc=[]), dict(good[0], events=["x"])]
        for name, content, revived in (
                ("empty", b"", True), ("cut off", b'{"schema": 1, "mess', True), ("not text", b"\xff\xfe", True),
                ("list", b"[]", True), ("other schema", b'{"schema": 2, "messages": []}', True),
                ("no list", b'{"schema": 1, "messages": {}}', True),
                ("bad records", json.dumps({"schema": 1, "messages": bad + good}).encode(), False)):
            with self.subTest(history=name):
                self.history_path.write_bytes(content)
                areas = self.areas(self.partial(self.original()))["KTOP.TO.W.0001"]
                self.assertEqual(areas, ["KSC143", "KSC169"] if revived else ["KSC169"])
                self.assertEqual(self.areas(self.partial(self.original(), self.cancel("KSC143"))),
                                 {"KTOP.TO.W.0001": ["KSC169"]})
                self.assertEqual(self.records(), good)

    def test_a_history_that_cannot_be_stored_holds_back_nothing(self):
        self.history_path.mkdir()
        self.addCleanup(lambda: self.history_path.exists() and self.history_path.rmdir())
        self.assertEqual(len(self.cycle(self.original())), 1)
        self.assertIs(self.status()["ok"], True)
        self.assertEqual(self.areas(self.partial(self.cancel("KSC143"))), {"KTOP.TO.W.0001": ["KSC169"]})

    def test_an_interrupted_publication_does_not_lose_the_ending(self):
        self.cycle(self.original())
        real = update_local_wx_data.write_json_atomic

        def failing(path, obj):
            if path == update_local_wx_data.WX_WATCHWARN_FILE:
                raise OSError("disk")
            return real(path, obj)
        with patch.object(update_local_wx_data, "write_json_atomic", failing):
            self.partial(self.cancel("KSC143"))
        self.assertEqual(self.snapshot()[0]["ugc"], ["KSC143", "KSC169"])
        self.assertEqual(self.areas(self.partial(self.original())), {"KTOP.TO.W.0001": ["KSC169"]})

    def test_the_first_polls_after_the_upgrade_from_r0165(self):
        entry, = self.cycle(self.original())
        legacy = [{k: entry[k] for k in ("event", "text", "text_core", "key", "expires", "ends")}]
        self.forget()
        self.snapshot_path.write_text(json.dumps(legacy))
        entries = self.partial(self.cancel("KSC143"), self.original())
        self.assertIn(["KSC169"], [e.get("ugc") for e in entries])
        self.assertEqual({(e["key"], e["text"]) for e in entries}, {(entry["key"], entry["text"])})
        self.assertEqual(self.areas(self.cycle(self.original())), {"KTOP.TO.W.0001": ["KSC169"]})


class ConsolidationTests(AuthorityHarness):
    """B1 (operator decision): identical wording may be spoken once; each event keeps its own authority."""

    def siblings(self, **watch):
        body = dict(phen="XH", what="Heat index up to 110.", instruction="Drink water.", sent=ago(5))
        return (feature("Extreme Heat Warning", ident="W", etn="0001", expires=NOW + timedelta(hours=1), **body),
                feature("Extreme Heat Watch", etn="0002", sig="A",
                        **{**body, "ident": "A", "expires": NOW + timedelta(hours=9), "ugc": ["KSC143"], **watch}))

    def events(self, entries):
        return [e["event"] for e in entries]

    def test_identical_wording_is_spoken_once_and_every_event_is_preserved(self):
        entry, = self.cycle(*self.siblings())
        other, = entry["absorbed"]
        self.assertEqual((entry["key"], entry["ugc"], entry["expires"]),
                         ("KTOP.XH.W.0001", ["KSC169"], iso(NOW + timedelta(hours=1))))
        self.assertEqual((other["key"], other["event"], other["ugc"], other["expires"]),
                         ("KTOP.XH.A.0002", "Extreme Heat Watch", ["KSC143"], iso(NOW + timedelta(hours=9))))
        self.assertEqual(entry["text"].count("Drink water"), 1)

    def test_different_instructions_are_both_spoken(self):
        entries = self.cycle(*self.siblings(instruction="Check on neighbors."))
        self.assertEqual(self.events(entries), ["Extreme Heat Warning", "Extreme Heat Watch"])
        self.assertIn("Drink water.", entries[0]["text"])
        self.assertIn("Check on neighbors.", entries[1]["text"])

    def test_each_event_is_cancelled_on_its_own(self):
        for cancelled, left in (("KTOP.XH.W.0001", "Extreme Heat Watch"), ("KTOP.XH.A.0002", "Extreme Heat Warning")):
            with self.subTest(cancelled=cancelled):
                self.forget()
                self.cycle(*self.siblings())
                entry, = self.partial(message("C", element("CAN", cancelled), message_type="Cancel", sent=ago(1),
                                              ugc=["KSC143", "KSC169"]))
                self.assertEqual((entry["event"], entry.get("absorbed")), (left, None))

    def test_each_event_is_extended_on_its_own(self):
        self.cycle(*self.siblings())
        entry, = self.partial(*self.siblings(ident="A2", action="EXT", message_type="Update", sent=ago(1),
                                             expires=NOW + timedelta(hours=20))[1:])
        self.assertEqual((entry["expires"], entry["absorbed"][0]["expires"]),
                         (iso(NOW + timedelta(hours=1)), iso(NOW + timedelta(hours=20))))

    def test_an_outage_does_not_silence_the_event_that_is_still_in_effect(self):
        self.at(NOW)
        self.cycle(*self.siblings(), message("O", element("NEW"), expires=NOW + timedelta(hours=5)))
        path = self.snapshot_path
        os.utime(path, (1_000_000_000, 1_000_000_000))
        before = path.read_bytes()
        self.at(NOW + timedelta(minutes=59))
        self.body(b"", 503)
        self.assertEqual(path.read_bytes(), before)                           # nothing has ended yet
        self.at(NOW + timedelta(minutes=61))
        for body, status in ((b"", 503), (b"{}", 200)):
            self.body(body, status)
            self.assertEqual(self.events(self.snapshot()), ["Tornado Warning", "Extreme Heat Watch"])
        self.assertEqual(path.stat().st_mtime, 1_000_000_000)                  # still the time of the last answer
        self.at(NOW + timedelta(hours=10))
        self.body(b"", 503)
        effective, _sources, _ = nws_alerts.wx_alert_state.effective_alerts(self.tmp, NOW + timedelta(hours=10),
                                                                            disabled=("amber",))
        self.assertEqual(effective, [])

    def test_three_events_hand_over_one_after_another(self):
        warning, watch = self.siblings()
        advisory = feature("Heat Warning", ident="B", etn="0003", phen="HT", what="Heat index up to 110.",
                           instruction="Drink water.", expires=NOW + timedelta(hours=4))
        self.at(NOW)
        self.assertEqual(len(self.cycle(warning, watch, advisory)), 1)
        seen = []
        for hours in (0.5, 2, 5, 10):
            self.at(NOW + timedelta(hours=hours))
            self.body(b"", 503)
            entry = nws_alerts.effective_entries(self.snapshot(), NOW + timedelta(hours=hours))
            seen.append([e["event"] for e in entry])
        self.assertEqual(seen[2:], [["Extreme Heat Watch"], []])
        self.assertTrue(seen[0] and seen[1])


class GeographicWordingTests(AuthorityHarness):
    """F (R1): only the generated opening sentence is left out of the comparison."""

    def plain(self, ident, event, description, **fields):
        f = message(ident, element("NEW", event), **{"sent": ago(5), "instruction": "Shelter now.", **fields})
        f["properties"]["description"] = description
        return f

    def test_a_different_first_sentence_is_spoken(self):
        entries = self.cycle(
            self.plain("W", "KTOP.TO.W.0001", "Confirmed tornado west of the river.", ugc=["KSC143"]),
            self.plain("E", "KTOP.TO.W.0002", "Confirmed tornado east of town.", ugc=["KSC169"]))
        self.assertEqual(len(entries), 2)
        spoken = " ".join(e["text"] for e in entries)
        self.assertIn("west of the river", spoken)
        self.assertIn("east of town", spoken)

    def test_a_different_place_after_the_opening_sentence_is_spoken(self):
        for field in ("what", "where"):
            with self.subTest(field=field):
                self.forget()
                self.assertEqual(len(self.cycle(
                    message("W", element("NEW"), sent=ago(5), ugc=["KSC143"], **{field: "West of the river."}),
                    message("E", element("NEW", "KTOP.TO.W.0002"), sent=ago(5), **{field: "East of town."}))), 2)

    def test_the_same_text_is_spoken_once(self):
        entry, = self.cycle(self.plain("W", "KTOP.TO.W.0001", "Confirmed tornado near Salina.", ugc=["KSC143"]),
                            self.plain("E", "KTOP.TO.W.0002", "Confirmed tornado near Salina.", ugc=["KSC169"]))
        self.assertEqual([e["key"] for e in nws_alerts.all_entries([entry])], ["KTOP.TO.W.0001", "KTOP.TO.W.0002"])

    def test_a_text_of_one_sentence_is_never_shared(self):
        marine = dict(event="Gale Warning", sent=ago(5))
        entries = []
        for ident, event in (("G1", "PAFC.GL.W.0001"), ("G2", "PAFC.GL.W.0002")):
            f = message(ident, element("NEW", event), **marine)
            f["properties"].update(description="", instruction="", headline="Gale Warning")
            entries.append(f)
        self.assertEqual(len(self.cycle(*entries)), 2)
        for text in ("Gale warning today.", "A Gale Warning is in effect.", "Gale warning"):
            self.assertEqual(update_local_wx_data._normalized_body_key({"event": "Gale Warning", "text": text}), "")

    def test_only_the_own_event_name_is_an_opening_sentence(self):
        key = update_local_wx_data._normalized_body_key
        self.assertEqual(key({"event": "Flood Watch", "text": "A Flood  Watch is in effect. Rain."}), "rain.")
        self.assertEqual(key({"event": "Ice Storm Warning", "text": "An Ice Storm Warning is in effect. Ice."}), "ice.")
        for text in ("A Flood Watch is in effect. Rain.", "The river is rising. Rain.", "A Tornado Watch is in effect."
                     " Rain."):
            self.assertEqual(key({"event": "Flood Warning", "text": text}), text.lower())


if __name__ == "__main__":
    unittest.main()
