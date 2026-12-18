"""Segment-aware reconciliation: which alerts an NWS answer leaves in effect, and for which areas."""
import itertools
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from isadoraair import wx_alert_state
from weather_ingest.tests.nws_support import (
    NOW, WRJE_COUNTIES, PollerHarness, feature, fixture, iso, nws_alerts, update_local_wx_data,
)

LEGACY_FIELDS = ("event", "text", "text_core", "key", "expires", "ends")


def legacy_view(entries):
    return [{k: e[k] for k in LEGACY_FIELDS} for e in entries]


def spoken(entries):
    """The entries with spoken text (the snapshot also lists the types that are only mentioned or beep)."""
    return [e for e in entries if e.get("text")]


def by_key(entries):
    return sorted(legacy_view(spoken(entries)), key=lambda e: (e["key"], e["text"]))


def bodies(entries):
    """``[(key, what is said after the opening)]``: r0165 opened with "A <event> is in effect."; iWeather opens with
    the event, this station's areas and the end, and keeps the rest as ``description``."""
    result = []
    for e in spoken(entries):
        if "description" in e:
            assert e["text"].endswith(" " + e["description"]), e["text"]
            assert e["text"].startswith(f"{'An' if e['event'][0] in 'AEIOU' else 'A'} {e['event']} is in effect"), e
            result.append((e["key"], r0165_times(e["description"])))
        else:
            declaration = f"{'An' if e['event'][0] in 'AEIOU' else 'A'} {e['event']} is in effect. "
            assert e["text"].startswith(declaration), e["text"]
            result.append((e["key"], r0165_times(e["text"][len(declaration):])))
    return sorted(result)


def r0165_times(text):
    """Compare the legacy wording independently of the intentional spoken time-zone improvement."""
    text = update_local_wx_data.normalize_times_for_tts(text)
    zones = update_local_wx_data._SPOKEN_TIME_ZONES
    text = re.sub(r"\b(?:" + "|".join(zones) + "|" + "|".join(zones.values()) + r")\b", "", text)
    return re.sub(r"\s+([,.;:])", r"\1", " ".join(text.split()))


def fingerprint(entries, at):
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "active_watches_warnings.json").write_text(json.dumps(entries))
        (Path(d) / "active_amber_alerts.json").write_text("[]")
        return wx_alert_state.content_fingerprint(wx_alert_state.full_items(wx_alert_state.effective_alerts(Path(d), at)[0]))


def ago(minutes):
    return NOW - timedelta(minutes=minutes)


class R0165EquivalenceTests(PollerHarness):
    """Recorded answers whose events have one message each: what r0165 made of them.  The order is now the station's
    alert type order with the home county first (iWeather), so only the spoken content is compared here; that a new
    order alone is not announced again is the coordinator's part."""

    def test_snapshot_key_and_text_are_identical(self):
        recorded = fixture("recorded_answers.json")
        self.at(recorded["at"])
        self.assertGreaterEqual(len(recorded["cases"]), 10)
        for case in recorded["cases"]:
            with self.subTest(county=case["county"]):
                self.counties(case["county"], source="legacy")
                entries = self.cycle(*case["features"])
                self.assertEqual(bodies(entries), bodies(case["r0165_entries"]))
                self.assertIs(self.status()["ok"], True)
                self.assertTrue(all(case["county"] in e["areas"] for e in entries))

    def test_an_r0165_snapshot_is_replaced_by_the_same_spoken_content(self):
        recorded = fixture("recorded_answers.json")
        for case in recorded["cases"]:
            (self.tmp / "active_watches_warnings.json").write_text(json.dumps(case["r0165_entries"]))
            self.at(recorded["at"])
            self.counties(case["county"], source="legacy")
            self.assertEqual(bodies(self.cycle(*case["features"])), bodies(case["r0165_entries"]))


