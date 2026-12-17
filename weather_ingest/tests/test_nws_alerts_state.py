"""Identity of events and messages, and the one persistent state: what is valid after an interruption, a restart, a lost
or restored file and a long outage.  The letters are the invariants in docs/WEATHER_ALERT_COMBINED.md."""
import itertools
import json
import os
import random
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from weather.diagnostics import _read_unverified_since
from weather_ingest.tests.nws_support import NOW, envelope, feature, iso, nws_alerts, update_local_wx_data
from weather_ingest.tests.test_nws_alerts_authority import AuthorityHarness, ago, element, message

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


class EventIdentityTests(AuthorityHarness):
    """A, C (R5): the numbers start again at 0000 UTC on January 1; an event of the old year keeps its number."""
    YEAR = datetime(2027, 1, 1, tzinfo=timezone.utc)
    OLD, NEW = "261231T2100Z-270101T0200Z", "270101T0020Z-270101T0400Z"

    def setUp(self):
        super().setUp()
        self.at(self.YEAR + timedelta(hours=1))
        self.forget()

    def old(self, ident="OLD", action="NEW", minutes=-180, span=OLD, **fields):
        return message(ident, element(action, span=span), what="December.", sent=self.YEAR + timedelta(minutes=minutes),
                       **{"expires": self.YEAR + timedelta(hours=2), "ugc": BOTH, **fields})

    def new(self, **fields):
        return message("NEW", element("NEW", span=self.NEW), what="January.", sent=self.YEAR + timedelta(minutes=20),
                       **{"expires": self.YEAR + timedelta(hours=4), "ugc": BOTH, **fields})

    def texts(self, entries):
        return sorted(word for e in entries for word in ("December", "January", "Continued") if word in e["text"])

    def test_the_end_of_the_old_event_leaves_the_new_one(self):
        closed = "000000T0000Z" + self.OLD[12:]
        for name, fields in (("explicit begin", {}), ("same end", {"span": closed}),
                             ("reference", {"span": closed, "references": ["OLD"]})):
            for action in ("CAN", "EXP"):
                with self.subTest(evidence=name, action=action):
                    self.forget()
                    self.assertEqual(self.texts(self.cycle(self.old(), self.new())), ["December", "January"])
                    end = self.old("END", action, 30, message_type="Cancel", **fields)
                    for kind, entries in self.both(end, self.new()):
                        self.assertEqual(self.texts(entries), ["January"], kind)
                        self.assertEqual(self.texts(self.partial(self.old(), self.new())), ["January"])

    def test_the_end_of_the_new_event_leaves_the_old_one(self):
        self.cycle(self.old(), self.new())
        end = message("END", element("CAN", span="000000T0000Z" + self.NEW[12:]), message_type="Cancel", ugc=BOTH,
                      sent=self.YEAR + timedelta(minutes=40), references=["NEW"])
        for kind, entries in self.both(end, self.old()):
            self.assertEqual(self.texts(entries), ["December"], kind)

    def test_an_event_continues_into_the_new_year(self):
        for action, span in (("CON", "000000T0000Z" + self.OLD[12:]), ("EXT", "000000T0000Z-270101T0500Z")):
            with self.subTest(action=action):
                self.forget()
                self.cycle(self.old())
                update = self.old("UP", action, 10, span=span, message_type="Update")
                update["properties"]["description"] = "* WHAT...Continued."
                for kind, entries in self.both(update, self.old()):
                    self.assertEqual(self.texts(entries), ["Continued"], kind)

    def test_an_ending_that_fits_no_known_event_ends_nothing(self):
        self.cycle(self.new())
        end = message("END", element("CAN", span="000000T0000Z-270101T0200Z"), message_type="Cancel", ugc=BOTH,
                      sent=self.YEAR + timedelta(minutes=30))
        self.assertEqual(self.texts(self.partial(end)), ["January"])

    def test_a_flood_of_the_old_year_that_lasts_into_spring(self):
        end = "270401T0000Z"
        flood = dict(event="Flood Warning", ugc=BOTH, message_type="Update", what="December.")
        old = message("F1", element("CON", "KTOP.FL.W.0001", f"261220T0000Z-{end}"),
                      sent=self.YEAR + timedelta(days=50), expires=self.YEAR + timedelta(days=51), **flood)
        new = message("N1", element("NEW", "KTOP.FL.W.0001", "270219T0000Z-270225T0000Z"), event="Flood Warning",
                      sent=self.YEAR + timedelta(days=50), expires=self.YEAR + timedelta(days=51), ugc=BOTH,
                      what="January.")
        for references in ((), ("F1",)):
            with self.subTest(references=references):
                self.at(self.YEAR + timedelta(days=50, hours=3))
                self.forget()
                self.assertEqual(self.texts(self.cycle(old, new)), ["December", "January"])
                over = message("F2", element("CAN", "KTOP.FL.W.0001", f"000000T0000Z-{end}"), references=references,
                               sent=self.YEAR + timedelta(days=50, hours=2), **flood)
                self.assertEqual(self.texts(self.partial(over)), ["January"])

    def test_the_same_number_a_year_later_is_another_event(self):
        self.cycle(self.old())
        self.partial(self.old("END", "CAN", 30, message_type="Cancel"))
        self.at(self.YEAR + timedelta(days=6))
        later = message("L", element("NEW", span="270106T2300Z-270107T0400Z"), what="January.", ugc=BOTH,
                        sent=self.YEAR + timedelta(days=5, hours=23), expires=self.YEAR + timedelta(days=6, hours=4))
        self.assertEqual(self.texts(self.partial(later)), ["January"])

    def test_every_delivery_order_over_the_new_year(self):
        pool = [self.old(), self.new(), self.old("END", "CAN", 30, message_type="Cancel", ugc=["KSC143"])]
        results = set()
        for order in itertools.permutations(pool):
            self.forget()
            for m in order:
                self.partial(m)
            self.body(b"", 503)
            results.add(json.dumps(sorted((e["text"], e["ugc"]) for e in self.partial())))
        self.assertEqual(len(results), 1, results)
        self.assertEqual([ugc for _text, ugc in json.loads(results.pop())], [["KSC169"], BOTH])


