"""Routine forecasts and the Announce / Reminder matrix.

KOGR on 2026-12-21: a Winter Weather Advisory (Announce off, Reminder on) was in the snapshot with only its short
reminder.  The temperature announcement (WxTemp) spoke it, but the forecasts (WxObs = the one-day product, WxForecast
= the three-day product) did not: the forecast read descriptions only.  One selection (nws_alerts.forecast_lines) now
renders the forecast and decides when a recorded one is outdated.

Real poller on recorded NWS answers, a controlled clock, nothing rendered or published."""
import json
import unittest
from datetime import timedelta
from unittest.mock import patch

from weather_ingest.tests.nws_support import NOW, Clock, PollerHarness, feature, nws_alerts, update_local_wx_data
from weather_ingest.tests.test_routine_alert_words import Harness as RefreshHarness
from weather_ingest.tests.test_speech_paths import current_temp, wx_forecast

from isadoraair import wx_alert_decision as decision
from isadoraair import wx_alert_state as ws

HOUR = timedelta(hours=1)
ADVISORY = dict(event="Winter Weather Advisory")


def advisory(**fields):
    """The KOGR Winter Weather Advisory, KTOP.WW.Y.0006."""
    return feature("Winter Weather Advisory", phen="WW", sig="Y", etn="0006", ident="WW6", ugc=["KSC143"],
                   what="Snow and blowing snow.", where="Ottawa County.", **fields)


def warning(**fields):
    return feature(ident="TO42", ugc=["KSC143"], where="Ottawa County.", **fields)


class Matrix(PollerHarness):
    TYPES = ()

    def setUp(self):
        super().setUp()
        for target, name, value in (
            (current_temp, "DATA_DIR", self.tmp), (current_temp, "datetime", Clock), (wx_forecast, "datetime", Clock),
            (wx_forecast, "WATCHWARN_FILE", str(self.tmp / "active_watches_warnings.json")),
            (update_local_wx_data, "ALERT_TYPES", self.types(*self.TYPES)),
            (update_local_wx_data, "CRITICAL_FIRST", False), (update_local_wx_data, "ALERTS_ENABLED", True),
        ):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.at(NOW)
        self.counties("KSC143")
        self.renders = []                  # a render the poller asks for is recorded, never run
        p = patch.object(update_local_wx_data.subprocess, "run",
                         side_effect=lambda cmd, **kw: self.renders.append(cmd) or type("Done", (), {"returncode": 0})())
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def types(*rows):
        return [{"name": name, "announce": announce, "reminder": reminder, "beep": False, "critical": False}
                for name, announce, reminder in rows]

    def configure(self, announce, reminder, name="Winter Weather Advisory"):
        p = patch.object(update_local_wx_data, "ALERT_TYPES", self.types((name, announce, reminder)))
        p.start()
        self.addCleanup(p.stop)

    def forecast(self):
        """(descriptions, reminders, spoken block) of the forecast being built now."""
        block = wx_forecast._build_alert_block()
        return list(wx_forecast.ALERT_LINES), list(wx_forecast.ALERT_REMINDERS), block

    def coordinator(self, timed=False, last_delivered=None):
        alerts, sources, _x = ws.effective_alerts(self.tmp, Clock.at, disabled=("amber",))
        state = {"announced": {}, "active": False, "last_delivered_at": last_delivered}
        return decision.compose(state, alerts, sources, Clock.at, lambda: decision.timed_interval(timed, 30))


