"""Several entries of one NWS event through the unchanged coordinator: snapshot -> fingerprint -> one recording ->
the engine's authorization."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from weather_ingest.tests.nws_support import PollerHarness, feature, update_local_wx_data
from weather_ingest.tests.test_wx_alert_coordinator import CoordinatorHarness, amber


class PipelineTests(CoordinatorHarness, PollerHarness):
    """The poller and the coordinator share one private directory; only speech, publication and the engine command
    are doubles."""

    def setUp(self):
        PollerHarness.setUp(self)                     # CoordinatorHarness.setUp does not chain
        CoordinatorHarness.setUp(self)
        # Both harnesses made a directory; the poller writes into the coordinator's.
        for name in ("WX_WATCHWARN_FILE", "ALERT_STATUS", "ALERT_DESCRIPTION", "ALERT_FINGERPRINT_FILE",
                     "NWS_ALERT_FETCH_STATUS_FILE"):
            p = patch.object(update_local_wx_data, name, self.tmp / getattr(update_local_wx_data, name).name)
            p.start()
            self.addCleanup(p.stop)
        self.counties("KSC143", "KSC169", "MOC021")
        self.now = datetime.now(timezone.utc)
        self.sources([], [])
        self.assertTrue(self.run_pass())

    def poll(self, *features):
        self.cycle(*features)
        self.assertTrue(self.run_pass())

    def segments(self, minutes=60, later=180):
        ends = self.now + timedelta(minutes=minutes), self.now + timedelta(minutes=later)
        return (feature(ident="A", ugc=["KSC143"], what="Snow 5 inches.", expires=ends[0], ends=ends[0]),
                feature(ident="B", ugc=["MOC021"], what="Snow 7 inches.", expires=ends[1], ends=ends[1]))

    def test_every_segment_is_spoken_in_one_recording_the_engine_may_play(self):
        self.poll(*self.segments())
        (texts,) = self.published
        self.assertEqual(len(texts), 2)
        self.assertEqual([a["key"] for a in self.state()["alerts"]], ["KTOP.TO.W.0042"] * 2)
        self.assertTrue(self.engine_may_play().allowed)

    def test_order_and_coverage_changes_never_repeat_the_announcement(self):
        a, b = self.segments()
        self.poll(a, b)
        generation = self.state()["generation"]
        self.poll(b, a)
        self.counties("KSC143", "MOC021", "KSC169", "KSC043")        # the same home county
        self.poll(b, a)
        self.cycle(a, b)
        self.assertEqual((self.state()["generation"], len(self.published)), (generation, 1))

    def test_one_segment_ending_withdraws_the_old_recording_and_speaks_the_rest(self):
        self.poll(*self.segments())
        later = self.now + timedelta(minutes=61)
        self.assertFalse(self.engine_may_play(later).allowed)            # refused before any new pass
        self.assertTrue(self.run_pass(later))
        self.assertEqual(len(self.published[-1]), 1)
        self.assertIn("7 inches", self.published[-1][0])

    def test_a_cancelled_segment_and_the_end_of_the_event(self):
        a, b = self.segments()
        self.poll(a, b)
        self.poll(b)
        self.assertIn("7 inches", self.published[-1][0])
        self.poll()
        self.assertFalse(self.state()["active"])
        self.assertFalse(self.engine_may_play().allowed)

    def test_weather_and_amber_stay_together_and_independent(self):
        self.sources(amber_entries=[amber("AMBER-1", "Amber text.")])
        self.poll(*self.segments())
        self.assertEqual([len(t) for t in self.published], [3])
        self.assertEqual(self.published[0][-1], "Amber text.")
        self.poll()
        self.assertEqual(self.published[-1], ["Amber text."])
        self.assertTrue(self.engine_may_play().allowed)

    def test_a_failed_publication_is_retried_with_every_segment(self):
        self.publish_error = RuntimeError("disk")
        self.cycle(*self.segments())
        self.run_pass()
        self.assertEqual(self.published, [])
        self.assertFalse(self.engine_may_play().allowed)
        self.publish_error = None
        self.assertTrue(self.run_pass())
        self.assertEqual(len(self.published[-1]), 2)

    def test_failed_and_partial_polls_change_nothing_that_is_still_in_effect(self):
        self.poll(*self.segments())
        generation = self.state()["generation"]
        self.feed(status_code=503)
        update_local_wx_data.update_wx_alerts()
        self.assertTrue(self.run_pass())
        self.partial(self.segments()[0])
        self.assertTrue(self.run_pass())
        self.assertEqual(self.state()["generation"], generation)
        self.assertTrue(self.engine_may_play().allowed)

    def test_an_event_spoken_through_another_is_spoken_itself_when_the_other_ends_in_an_outage(self):
        body = dict(phen="XH", what="Heat index up to 110.", instruction="Drink water.", sent=self.now)
        self.poll(feature("Extreme Heat Warning", ident="W", etn="0001", expires=self.now + timedelta(hours=1), **body),
                  feature("Extreme Heat Watch", ident="A", etn="0002", sig="A",
                          expires=self.now + timedelta(hours=9), **body))
        (text, reminder), = self.published          # the Watch, with the Warning's text, is mentioned by its reminder
        self.assertIn("Extreme Heat Warning", text)
        self.assertTrue(reminder.startswith("An Extreme Heat Watch is in effect for"), reminder)
        later = self.now + timedelta(hours=1, minutes=1)
        self.at(later)
        self.feed(status_code=503)
        update_local_wx_data.update_wx_alerts()
        self.assertTrue(self.run_pass(later))
        self.assertEqual([a["key"] for a in self.state()["alerts"]], ["KTOP.XH.A.0002"])
        (text,) = self.published[-1]
        self.assertIn("Extreme Heat Watch", text)
        self.assertIn("Drink water", text)
        self.assertTrue(self.engine_may_play(later).allowed)

    def test_the_first_poll_after_the_upgrade_does_not_repeat_an_announced_alert(self):
        a, _b = self.segments()
        self.poll(a)
        legacy = [{k: e[k] for k in ("event", "text", "text_core", "key", "expires", "ends")} for e in self.snapshot()]
        (self.tmp / "active_watches_warnings.json").write_text(json.dumps(legacy))
        self.assertTrue(self.run_pass())
        self.poll(a)
        self.assertEqual(len(self.published), 1)


if __name__ == "__main__":
    unittest.main()