class MessageIdentityTests(AuthorityHarness):
    """C (R6): one id, one content."""

    def test_other_content_under_a_known_id_changes_nothing(self):
        for minutes in (20, 10, 1):                          # older, equally old and newer than the first version
            for action in ("NEW", "CON", "EXT"):
                with self.subTest(minutes=minutes, action=action):
                    self.forget()
                    self.cycle(original())
                    self.partial(cancel("KSC143"))
                    records = self.stored()["messages"]
                    self.cycle(message("C", element(action), sent=ago(minutes), ugc=["KSC143"], what="Conflict."))
                    self.assertIn("different content", self.status()["error"])
                    self.assertEqual(self.stored()["messages"], records)
                    self.body(b"", 503)
                    self.assertIn(["KSC169"], [e["ugc"] for e in self.partial(original())])
                    self.assertNotIn("KSC143", [u for e in self.partial(original()) if "Tornado." in e["text"]
                                                for u in e["ugc"]])

    def test_a_conflicting_cancellation_does_not_end_the_warning(self):
        self.cycle(original())
        self.partial(message("A", element("CAN"), sent=ago(1), message_type="Cancel", ugc=BOTH))
        self.assertEqual(self.areas(self.partial()), {KEY: BOTH})
        self.assertTrue(self.beeping())


class Killed(BaseException):
    """The process ends here: no handler of the poller may run."""