class AnnounceReminderMatrixTests(Matrix):
    """The approved matrix, every combination, in WxAlert (coordinator), WxTemp, WxObs and WxForecast."""

    def test_announce_off_reminder_off_says_nothing_anywhere(self):
        self.configure(False, False)
        entry, = self.cycle(advisory())                                 # kept in the snapshot, with nothing to say
        self.assertEqual((entry["text"], entry["reminder"], entry["reminder_stale"], entry["beep"]), ("", "", "", False))
        self.assertEqual(self.forecast(), ([], [], ""))
        self.assertEqual(current_temp.get_alert_summary(), "")
        self.assertEqual(self.coordinator(timed=True, last_delivered=(NOW - 2 * HOUR).isoformat()), [])

    def test_announce_off_reminder_on_is_the_kogr_advisory(self):
        self.configure(False, True)
        entry, = self.cycle(advisory())
        self.assertEqual((entry["text"], bool(entry["reminder"])), ("", True))
        descriptions, reminders, block = self.forecast()
        self.assertEqual((descriptions, reminders), ([], [entry["reminder"]]))
        self.assertTrue(block.startswith("The National Weather Service has issued the following alerts. A Winter "
                                         "Weather Advisory is in effect for"), block)
        self.assertEqual(block.count("Winter Weather Advisory"), 1)
        self.assertIn("Winter Weather Advisory is in effect", current_temp.get_alert_summary())      # WxTemp: unchanged
        self.assertEqual(self.coordinator(timed=False), [])             # no WxAlert announcement
        due = self.coordinator(timed=True, last_delivered=(NOW - 2 * HOUR).isoformat())
        self.assertEqual([i["kind"] for i in due], [ws.REMINDER])       # only a due timed reminder
        self.assertEqual(self.coordinator(timed=True, last_delivered=(NOW - timedelta(minutes=1)).isoformat()), [])

    def test_announce_on_reminder_off_reads_the_description_and_nothing_else(self):
        self.configure(True, False)
        entry, = self.cycle(advisory())
        self.assertEqual((bool(entry["text"]), entry["reminder"]), (True, ""))
        descriptions, reminders, block = self.forecast()
        self.assertEqual((len(descriptions), reminders), (1, []))
        self.assertIn("Snow and blowing snow", block)
        self.assertEqual(current_temp.get_alert_summary(), "")           # WxTemp: no alert wording
        self.assertEqual([i["kind"] for i in self.coordinator()], [ws.FULL])
        self.assertEqual(self.coordinator(timed=True, last_delivered=(NOW - 2 * HOUR).isoformat())[0]["kind"], ws.FULL)

    def test_announce_on_reminder_on_reads_the_description_not_the_reminder_as_well(self):
        self.configure(True, True)
        entry, = self.cycle(advisory())
        descriptions, reminders, block = self.forecast()
        self.assertEqual((len(descriptions), reminders), (1, []))        # no duplication of full text + reminder
        self.assertEqual(block.count("A Winter Weather Advisory is in effect"), 1)
        self.assertIn("Winter Weather Advisory is in effect", current_temp.get_alert_summary())      # WxTemp: reminder
        self.assertEqual([i["kind"] for i in self.coordinator()], [ws.FULL])

    def test_announce_on_reminder_on_falls_back_to_the_stale_source_wording(self):
        self.configure(True, True)
        self.cycle(advisory(expires=NOW + HOUR, ends=NOW + 3 * HOUR))
        self.at(NOW + 2 * HOUR)                                          # the NWS message has expired, the event not
        descriptions, reminders, block = self.forecast()
        self.assertEqual(descriptions, [])
        self.assertEqual(len(reminders), 1)
        self.assertTrue(reminders[0].startswith("According to the last update from the National Weather Service, "))
        self.assertIn(reminders[0], block)

    def test_announce_on_reminder_off_says_nothing_once_its_message_has_expired(self):
        self.configure(True, False)
        self.cycle(advisory(expires=NOW + HOUR, ends=NOW + 3 * HOUR))
        self.at(NOW + 2 * HOUR)
        self.assertEqual(self.forecast(), ([], [], ""))