class SegmentTests(PollerHarness):
    def test_both_parts_of_a_real_two_state_warning_are_kept_in_any_order(self):
        features = fixture("two_state_winter_storm.json")["features"]
        self.at("2026-12-17T18:25:00+00:00")
        self.counties("WAC007", "IDC017")
        entries = self.cycle(*features)
        self.assertEqual([e["key"] for e in entries], ["KOTX.WS.W.0009"] * 2)
        self.assertEqual(len({e["text"] for e in entries}), 2)
        self.assertEqual(sorted(c for e in entries for c in e["areas"]), ["IDC017", "WAC007"])
        self.assertEqual(self.cycle(*features[::-1]), entries)

    def test_segments_with_same_text_and_different_ends_keep_independent_deadlines(self):
        self.at(NOW)
        early, late = NOW + timedelta(hours=1), NOW + timedelta(hours=5)
        a = feature(ident="A", ugc=["KSC169"], same=["020169"], expires=early, ends=early)
        b = feature(ident="B", ugc=["KSC143"], same=["020143"], expires=late, ends=late)
        self.counties("KSC143", "KSC169")
        entries = self.cycle(a, b)
        self.assertEqual([(e["areas"], e["ends"]) for e in entries],
                         [(["KSC143"], iso(late)), (["KSC169"], iso(early))])
        self.assertEqual(entries, self.cycle(b, a))
        for e, deadline, county in zip(entries, (late, early), ("Ottawa", "Saline")):
            opening = f"for {county} County until {update_local_wx_data._spoken_end(iso(deadline), NOW)}."
            self.assertIn(opening, e["text"])
            self.assertIn(opening, e["reminder"])
        (self.tmp / "active_amber_alerts.json").write_text("[]")
        active, _, _ = wx_alert_state.effective_alerts(self.tmp, NOW)
        self.assertEqual(len([e for e in active if e["text"]]), 2)
        lines = nws_alerts.routine_lines(nws_alerts.DESCRIPTIONS, entries, NOW)
        self.assertEqual(len(lines), 2)
        self.assertEqual(sum("Tornado." in line for line in lines), 1)
        self.assertIn("Saline County until", lines[1])
        later = NOW + timedelta(hours=2)
        active, _, _ = wx_alert_state.effective_alerts(self.tmp, later)
        self.assertEqual(len(active), 1)
        self.assertIn("Ottawa County until", active[0]["text"])
        self.assertNotIn("for Saline", active[0]["reminder"])
        self.assertEqual(nws_alerts.current_headlines(entries, later), [entries[0]["reminder"]])
        self.at(NOW + timedelta(hours=2))
        after, = self.cycle(a, b)                                   # the first part has ended
        self.assertEqual(after["areas"], ["KSC143"])
        self.assertIn("for Ottawa County until", after["text"])

    def test_segments_with_same_text_and_same_deadlines_consolidate(self):
        self.at(NOW)
        end = NOW + timedelta(hours=2)
        self.counties("KSC143", "KSC169")
        a = feature(ident="A", ugc=["KSC169"], same=["020169"], expires=end, ends=end)
        b = feature(ident="B", ugc=["KSC143"], same=["020143"], expires=end, ends=end)
        entry, = self.cycle(a, b)
        self.assertEqual(entry["areas"], ["KSC143", "KSC169"])
        self.assertEqual(entry["ids"], ["A", "B"])
        self.assertEqual(entry["valid_until"], wx_alert_state.format_ts(end))

    def test_different_instructions_are_different_spoken_text(self):
        a = feature(ident="A", ugc=["KSC169"], instruction="Take shelter now.")
        b = feature(ident="B", ugc=["KSC143"], instruction="Stay indoors.")
        self.assertEqual(len(self.cycle(a, b)), 2)

    def test_one_alert_for_several_counties_is_one_entry(self):
        self.counties("KSC169", "KSC143", "MOC021")
        entry, = self.cycle(feature(ugc=["KSC143", "KSC169"], same=["020143", "020169"]))
        self.assertEqual((entry["areas"], entry["ugc"]), (["KSC143", "KSC169"], ["KSC143", "KSC169"]))

    def test_the_same_type_for_different_storms_stays_separate(self):
        entries = self.cycle(feature(etn="0041", what="Tornado near Minneapolis."),
                             feature(etn="0042", what="Tornado near Salina."))
        self.assertEqual([e["key"] for e in entries], ["KTOP.TO.W.0041", "KTOP.TO.W.0042"])

    def test_a_zone_based_alert_finds_its_counties_through_same_codes(self):
        self.counties("KSC143", "KSC169")
        entry, = self.cycle(feature("Winter Storm Warning", phen="WS", ugc=["KSZ034"], same=["020143"]))
        self.assertEqual((entry["ugc"], entry["areas"]), (["KSZ034"], ["KSC143"]))

    def test_every_order_of_feed_and_counties_gives_the_same_bytes(self):
        features = [
            feature(ident="A", ugc=["KSC169"], where="Saline County."),
            feature(ident="B", ugc=["KSC143"], where="Ottawa County."),
            feature(ident="C", etn="0050", ugc=["MOC021"], where="Buchanan County.", sent=ago(9)),
            feature(ident="D", etn="0050", ugc=["MOC021"], where="St. Joseph.", sent=ago(3), references=["C"]),
        ]
        results = set()
        self.at(NOW)
        for order in itertools.permutations(features):
            for counties in (["KSC143", "KSC169", "MOC021"], ["KSC143", "MOC021", "KSC169"]):   # the same home
                self.counties(*counties)
                self.cycle(*order)
                results.add((self.tmp / "active_watches_warnings.json").read_bytes() +
                            (self.tmp / "warn.txt").read_bytes())
        self.assertEqual(len(results), 1)

    def test_a_repeated_message_is_one_message(self):
        one = feature(ident="A", ugc=["KSC143", "KSC169"], same=["020143", "020169"])
        again = feature(ident="A", ugc=["KSC169", "KSC143"], same=["020169", "020143"])   # only list order differs
        entry, = self.cycle(one, again)
        self.assertEqual(len(entry["segments"]), 1)
        self.assertIs(self.status()["ok"], True)