class InterruptionTests(AuthorityHarness):
    """C, G (R3): every moment at which a file is replaced, and what each reader then sees."""

    def readers(self, at=NOW):
        entries = [e["ugc"] for e in nws_alerts.effective_entries(self.snapshot(), at)]
        with patch.object(nws_alerts, "legacy_marker_current", return_value=None):
            alerts = nws_alerts.current_alerts(self.tmp)
        return entries, [a["ugc"] for a in alerts], self.beeping(at)

    def killed(self, features, at_replace, after):
        """The poll ends before or after its nth replacement of a file. False: there was no such replacement."""
        real, seen = os.replace, []

        def replace(source, target):
            seen.append(target)
            if len(seen) == at_replace and not after:
                raise Killed
            real(source, target)
            if len(seen) == at_replace:
                raise Killed
        with patch("os.replace", replace):
            try:
                self.partial(*features)
            except Killed:
                return True
        return False

    def test_every_interruption_leaves_one_valid_revision_and_is_finished_by_the_next_poll(self):
        before, done = ([BOTH], [BOTH], True), ([["KSC169"]], [["KSC169"]], True)
        seen, states = 0, []
        for n, after in itertools.product(range(1, 12), (False, True)):
            self.forget()
            self.cycle(original())
            self.assertEqual(self.readers(), before)
            if not self.killed([cancel("KSC143")], n, after):
                break
            with self.subTest(replacement=n, after=after):
                seen += 1
                now = self.readers()
                self.assertIn(now, (before, done))                             # never a mixture
                prepared = "C" in [r["id"] for r in self.stored()["messages"]]
                self.body(b"", 503)                                            # restart while NWS is unreachable
                self.assertEqual(self.readers(), done if prepared else before)
                states.append((now == done, prepared))
                if prepared:
                    for poll in (self.partial, self.partial, self.cycle):
                        poll(original())
                        self.assertEqual(self.readers(), done)
        self.assertGreaterEqual(seen, 4)
        self.assertEqual(set(states), {(False, False), (False, True), (True, True)})

    def test_a_complete_cancellation_interrupted_before_its_end(self):
        self.cycle(original())
        self.assertTrue(self.killed([cancel(*BOTH)], 1, True))
        self.assertTrue(self.beeping())                                        # the commit point was not reached
        self.body(b"", 503)
        self.assertEqual(self.readers(), ([], [], False))
        self.assertEqual(self.partial(original()), [])

    def test_the_history_never_runs_ahead_of_or_behind_the_snapshot_after_a_failed_write(self):
        real = os.replace
        for failing in (self.state_path, self.snapshot_path):
            with self.subTest(failing=failing.name):
                self.forget()
                self.cycle(original())
                before = self.readers()

                def replace(source, target, failing=failing):
                    if str(target) == str(failing):
                        raise OSError("disk")
                    return real(source, target)
                with patch("os.replace", replace):
                    self.partial(cancel("KSC143"))
                    self.assertEqual((self.readers(), self.status()["kind"]), (before, "local"))
                    self.body(b"", 503)
                    self.assertEqual(self.readers(), before)
                self.partial(cancel("KSC143"))
                self.assertEqual(self.areas(self.partial(original())), {KEY: ["KSC169"]})

    def test_a_failed_finish_does_not_lose_the_prepared_cancellation(self):
        """The snapshot cannot be written, meanwhile another alert ends."""
        self.at(NOW)
        self.cycle(original(), message("S", element("NEW", "KTOP.SV.W.0002"), sent=ago(30), what="Hail.",
                                       expires=NOW + timedelta(minutes=10)))
        real = os.replace

        def replace(source, target):
            if str(target) == str(self.snapshot_path):
                raise OSError("disk")
            return real(source, target)
        with patch("os.replace", replace):
            self.partial(cancel("KSC143"))
            self.at(NOW + timedelta(minutes=11))
            self.body(b"", 503)
        self.body(b"", 503)
        self.assertEqual(self.readers(NOW + timedelta(minutes=11)), ([["KSC169"]], [["KSC169"]], True))

    def test_a_new_warning_is_announced_although_the_state_cannot_be_stored(self):
        self.cycle(original())
        self.state_path.unlink()
        self.state_path.mkdir()
        os.utime(self.snapshot_path, (NOW.timestamp() - 60,) * 2)
        self.partial(cancel("KSC143"), message("N", element("NEW", "KTOP.TO.W.0002"), sent=ago(1), what="Second.",
                                               ugc=["KSC143"]))
        self.assertEqual(self.areas(self.snapshot()), {KEY: BOTH, "KTOP.TO.W.0002": ["KSC143"]})
        self.assertTrue(self.beeping())
        self.assertEqual(self.status()["kind"], "local")
        self.assertAlmostEqual(os.stat(self.snapshot_path).st_mtime, NOW.timestamp() - 60, places=2)  # seen as stale
        self.state_path.rmdir()
        self.assertEqual(self.areas(self.partial(cancel("KSC143"))), {KEY: ["KSC169"], "KTOP.TO.W.0002": ["KSC143"]})

    def test_the_checksum_is_that_of_the_written_file(self):
        self.cycle(original(what="Über 5\u2033 snow \u2013 caf\u00e9."))
        raw = self.snapshot_path.read_bytes()
        self.assertEqual(nws_alerts.encode(json.loads(raw)), raw)
        self.assertEqual(self.stored()["snapshot"], nws_alerts.checksum(raw))