class BothForecastProductsTests(Matrix):
    """WxObs (one-day) and WxForecast (three-day) both carry the reminder, with no WxAlert announcement."""

    def build(self, mode):
        spoken = {"opening": "Good morning.", "closing": "That's the forecast."}
        with patch.object(wx_forecast, "get_periods", return_value=([], "derived_local", 1.0, True)), \
                patch.object(wx_forecast, "conditions_text", return_value=("It is 30 degrees.", 1.0)), \
                patch.object(wx_forecast.wx_announcement, "opening", return_value=spoken["opening"]), \
                patch.object(wx_forecast.wx_announcement, "closing", return_value=spoken["closing"]):
            announcement, _meta = wx_forecast.build_announcement(wx_forecast.MODES[mode], {"name": "v"})
        return announcement

    def test_the_kogr_advisory_is_in_wxobs_and_wxforecast_and_no_wxalert_is_required(self):
        self.configure(False, True)
        entry, = self.cycle(advisory())
        for mode in sorted(wx_forecast.MODES):
            announcement = self.build(mode)
            self.assertIn(entry["reminder"], announcement, mode)
            self.assertTrue(announcement.endswith("That's the forecast."), mode)            # signoff still last
        self.assertEqual(self.coordinator(timed=False), [])                                 # ... and no WxAlert
        alerts, _sources, _x = ws.effective_alerts(self.tmp, NOW, disabled=("amber",))
        self.assertEqual([(a["text"], bool(a["reminder"])) for a in alerts], [("", True)])


class SelectionTests(Matrix):
    TYPES = (("Tornado Warning", True, True), ("Winter Weather Advisory", False, True),
             ("Wind Advisory", False, True))

    def test_several_alerts_keep_the_snapshot_order_one_line_each(self):
        entries = self.cycle(warning(), advisory(), feature("Wind Advisory", phen="WI", sig="Y", etn="0007",
                                                           ident="WI7", ugc=["KSC143"], what="Wind."))
        descriptions, reminders, block = self.forecast()
        self.assertEqual(len(descriptions), 1)
        self.assertEqual(len(reminders), 2)
        spoken = [e["event"] for e in entries]
        order = [block.index(event) for event in spoken]
        self.assertEqual(order, sorted(order), "the forecast keeps the snapshot's severity order")

    def test_segments_with_other_deadlines_each_keep_their_reminder(self):
        """A record's own end is spoken: two segments of one event with different ends are two lines."""
        self.cycle(advisory())
        records = json.loads((self.tmp / "active_watches_warnings.json").read_text())
        second = dict(records[0], key="KTOP.WW.Y.0006", ends=(NOW + 5 * HOUR).isoformat(),
                      reminder=records[0]["reminder"].replace(" until ", " until later, "), text="", text_core="")
        records[0].update(text="", text_core="")
        (self.tmp / "active_watches_warnings.json").write_text(json.dumps([records[0], second]))
        self.assertEqual(len(nws_alerts.routine_reminders(nws_alerts.read_records(self.tmp), NOW)), 2)

    def test_identical_reminders_are_spoken_once(self):
        self.cycle(advisory())
        records = json.loads((self.tmp / "active_watches_warnings.json").read_text())
        records[0].update(text="", text_core="")
        (self.tmp / "active_watches_warnings.json").write_text(json.dumps([records[0], dict(records[0])]))
        self.assertEqual(len(nws_alerts.routine_reminders(nws_alerts.read_records(self.tmp), NOW)), 1)

    def test_a_sibling_whose_text_was_read_once_is_not_also_reminded(self):
        """Two events with one text (a Heat Watch and Warning): the first reads it; the other adds no reminder."""
        body = "Dangerous heat. Drink water."
        records = [dict(self._text_record("Excessive Heat Warning", "A"), text=f"Opening A. {body}",
                        text_core=f"Opening A. {body}", description=body),
                   dict(self._text_record("Excessive Heat Watch", "B"), text=f"Opening B. {body}",
                        text_core=f"Opening B. {body}", description=body)]
        picked = nws_alerts.forecast_lines(records, NOW)
        self.assertEqual([kind for kind, _line in picked], [nws_alerts.DESCRIPTION])

    def _text_record(self, event, key):
        return {"key": key, "event": event, "areas": ["KSC143"], "ends": (NOW + HOUR).isoformat(),
                "valid_until": (NOW + HOUR).isoformat(), "detail_until": (NOW + HOUR).isoformat(),
                "reminder": f"A {event} is in effect.", "reminder_stale": f"Stale {event}."}

    def test_an_older_entry_without_a_composed_reminder_adds_no_wording(self):
        legacy = {"event": "Winter Weather Advisory", "headline": "A Winter Weather Advisory is in effect.",
                  "expires": (NOW + HOUR).isoformat()}
        self.assertEqual(nws_alerts.forecast_lines([legacy], NOW), [])

    def test_the_selection_never_includes_an_ended_alert(self):
        self.cycle(advisory(expires=NOW + timedelta(minutes=20)))
        self.assertEqual(len(nws_alerts.routine_reminders(nws_alerts.read_records(self.tmp), NOW)), 1)
        self.assertEqual(nws_alerts.routine_reminders(nws_alerts.read_records(self.tmp), NOW + HOUR), [])

    def test_stopped_nws_wording_stops_the_reminder_too(self):
        self.cycle(advisory())
        for setting in ({"nws_alerts_enabled": False}, {"alerts_enabled": False}):
            with patch.dict(wx_forecast.CFG, setting):
                self.assertEqual(self.forecast(), ([], [], ""), setting)

    def test_amber_wording_is_independent_of_the_nws_reminder(self):
        self.cycle(advisory())
        amber = self.tmp / "active_amber_alerts.json"
        amber.write_text(json.dumps([{"identifier": "1", "text_core": "A child is missing. Call 911.",
                                      "expires": (NOW + HOUR).isoformat()}]))
        with patch.object(wx_forecast, "AMBER_FILE", amber):
            nws_block, amber_block = wx_forecast._build_alert_block(), wx_forecast._build_amber_block()
        self.assertIn("Winter Weather Advisory", nws_block)
        self.assertNotIn("Winter Weather", amber_block)
        self.assertEqual(wx_forecast.AMBER_LINES, ["A child is missing. Call 911."])