class ReplacementTests(PollerHarness):
    """What replaces or ends an alert, and where."""

    def test_an_update_replaces_the_older_message_where_both_apply(self):
        old = feature(ident="A", sent=ago(20), what="Old.")
        new = feature(ident="B", sent=ago(2), what="New.")                 # no reference: usual in real data
        entry, = self.cycle(old, new)
        self.assertIn("New.", entry["text"])

    def test_an_update_for_fewer_counties_leaves_the_rest_under_the_original(self):
        self.counties("KSC143", "KSC169")
        old = feature(ident="A", sent=ago(20), what="Old.", ugc=["KSC143", "KSC169"])
        new = feature(ident="B", sent=ago(2), what="New.", ugc=["KSC169"], references=["A"])
        self.assertEqual({("Old." in e["text"], tuple(e["ugc"])) for e in self.cycle(old, new)},
                         {(True, ("KSC143",)), (False, ("KSC169",))})

    def test_cancel_for_one_county_and_continue_for_another_in_either_order(self):
        cancel = feature(ident="C", action="CAN", message_type="Cancel", ugc=["KSC169"])
        go_on = feature(ident="D", action="CON", message_type="Update", ugc=["KSC143"])
        for order in ((cancel, go_on), (go_on, cancel)):
            entry, = self.cycle(*order)
            self.assertEqual(entry["ugc"], ["KSC143"])

    def test_cancelling_one_forecast_zone_keeps_the_rest_of_the_county(self):
        """King County, Washington, holds several forecast zones with one SAME code."""
        zones = dict(phen="WS", event="Winter Storm Warning", same=["053033"])
        warning = feature(ident="A", sent=ago(60), ugc=["WAZ315", "WAZ316"], **zones)
        cancel = feature(ident="B", sent=ago(1), ugc=["WAZ315"], action="CAN", message_type="Cancel",
                         references=["A"], **zones)
        self.counties("WAC033")
        entry, = self.cycle(warning, cancel)
        self.assertEqual((entry["ugc"], entry["areas"]), (["WAZ316"], ["WAC033"]))

    def test_what_is_left_of_an_alert_outside_the_monitored_counties_is_not_announced(self):
        """As r0165 did for one county: the cancelled county's station stops, its neighbour's does not."""
        warning = feature(ident="A", sent=ago(60), ugc=["KSC143", "KSC169"])
        cancel = feature(ident="B", sent=ago(1), ugc=["KSC143"], action="CAN", message_type="Cancel")
        for county, expected in (("KSC143", 0), ("KSC169", 1)):
            self.counties(county)
            self.assertEqual(len(self.cycle(warning, cancel)), expected, county)

    def test_remaining_zones_of_another_state_do_not_keep_a_county(self):
        zones = dict(phen="WS", event="Winter Storm Warning")
        warning = feature(ident="A", sent=ago(60), ugc=["MOZ020", "KSZ102"], same=["029021", "020043"], **zones)
        cancel = feature(ident="B", sent=ago(1), ugc=["MOZ020"], same=["029021"], action="CAN",
                         message_type="Cancel", **zones)
        for county, expected in (("MOC021", 0), ("KSC043", 1)):
            self.counties(county)
            self.assertEqual(len(self.cycle(warning, cancel)), expected, county)

    def test_an_out_of_order_or_older_cancel_ends_nothing(self):
        cancel = feature(ident="A", sent=ago(30), action="CAN", message_type="Cancel")
        self.assertEqual(len(self.cycle(feature(ident="B", sent=ago(5)), cancel)), 1)

    def test_a_test_message_neither_airs_nor_ends_a_real_alert(self):
        real = feature(ident="A", sent=ago(30))
        for label, fake in (("status", feature(ident="B", status="Test", message_type="Cancel", action="CAN")),
                            ("product class", feature(ident="C", product_class="T", action="CAN"))):
            with self.subTest(label):
                self.assertEqual(len(self.cycle(real, fake)), 1)

    def test_a_test_warning_is_never_worded_or_beeped(self):
        """r0165 put the headline of a Test message into the temperature announcement."""
        self.cycle(feature(status="Test"))
        self.assertEqual((self.tmp / "warn.txt").read_text(), "")
        self.assertFalse((self.tmp / "alert.txt").exists())

    def test_references_do_not_end_a_different_vtec_event(self):
        a = feature(ident="A", etn="0001", sent=ago(30))
        b = feature(ident="B", etn="0002", sent=ago(1), references=["A"], what="Another tornado.")
        self.assertEqual(len(self.cycle(a, b)), 2)

    def test_equally_old_cancel_and_warning_for_one_area_keep_the_warning_and_are_reported(self):
        a = feature(ident="A", sent=ago(5))
        b = feature(ident="B", sent=ago(5), action="CAN", message_type="Cancel")
        for order in ((a, b), (b, a)):
            self.assertEqual(len(self.cycle(*order)), 1)
            self.assertEqual(self.status()["kind"], "partial")

    def test_one_message_id_with_two_contents_keeps_both_and_ends_nothing(self):
        self.cycle(feature(ident="OLD", sent=ago(50), what="Earlier."))
        a = feature(ident="X", sent=ago(5), what="One.")
        b = feature(ident="X", sent=ago(5), what="Two.")
        c = feature(ident="X", sent=ago(5), action="CAN", message_type="Cancel")
        texts = " ".join(e["text"] for e in self.cycle(a, b, c))
        for expected in ("One.", "Two.", "Earlier."):
            self.assertIn(expected, texts)
        self.assertEqual(self.status()["kind"], "partial")
        self.assertIn("different contents", self.status()["error"])

    def test_circular_references_do_not_erase_both_alerts(self):
        a = feature(ident="A", vtec=False, event="Fire Warning", references=["B"])
        b = feature(ident="B", vtec=False, event="Fire Warning", references=["A"], what="Second fire.")
        self.assertEqual(len(self.cycle(a, b)), 2)