class RecoveryTests(AuthorityHarness):
    """D, E, G (section 5): what a station knows after each kind of loss."""

    def saved(self):
        return {p.name: p.read_bytes() for p in self.tmp.iterdir()}

    def restore(self, files):
        for p in self.tmp.iterdir():
            p.unlink()
        for name, content in files.items():
            (self.tmp / name).write_bytes(content)

    def unverified(self):
        return self.status()["unverified_since"] is not None

    def reissued(self):
        return message("R", element("CON"), sent=ago(5), message_type="Update", ugc=["KSC169"],
                       expires=NOW + timedelta(hours=3))

    def cancelled(self):
        self.cycle(original())
        self.partial(cancel("KSC143"))

    def test_fresh_installation(self):
        self.restore({})
        self.body(b"", 503)
        self.assertFalse(self.snapshot_path.exists())                          # unknown, not "no alerts"
        self.assertTrue(self.unverified())
        self.assertEqual(len(self.partial(original())), 1)                     # a warning is not held back
        self.assertTrue(self.unverified())
        self.cycle(original())
        self.assertEqual((self.status()["ok"], self.unverified()), (True, False))

    def test_normal_restart_and_short_outage(self):
        self.at(NOW)
        self.cancelled()
        self.at(NOW + timedelta(minutes=50))
        self.body(b"", 503)
        self.assertFalse(self.unverified())
        self.assertEqual(self.areas(self.partial(original())), {KEY: ["KSC169"]})

    def test_lost_or_unreadable_state_is_reported_until_a_complete_answer(self):
        for content in (None, b"", b'{"schema": 1, "rev', b"\xff\xfe", b"[]", b'{"schema": 2, "revisions": []}',
                        b'{"schema": 1, "revisions": []}', b'{"schema": 1, "revisions": [{}]}', b"[" * 100000):
            with self.subTest(state=content and content[:30]):
                self.forget()
                self.cancelled()
                self.state_path.unlink()
                if content is not None:
                    self.state_path.write_bytes(content)
                self.assertEqual(self.areas(self.partial()), {KEY: ["KSC169"]})          # still from the snapshot
                self.assertTrue(self.unverified())
                self.assertIsNotNone(_read_unverified_since(self.status_path, datetime.now(timezone.utc)))
                self.partial()
                self.assertTrue(self.unverified())                             # a partial answer cannot clear it
                self.cycle(self.reissued())
                self.assertFalse(self.unverified())

    def test_a_lost_or_damaged_snapshot_comes_back_from_the_state(self):
        for content in (None, b"", b"{", b"{}"):
            with self.subTest(snapshot=content):
                self.forget()
                self.cancelled()
                self.snapshot_path.unlink()
                if content is not None:
                    self.snapshot_path.write_bytes(content)
                self.body(b"", 503)
                self.assertEqual(self.areas(self.snapshot()), {KEY: ["KSC169"]})

    def test_a_restored_backup_is_not_taken_for_current(self):
        self.at(NOW)
        self.cycle(original())
        backup = self.saved()
        self.partial(cancel("KSC143"))
        self.at(NOW + timedelta(hours=2))
        self.restore(backup)
        self.body(b"", 503)
        self.assertTrue(self.unverified())
        self.partial(original())
        self.assertTrue(self.unverified())
        self.assertEqual(self.areas(self.cycle(self.reissued())), {KEY: ["KSC169"]})
        self.assertFalse(self.unverified())
        self.at(NOW + timedelta(hours=4))
        self.restore(backup)
        self.body(b"", 503)
        self.assertFalse(self.beeping(NOW + timedelta(hours=4)))               # an ended alert never returns

    def test_only_one_of_the_two_files_is_restored(self):
        self.cycle(original())
        backup = self.saved()
        self.partial(cancel("KSC143"))
        current = self.saved()
        # The last snapshot alone looks like an interrupted publication and is replaced by the newer state.
        for old, unverified in (("nws_alert_state.json", True), ("active_watches_warnings.json", False)):
            with self.subTest(restored=old):
                self.restore({**current, old: backup[old]})
                self.body(b"", 503)
                self.assertIs(self.unverified(), unverified)
                self.assertEqual(self.areas(self.snapshot()), {KEY: ["KSC169"]})
                self.assertEqual(self.areas(self.partial(cancel("KSC143"))), {KEY: ["KSC169"]})

    def test_a_long_outage(self):
        self.at(NOW)
        self.cancelled()
        self.at(NOW + timedelta(minutes=70))
        self.body(b"", 503)
        self.assertTrue(self.unverified())
        self.assertEqual(self.areas(self.partial(original())), {KEY: ["KSC169"]})        # what is known still counts
        self.assertTrue(self.unverified())
        self.partial()
        self.assertTrue(self.unverified())
        self.cycle(self.reissued())
        self.assertFalse(self.unverified())

    def test_a_snapshot_of_older_software_is_carried_and_replaced(self):
        self.cancelled()
        entry, = self.snapshot()
        self.snapshot_path.write_text(json.dumps([{k: entry[k] for k in ("event", "text", "text_core", "key", "expires",
                                                                         "ends")}]))
        self.body(b"", 503)
        self.assertTrue(self.unverified())
        self.assertEqual(len(self.snapshot()), 1)
        self.assertEqual(self.areas(self.cycle(self.reissued())), {KEY: ["KSC169"]})