class OutdatedForecastTests(Matrix):
    """A forecast that spoke reminders is rendered again when they go, not when more arrive."""
    TYPES = (("Tornado Warning", True, True), ("Winter Weather Advisory", False, True))

    def record(self, product="wx_forecast-3day"):
        entries = nws_alerts.read_records(self.tmp)
        nws_alerts.record_alert_words(
            self.tmp, product, nws_alerts.DESCRIPTIONS, nws_alerts.routine_lines(nws_alerts.DESCRIPTIONS, entries, Clock.at),
            ["wx_forecast.py", "--mode", product.split("-")[1], "--voice", "auto"],
            reminders=nws_alerts.routine_reminders(entries, Clock.at))

    def stale(self):
        return [name for name, _argv in nws_alerts.stale_routine_products(self.tmp, Clock.at)]

    def test_a_cancelled_advisory_takes_its_reminder_out_of_the_airing_forecast(self):
        self.cycle(advisory())
        self.record()
        self.assertEqual(self.stale(), [])
        self.cycle()                                                    # cancelled
        self.assertEqual(self.stale(), ["wx_forecast-3day"])

    def test_an_expired_advisory_does_too_without_another_poll(self):
        self.cycle(advisory(expires=NOW + timedelta(minutes=20)))
        self.record("wx_forecast-1day")
        self.assertEqual(self.stale(), [])
        self.at(NOW + HOUR)
        self.assertEqual(self.stale(), ["wx_forecast-1day"])

    def test_the_source_or_the_type_being_switched_off_takes_it_out(self):
        self.cycle(advisory())
        self.record()
        self.assertEqual(nws_alerts.stale_routine_products(self.tmp, Clock.at, nws_enabled=False)[0][0],
                         "wx_forecast-3day")
        self.configure(False, False)                                    # the type's reminder is switched off
        self.cycle(advisory())
        self.assertEqual(self.stale(), ["wx_forecast-3day"])

    def test_a_reminder_that_becomes_a_description_or_stale_wording_is_replaced(self):
        self.cycle(advisory(expires=NOW + HOUR, ends=NOW + 3 * HOUR))
        self.record()
        self.at(NOW + 2 * HOUR)                                          # now only the stale-source wording holds
        self.assertEqual(self.stale(), ["wx_forecast-3day"])
        self.at(NOW)
        self.configure(True, True)
        self.cycle(advisory(expires=NOW + HOUR, ends=NOW + 3 * HOUR))     # the type is now announced: a description
        self.assertEqual(self.stale(), ["wx_forecast-3day"])

    def test_a_new_advisory_waits_for_the_next_scheduled_render(self):
        """An incoming advisory is not a reason to render a whole forecast: one that spoke nothing, or other
        alerts, is left alone; the new reminder appears at its next scheduled or manual render."""
        self.cycle()
        self.record()                                                    # spoke no alert
        self.cycle(advisory())
        self.assertEqual(self.stale(), [])
        self.cycle(warning(), advisory())
        self.record()                                                    # spoke the warning and the advisory
        self.cycle(warning(), advisory(), feature("Winter Weather Advisory", phen="WW", sig="Y", etn="0009",
                                                  ident="WW9", ugc=["KSC143"], what="More snow."))
        self.assertEqual(self.stale(), [])                               # a further advisory arrived: no render

    def test_a_record_from_before_reminders_is_still_read(self):
        self.cycle(warning())
        self.record()
        path = self.tmp / nws_alerts.ALERT_WORDS_DIRNAME / "wx_forecast-3day.json"
        old = json.loads(path.read_text())
        del old["reminders"]
        path.write_text(json.dumps(old))
        self.assertEqual(self.stale(), [])
        self.cycle()
        self.assertEqual(self.stale(), ["wx_forecast-3day"])
        old.update(lines=[])                                             # one that spoke nothing: untouched
        path.write_text(json.dumps(old))
        self.assertEqual(self.stale(), [])