class SiblingTests(PollerHarness):
    """Different events with one spoken body (e.g. Extreme Heat Warning and Watch)."""

    def siblings(self):
        body = dict(phen="XH", what="Heat index up to 110.", instruction="Drink water.")
        return (feature("Extreme Heat Warning", ident="W", etn="0001", expires=NOW + timedelta(hours=1), **body),
                feature("Extreme Heat Watch", ident="A", etn="0002", sig="A", expires=NOW + timedelta(hours=9), **body))

    def test_the_more_severe_event_speaks_and_the_other_is_preserved(self):
        for order in (self.siblings(), self.siblings()[::-1]):
            entries = self.cycle(*order)
            self.assertEqual([(e["event"], e["key"], e["expires"]) for e in entries],
                             [("Extreme Heat Warning", "KTOP.XH.W.0001", iso(NOW + timedelta(hours=1))),
                              ("Extreme Heat Watch", "KTOP.XH.A.0002", iso(NOW + timedelta(hours=9)))])
            entry, = nws_alerts.effective_entries(entries, NOW)              # the words are spoken once
            self.assertEqual(entry["event"], "Extreme Heat Warning")
            entry, = nws_alerts.effective_entries(entries, NOW + timedelta(hours=2))
            self.assertEqual(entry["event"], "Extreme Heat Watch")

    def test_the_preserved_event_returns_when_the_first_ends_in_a_partial_answer(self):
        self.cycle(*self.siblings())
        self.at(NOW + timedelta(hours=2))
        entry, = self.partial()
        self.assertEqual(entry["event"], "Extreme Heat Watch")