class InvariantTests(AuthorityHarness):
    """A to G together: random deliveries around the new year, with partial answers, outages, restarts and crashes."""
    START = datetime(2026, 12, 31, 20, 0, tzinfo=timezone.utc)
    AREAS = ["KSC143", "KSC169", "KSC161"]

    def story(self, rnd):
        """Messages about four events; two share a number across the year. ``[(minute, feature, facts)]``."""
        events = [("KTOP.TO.W.0001", 0, 480), ("KTOP.TO.W.0001", 250, 560), ("KTOP.SV.W.0001", 30, 470),
                  ("KTOP.FF.W.0001", 235, 600)]
        pool, n = [], 0
        for index, (key, begin, end) in enumerate(events):
            minute, live, areas, previous = begin + rnd.randint(0, 5), True, list(self.AREAS), None
            for step in range(rnd.randint(1, 4)):
                action = "NEW" if not step else rnd.choice(("CON", "CAN"))
                named = sorted(rnd.sample(areas, rnd.randint(1, len(areas)))) if step else areas
                shown = "000000T0000Z" if step and rnd.random() < .5 else f"{self.START + timedelta(minutes=begin):%y%m%dT%H%MZ}"
                expires = min(end, minute + rnd.choice((60, 200, 900)))
                ident = f"m{n}"
                pool.append((minute, message(
                    ident, element(action, key, f"{shown}-{self.START + timedelta(minutes=end):%y%m%dT%H%MZ}"),
                    sent=self.START + timedelta(minutes=minute), expires=self.START + timedelta(minutes=expires), ugc=named,
                    what=f"Event {index} text {n}.", message_type="Alert" if not step else "Cancel" if action == "CAN"
                    else "Update", references=[previous] if previous else ()),
                    [((index, area), minute, expires if action != "CAN" else -1) for area in named]))
                previous, n, minute = ident, n + 1, minute + rnd.randint(7, 60)
        return pool

    def test_random_histories_match_the_model(self):
        self.counties(*self.AREAS)
        answers = 0
        for seed in range(60):
            rnd = random.Random(seed)
            pool, newest = self.story(rnd), {}
            self.at(self.START)
            self.forget()
            clock = 0
            for _ in range(rnd.randint(5, 14)):
                clock += rnd.randint(1, 55)
                self.at(self.START + timedelta(minutes=clock))
                batch = [m for m in pool if m[0] <= clock and rnd.random() < .4]
                fate = rnd.choice(("answer", "answer", "answer", "outage", "crash"))
                if fate == "outage":
                    self.body(b"", 503)
                    batch = []
                elif fate == "crash":
                    real, stop = update_local_wx_data.write_json_atomic, rnd.randint(1, 3)
                    calls = []

                    def write(path, value, real=real, stop=stop, calls=calls):
                        calls.append(path)
                        if len(calls) == stop:
                            raise Killed
                        real(path, value)
                    with patch.object(update_local_wx_data, "write_json_atomic", write):
                        try:
                            self.partial(*(m[1] for m in batch))
                        except Killed:
                            pass
                    known = {r["id"] for r in self.stored()["messages"]}
                    batch = [m for m in batch if m[1]["properties"]["id"] in known]
                    self.body(b"", 503)
                else:
                    self.partial(*(m[1] for m in batch))
                for _minute, _feature, facts in batch:
                    for fact, minute, until in facts:
                        if fact not in newest or minute > newest[fact][0]:
                            newest[fact] = (minute, until)
                expected = {fact for fact, (_m, until) in newest.items() if until > clock}
                at = self.START + timedelta(minutes=clock)
                spoken = {(int(e["text"].split("Event ")[1][0]), area)
                          for e in nws_alerts.effective_entries(self.snapshot(), at) for area in e["ugc"]}
                alerts = {(int(a["text"].split("Event ")[1][0]), area) for a in nws_alerts.current_alerts(self.tmp)
                          if nws_alerts.in_effect(a, at) for area in a["ugc"]}
                self.assertEqual(spoken, expected, (seed, clock, fate))
                self.assertEqual(alerts, expected, (seed, clock, fate))
                self.assertEqual(self.beeping(at), any(e[0] != 3 for e in expected) or bool(
                    expected and self._flash_flood_beeps()), (seed, clock))
                answers += 1
        self.assertGreater(answers, 400)

    def _flash_flood_beeps(self):
        return update_local_wx_data.event_triggers_alert_beep("Tornado Warning",
                                                              update_local_wx_data.ALERT_SOUND_TRIGGER_EVENTS)


if __name__ == "__main__":
    unittest.main()