class RefreshFlowTests(RefreshHarness):
    """The bounded refresh: a cancelled advisory is removed from airing forecast audio within one poll plus a
    render; a failed render keeps the last-good audio and is retried."""

    def setUp(self):
        super().setUp()
        p = patch.object(update_local_wx_data, "ALERT_TYPES",
                         [{"name": "Winter Weather Advisory", "announce": False, "reminder": True, "beep": False,
                           "critical": False}])
        p.start()
        self.addCleanup(p.stop)
        self.counties("KSC143")

    def test_cancellation_renders_the_forecast_again_and_a_still_current_one_is_left_alone(self):
        self.cycle(advisory())
        entries = self.snapshot()
        nws_alerts.record_alert_words(self.tmp, "wx_forecast-3day", nws_alerts.DESCRIPTIONS, [],
                                      ["wx_forecast.py", "--mode", "3day", "--voice", "auto"],
                                      reminders=nws_alerts.routine_reminders(entries, NOW))
        self.renders.clear()
        update_local_wx_data.update_wx_alerts()                          # unchanged: nothing to render
        self.assertEqual([c for c, _k in self.renders if "wx_forecast.py" in " ".join(map(str, c))], [])
        self.cycle()                                                     # cancelled
        rendered = [c for c, _k in self.renders if "wx_forecast.py" in " ".join(map(str, c))]
        self.assertEqual(len(rendered), 1)
        self.assertEqual(rendered[0][-4:], ["--mode", "3day", "--voice", "auto"])


if __name__ == "__main__":
    unittest.main()