class WithoutVtecTests(PollerHarness):
    """Warnings without an event number, e.g. Fire Warning or Civil Danger Warning."""

    def fire(self, ident, **kwargs):
        return feature("Fire Warning", vtec=False, ident=ident, **kwargs)

    def test_equal_sender_name_and_text_do_not_make_one_event(self):
        self.counties("KSC143", "KSC169")
        a, b = self.fire("A", ugc=["KSC143"]), self.fire("B", ugc=["KSC169"])
        entries = self.cycle(a, b)
        self.assertEqual([e["key"] for e in entries], ["A", "B"])
        self.assertEqual(entries[0]["description"], entries[1]["description"])

    def test_the_key_of_an_active_r0165_alert_is_kept_through_the_upgrade_and_its_updates(self):
        first = self.fire("A", sent=ago(30))
        legacy = legacy_view(self.cycle(first))
        self.assertEqual(legacy[0]["key"], "A")                          # what r0165 stored
        (self.tmp / "active_watches_warnings.json").write_text(json.dumps(legacy))
        before = fingerprint(legacy, NOW)
        for features in ((first,), (self.fire("B", sent=ago(9), references=["A"]),),
                         (self.fire("C", sent=ago(1), references=["B", "A"]),)):
            self.assertEqual(fingerprint(self.cycle(*features), NOW), before)

    def test_an_r0165_alert_that_was_already_an_update_keeps_its_own_key(self):
        update = self.fire("B", references=["A"])
        legacy = [dict(legacy_view(self.cycle(update))[0], key="B")]
        (self.tmp / "active_watches_warnings.json").write_text(json.dumps(legacy))
        self.assertEqual(fingerprint(self.cycle(update), NOW), fingerprint(legacy, NOW))

    def test_changed_text_under_the_same_key_is_a_content_change(self):
        one = self.cycle(self.fire("A", sent=ago(9)))
        two = self.cycle(self.fire("B", sent=ago(1), references=["A"], what="The fire has spread."))
        self.assertEqual(one[0]["key"], two[0]["key"])
        self.assertNotEqual(fingerprint(one, NOW), fingerprint(two, NOW))

    def test_an_unreferenced_reissue_replaces_nothing(self):
        self.assertEqual(len(self.cycle(self.fire("A", sent=ago(9)), self.fire("B", sent=ago(1)))), 2)

    def test_a_referencing_cancel_ends_it(self):
        self.assertEqual(self.cycle(self.fire("A", sent=ago(9)),
                                    self.fire("B", sent=ago(1), references=["A"], message_type="Cancel")), [])


