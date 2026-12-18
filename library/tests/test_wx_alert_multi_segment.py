"""Several snapshot entries with one NWS event key, at the engine's own queue and deck-open authority.

The engine, its authority and the coordinator are unchanged; this proves that they handle the entries a multi-county
answer produces."""
from datetime import timedelta

from django.utils import timezone

from isadoraair import wx_alert_state
from library.tests import wx_alert_support
from library.tests.test_wx_alert_combined_playout import WxAlertPlayoutFixture


class MultiSegmentPlayoutTests(WxAlertPlayoutFixture):
    def segments(self):
        def entry(text, county, hours):
            base = wx_alert_support.nws_entry(text, key="KEAX.WS.W.0001", event="Winter Storm Warning",
                                              valid_for=timedelta(hours=hours))
            return dict(base, ugc=[county], counties=[county],
                        segments=[{"id": county, "ugc": [county], "counties": [county]}])
        return [entry("Five inches.", "KSC005", 1), entry("Seven inches.", "MOC021", 5)]

    def publish(self, entries, generation=1):
        wx_alert_support.announce(self.data_dir, self.library_root, b"both segments", generation=generation,
                                  valid_for=timedelta(hours=1))
        wx_alert_support.write_sources(self.data_dir, entries, [])
        path = wx_alert_state.state_path(self.data_dir)
        state, _error = wx_alert_state.read_state(path)
        alerts, _sources, _excluded = wx_alert_state.effective_alerts(self.data_dir, timezone.now())
        self.assertEqual(len(alerts), 2)
        state["items"] = wx_alert_state.full_items(alerts)
        state["fingerprint"] = wx_alert_state.content_fingerprint(state["items"])
        wx_alert_state.write_state(path, state)

    def test_two_segments_of_one_event_are_queued_once_and_open(self):
        self.publish(self.segments())
        engine = self.live_engine()
        self.nudge(engine)
        self.nudge(engine)
        row, = self.wx_rows()
        self.assertIsNone(self.open_row(row)[1])

    def test_other_counties_for_the_same_text_do_not_withdraw_it(self):
        entries = self.segments()
        self.publish(entries)
        engine = self.live_engine()
        self.nudge(engine)
        wx_alert_support.write_sources(
            self.data_dir, [dict(e, ugc=e["ugc"] + ["KSC043"], counties=[], segments=[]) for e in entries], [])
        self.assertIsNone(self.open_row(self.wx_rows()[0])[1])

    def test_one_cancelled_segment_refuses_the_old_recording(self):
        entries = self.segments()
        self.publish(entries)
        engine = self.live_engine()
        self.nudge(engine)
        wx_alert_support.write_sources(self.data_dir, entries[1:], [])
        track, reason = self.open_row(self.wx_rows()[0])
        self.assertIsNone(track)
        self.assertIsNotNone(reason)