class PartialAnswerTests(PollerHarness):
    """An imperfect answer may add alerts; only valid evidence or their own end removes earlier ones."""

    def broken(self, **changes):
        bad = feature(ident="BAD", etn="0099", what="Unclear.")
        bad["properties"].update(changes)
        return bad

    def test_each_kind_of_damaged_record_keeps_earlier_alerts_and_adds_new_ones(self):
        earlier, new = feature(ident="E", etn="0001", what="Earlier."), feature(ident="N", etn="0002", what="New.")
        damaged = {
            "no properties": {"type": "Feature"}, "not an object": "x", "no event": self.broken(event=None),
            "no id": self.broken(id=None), "no sent": self.broken(sent=None), "naive sent": self.broken(
                sent="2026-12-17T10:00:00"), "no expires": self.broken(expires=None), "bad ends": self.broken(ends="soon"),
            "no geocode": self.broken(geocode=None), "bad area code": self.broken(geocode={"UGC": ["KSC143", "x"]}),
            "unknown status": self.broken(status="?"), "no message type": self.broken(messageType=None),
            "bad references": self.broken(references=[{}]), "bad VTEC": self.broken(parameters={"VTEC": ["?"]}),
            "text of the wrong type": self.broken(description=["x"]),
            "no text at all": self.broken(headline=None, description=None, instruction=None),
        }
        for name, record in damaged.items():
            with self.subTest(record=name):
                self.cycle(earlier)
                texts = " ".join(e["text"] for e in self.cycle(new, record))
                self.assertIn("Earlier.", texts)
                self.assertIn("New.", texts)
                self.assertEqual((self.status()["ok"], self.status()["kind"]), (False, "partial"))

    def test_a_damaged_but_speakable_warning_is_still_spoken(self):
        entry, = self.cycle(self.broken(geocode=None))
        self.assertIn("Unclear.", entry["text"])

    def test_a_damaged_cancel_is_not_evidence(self):
        self.cycle(feature(ident="A", sent=ago(30)))
        cancel = feature(ident="B", sent=ago(1), action="CAN", message_type="Cancel", references=["A"])
        cancel["properties"]["geocode"] = None
        self.assertEqual(len(self.cycle(cancel)), 1)

    def test_valid_replacement_and_cancellation_still_work_inside_a_partial_answer(self):
        self.counties("KSC169", "KSC143")
        self.cycle(feature(ident="A", etn="0001", sent=ago(30), what="One."),
                   feature(ident="B", etn="0002", sent=ago(30), what="Two.", ugc=["KSC143", "KSC169"]),
                   feature(ident="C", etn="0003", sent=ago(30), what="Three."))
        entries = self.partial(
            feature(ident="A2", etn="0001", sent=ago(1), what="One, updated."),
            feature(ident="B2", etn="0002", sent=ago(1), action="CAN", message_type="Cancel", ugc=["KSC169"]))
        self.assertEqual(sorted((e["key"][-4:], e["ugc"]) for e in entries),
                         [("0001", ["KSC169"]), ("0002", ["KSC143"]), ("0003", ["KSC169"])])
        self.assertIn("One, updated.", entries[0]["text"])
        self.assertEqual(entries[-1]["key"][-4:], "0002")                 # outside the home county: last

    def test_carried_alerts_end_at_their_own_deadline_and_never_later(self):
        self.cycle(feature(ident="A", expires=NOW + timedelta(hours=1)))
        for hours, expected in ((0.5, 1), (0.9, 1), (1.0, 0), (9, 0)):
            self.at(NOW + timedelta(hours=hours))
            self.assertEqual(len(self.partial()), expected, hours)

    def test_an_alert_of_a_removed_county_is_not_carried(self):
        self.counties("KSC143", "MOC021")
        self.cycle(feature(ident="A", ugc=["MOC021"]), feature(ident="B", etn="0002", ugc=["KSC143"], what="B."))
        self.counties("KSC143")
        entry, = self.partial()
        self.assertEqual(entry["areas"], ["KSC143"])

    def test_repeated_partial_answers_do_not_change_content(self):
        before = fingerprint(self.cycle(feature(ident="A"), feature(ident="B", etn="0007", what="B.")), NOW)
        for _ in range(3):
            self.assertEqual(fingerprint(self.partial(feature(ident="A")), NOW), before)

    def test_the_next_complete_answer_clears_carried_alerts(self):
        self.cycle(feature(ident="A"))
        self.assertEqual(len(self.partial()), 1)
        self.assertEqual(self.cycle(), [])
        self.assertIs(self.status()["ok"], True)

    def test_an_r0165_snapshot_is_carried_too(self):
        legacy = legacy_view(self.cycle(feature(ident="A")))
        (self.tmp / "active_watches_warnings.json").write_text(json.dumps(legacy))
        self.assertEqual(legacy_view(self.partial()), legacy)
        (self.tmp / "active_watches_warnings.json").write_text(json.dumps(legacy))
        entry, = self.partial(feature(ident="A"))                     # the same alert, now with its area
        self.assertEqual((entry["key"], entry["text"], entry["ugc"]), (legacy[0]["key"], legacy[0]["text"], ["KSC169"]))

    def test_without_a_readable_previous_snapshot_only_real_alerts_are_written(self):
        path = self.tmp / "active_watches_warnings.json"
        for damaged in (None, "{not json"):
            with self.subTest(previous=damaged):
                path.unlink(missing_ok=True)
                if damaged:
                    path.write_text(damaged)
                self.body(json.dumps({"type": "FeatureCollection", "features": ["x"]}).encode())
                self.assertEqual(path.read_text() if path.exists() else None, damaged)   # unknown, never "no alerts"
                self.assertEqual(len(self.cycle(feature(), "x")), 1)

    def test_advisories_behind_the_temperature_wording_are_carried_as_well(self):
        self.cycle(feature("Wind Advisory", phen="WI", sig="Y", etn="0007"))
        self.partial()
        self.assertIn("Wind Advisory", (self.tmp / "warn.txt").read_text())


class KansasCityStormTests(PollerHarness):
    """Five real products of one storm for the eight counties in Missouri and Kansas."""

    def setUp(self):
        super().setUp()
        self.polls = fixture("kansas_city_winter_storm.json")["polls"]
        self.counties(*WRJE_COUNTIES)

    def show(self, index, *extra):
        self.at(datetime.fromisoformat(self.polls[index]["sent"]) + timedelta(minutes=2))
        entries = spoken(self.cycle(*self.polls[index]["active"], *extra))
        self.assertIs(self.status()["ok"], True)
        return {tuple(e["areas"]): e for e in entries}

    KS_PLATTE, NORTH = ("KSC005", "KSC103", "KSC209", "MOC165"), ("KSC043", "MOC021")

    def test_the_storm_from_first_warning_to_the_end(self):
        first = self.show(0)
        self.assertEqual(set(first), {self.KS_PLATTE, self.NORTH})
        self.assertEqual({e["key"] for e in first.values()}, {"KEAX.WS.W.0001"})
        self.assertIn("5 and 7 inches", first[self.KS_PLATTE]["text"])
        self.assertIn("4 and 6 inches", first[self.NORTH]["text"])

        self.assertEqual(set(self.show(1)), {tuple(sorted(self.KS_PLATTE + self.NORTH))})
        third = self.show(2)                                # downgraded to an advisory in Buchanan and Doniphan
        self.assertEqual(set(third), {self.KS_PLATTE})
        self.assertIn("Winter Weather Advisory", (self.tmp / "warn.txt").read_text())
        self.assertEqual(set(self.show(3)), {("KSC103", "KSC209", "MOC165")})
        self.assertEqual(self.show(4), {})

    def test_ending_messages_in_the_answer_give_the_same_result_as_their_absence(self):
        for index in range(len(self.polls)):
            expected = self.show(index)
            self.assertEqual(self.show(index, *self.polls[index]["ended"]), expected)

    def test_a_partial_answer_with_the_cancellation_ends_only_the_cancelled_counties(self):
        self.show(1)
        sent = datetime.fromisoformat(self.polls[2]["sent"])
        self.at(sent - timedelta(minutes=5))
        active = json.loads(json.dumps(self.polls[1]["active"]))
        for f in active:                                     # the real message had expired by then (existing policy)
            f["properties"]["expires"] = (sent + timedelta(hours=3)).isoformat()
        self.assertTrue(self.cycle(*active))
        self.at(sent + timedelta(minutes=1))
        entry, = spoken(self.partial(*self.polls[2]["ended"]))
        self.assertEqual(entry["ugc"], ["KSZ025", "KSZ103", "KSZ104", "MOZ028"])
        self.assertLessEqual(set(self.KS_PLATTE), set(entry["areas"]))     # never a county too few

    def test_all_eight_counties_in_two_states_are_matched(self):
        self.at("2026-01-22T18:30:00+00:00")
        same = sorted(nws_alerts.nws_counties.same_code(c) for c in WRJE_COUNTIES)
        entry, = self.cycle(feature("Severe Thunderstorm Watch", phen="SV", sig="A", ugc=WRJE_COUNTIES, same=same,
                                    sent=datetime(2026, 1, 22, 18, 0, tzinfo=timezone.utc),
                                    expires=datetime(2026, 1, 22, 23, 0, tzinfo=timezone.utc)))
        self.assertEqual(entry["areas"], sorted(WRJE_COUNTIES))

    def test_adding_or_removing_a_county_of_the_same_alert_changes_nothing_material(self):
        def materials(entries):
            return sorted(json.dumps(e["material"], sort_keys=True) for e in spoken(entries))
        before = materials(self.show(0).values())
        for counties in (WRJE_COUNTIES[::-1], WRJE_COUNTIES[:-1], WRJE_COUNTIES + ["MOC049"]):
            self.counties(*counties)
            self.assertEqual(materials(self.cycle(*self.polls[0]["active"])), before)


class HeadlineTests(PollerHarness):
    def test_a_watch_or_warning_without_a_headline_is_spoken_beeped_and_worded(self):
        tornado = feature()
        tornado["properties"]["headline"] = None
        self.assertEqual(len(self.cycle(tornado)), 1)
        self.assertRegex((self.tmp / "warn.txt").read_text(),
                         r"^A Tornado Warning is in effect for Saline County until [0-9:]+ [AP]M\.\n$")
        self.assertTrue((self.tmp / "alert.txt").exists())
        self.assertIs(self.status()["ok"], True)

    def test_a_cancel_only_answer_neither_beeps_nor_words_the_alert(self):
        self.cycle(feature(ident="B", action="CAN", message_type="Cancel"))
        self.assertFalse((self.tmp / "alert.txt").exists())
        self.assertEqual((self.tmp / "warn.txt").read_text(), "")

    def test_coverage_only_changes_do_not_trigger_the_temperature_announcement(self):
        self.cycle(feature(ident="A", ugc=["KSC143", "KSC169"]))
        self.cycle(feature(ident="B", sent=NOW, ugc=["KSC169"]))
        self.assertEqual(self.current_temp_runs, 0)


class SpokenKeyContractTests(unittest.TestCase):
    def test_metadata_is_outside_the_fingerprint(self):
        entry = {"event": "E", "text": "T", "text_core": "T", "key": "K", "expires": iso(NOW + timedelta(hours=1)),
                 "ends": None}
        self.assertEqual(fingerprint([entry], NOW),
                         fingerprint([dict(entry, ugc=["KSC143"], counties=["KSC143"], segments=[{}], absorbed=[])], NOW))

    def test_the_poller_uses_the_shared_failure_kinds(self):
        self.assertEqual((update_local_wx_data.FETCH_FAILURE_UPSTREAM, update_local_wx_data.FETCH_FAILURE_LOCAL),
                         (nws_alerts.UPSTREAM, nws_alerts.LOCAL))


if __name__ == "__main__":
    unittest.main()
