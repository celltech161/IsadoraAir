"""iWeather: routine Weather audio that speaks alert lines (the temperature's reminders, a forecast's descriptions)
is rendered again after the NWS poll that finds those lines no longer current -- bounded invalidation of rotation
audio.  Audio that spoke no alert is left to its own schedule."""
import json
import os
from datetime import timedelta
from unittest.mock import patch

from weather_ingest.tests.nws_support import NOW, PollerHarness, feature, nws_alerts, update_local_wx_data


class Harness(PollerHarness):
    def setUp(self):
        super().setUp()
        self.at(NOW)
        self.renders = []
        p = patch.object(update_local_wx_data.subprocess, "run", side_effect=self._run)
        p.start()
        self.addCleanup(p.stop)

    def _run(self, cmd, **kwargs):
        self.renders.append((cmd, kwargs))
        return type("Done", (), {"returncode": 0})()

    def record(self, product, kind, argv):
        lines = nws_alerts.routine_lines(kind, self.snapshot(), NOW)
        nws_alerts.record_alert_words(self.tmp, product, kind, lines, argv)
        return lines

    def products(self, now=NOW, **switches):
        return nws_alerts.stale_routine_products(self.tmp, now, **switches)


class StaleTests(Harness):
    def test_a_product_whose_alert_ended_is_stale(self):
        self.cycle(feature())
        lines = self.record("current_temp", nws_alerts.HEADLINES, ["current_temp.py", "--voice", "auto"])
        self.assertTrue(lines[0].startswith("A Tornado Warning is in effect for Saline County until"), lines)
        self.assertEqual(self.products(), [])
        self.cycle()                                                    # cancelled
        self.assertEqual(self.products(), [("current_temp", ["current_temp.py", "--voice", "auto"])])

    def test_a_forecast_with_a_changed_description_is_stale(self):
        self.cycle(feature())
        self.record("wx_forecast-1day", nws_alerts.DESCRIPTIONS, ["wx_forecast.py", "--mode", "1day"])
        self.assertEqual(self.products(), [])
        self.cycle(feature(what="A large and destructive tornado."))
        self.assertEqual([p for p, _a in self.products()], ["wx_forecast-1day"])

    def test_an_expiry_between_polls_makes_it_stale_without_a_new_answer(self):
        self.cycle(feature(expires=NOW + timedelta(minutes=20), ends=NOW + timedelta(minutes=20)))
        self.record("wx_forecast-3day", nws_alerts.DESCRIPTIONS, ["wx_forecast.py", "--mode", "3day"])
        self.assertEqual(self.products(NOW + timedelta(minutes=19)), [])
        self.assertEqual(len(self.products(NOW + timedelta(minutes=21))), 1)

    def test_audio_without_alert_words_is_never_rendered_by_this(self):
        self.cycle()
        self.record("current_temp", nws_alerts.HEADLINES, ["current_temp.py"])
        self.cycle(feature())
        self.assertEqual(self.products(), [])

    def test_a_record_naming_another_command_is_ignored(self):
        self.cycle(feature())
        with self.assertRaises(ValueError):
            nws_alerts.record_alert_words(self.tmp, "x", nws_alerts.HEADLINES, ["line"], ["rm", "-rf", "/"])
        directory = self.tmp / nws_alerts.ALERT_WORDS_DIRNAME
        directory.mkdir()
        (directory / "x.json").write_text(json.dumps(
            {"schema": 2, "product": "x", "kind": "headlines", "lines": ["old"], "argv": ["/bin/sh", "-c", "true"]}))
        (directory / "broken.json").write_text("{")
        self.assertEqual(self.products(), [])


class AmberWordsTests(Harness):
    def amber(self, *entries):
        (self.tmp / "active_amber_alerts.json").write_text(json.dumps(list(entries)))

    def forecast(self, amber=("A child is missing.",), minutes=20):
        nws_alerts.record_alert_words(self.tmp, "wx_forecast-1day", nws_alerts.DESCRIPTIONS, [],
                                      ["wx_forecast.py", "--mode", "1day"], amber=list(amber),
                                      amber_until=NOW + timedelta(minutes=minutes))

    def entry(self, minutes=20):
        return {"identifier": "CAP-1", "text_core": "A child is missing.",
                "expires": (NOW + timedelta(minutes=minutes)).isoformat()}

    def test_an_expiry_during_an_outage_makes_the_forecast_stale(self):
        self.cycle()
        self.amber(self.entry())                     # the snapshot is never rewritten: IPAWS is unreachable
        self.forecast()
        self.assertEqual(self.products(NOW + timedelta(minutes=19)), [])
        self.assertEqual([p for p, _a in self.products(NOW + timedelta(minutes=21))], ["wx_forecast-1day"])

    def test_a_cancellation_or_switching_amber_off_makes_it_stale(self):
        self.cycle()
        self.forecast()
        self.amber()
        self.assertEqual(len(self.products()), 1)

    def test_recorded_expiry_applies_when_the_snapshot_is_missing_or_malformed(self):
        self.cycle()
        self.forecast()
        for broken in (None, "{", '{"not": "a list"}'):
            with self.subTest(snapshot=broken):
                path = self.tmp / "active_amber_alerts.json"
                path.unlink(missing_ok=True)
                if broken is not None:
                    path.write_text(broken)
                self.assertEqual(self.products(NOW + timedelta(minutes=19)), [])
                self.assertEqual(len(self.products(NOW + timedelta(minutes=20))), 1)

    def test_a_readable_snapshot_that_extends_the_same_words_is_not_stale(self):
        self.cycle()
        self.forecast(minutes=20)
        self.amber(self.entry(minutes=90))
        self.assertEqual(self.products(NOW + timedelta(minutes=45)), [])

    def test_switching_amber_off_needs_no_snapshot_at_all(self):
        self.cycle()
        self.forecast(minutes=600)
        (self.tmp / "active_amber_alerts.json").unlink(missing_ok=True)
        self.assertEqual(self.products(), [])
        self.assertEqual(len(self.products(amber_enabled=False)), 1)
        self.amber(self.entry(minutes=600))                          # the old set still on disk
        self.assertEqual(len(self.products(amber_enabled=False)), 1)

    def test_an_unreadable_snapshot_renders_nothing(self):
        self.cycle()
        self.forecast()
        self.assertEqual(self.products(), [])
        (self.tmp / "active_amber_alerts.json").write_text("{")
        self.assertEqual(self.products(), [])

    def test_audio_that_said_nothing_about_amber_is_left_to_its_schedule(self):
        self.cycle()
        self.forecast(amber=())
        self.amber(self.entry())
        self.assertEqual(self.products(), [])

    def test_turning_the_product_off_forgets_the_amber_words(self):
        self.cycle()
        self.forecast()
        nws_alerts.forget_alert_words(self.tmp, "wx_forecast-1day")
        self.amber()
        self.assertEqual(self.products(), [])


class SwitchedOffPollerTests(Harness):
    """The poll after an operator switches a source off renders the audio that spoke it, even while NWS fails."""

    def switched_off_cycle(self, **patches):
        for name, value in patches.items():
            p = patch.object(update_local_wx_data, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.renders.clear()
        self.feed(status_code=503)
        update_local_wx_data.update_wx_alerts()
        return [c[1:] for c, _kw in self.renders]

    def test_nws_off(self):
        self.cycle(feature())
        self.record("wx_forecast-1day", nws_alerts.DESCRIPTIONS, ["wx_forecast.py", "--mode", "1day"])
        self.assertEqual(self.switched_off_cycle(ALERTS_ENABLED=False),
                         [[str(update_local_wx_data.BASE_DIR / "wx_forecast.py"), "--mode", "1day"]])

    def test_amber_off(self):
        self.cycle()
        nws_alerts.record_alert_words(self.tmp, "wx_forecast-3day", nws_alerts.DESCRIPTIONS, [],
                                      ["wx_forecast.py", "--mode", "3day"], amber=["A child is missing."],
                                      amber_until=NOW + timedelta(hours=5))
        self.assertEqual(self.switched_off_cycle(CFG={**update_local_wx_data.CFG, "amber_enabled": False}),
                         [[str(update_local_wx_data.BASE_DIR / "wx_forecast.py"), "--mode", "3day"]])


class PollerTests(Harness):
    def test_the_poll_renders_stale_products_once_and_not_the_temperature_twice(self):
        self.cycle(feature())
        self.record("current_temp", nws_alerts.HEADLINES, ["current_temp.py", "--voice", "auto"])
        self.record("wx_forecast-1day", nws_alerts.DESCRIPTIONS, ["wx_forecast.py", "--mode", "1day"])
        self.renders.clear()
        runs = self.current_temp_runs
        self.cycle()                                                    # cancelled: headlines changed too
        commands = [cmd for cmd, _kw in self.renders]
        self.assertEqual([c[1:] for c in commands],
                         [[str(update_local_wx_data.BASE_DIR / "current_temp.py"), "--voice", "auto"],
                          [str(update_local_wx_data.BASE_DIR / "wx_forecast.py"), "--mode", "1day"]])
        self.assertTrue(all(kw["timeout"] == update_local_wx_data.ROUTINE_RENDER_TIMEOUT_SECONDS
                            for _cmd, kw in self.renders))
        self.assertEqual(self.current_temp_runs, runs)                 # not fired again by the headline change

    def test_a_new_alert_still_triggers_the_temperature(self):
        self.cycle()
        runs = self.current_temp_runs
        self.cycle(feature())
        self.assertEqual(self.renders, [])
        self.assertEqual(self.current_temp_runs, runs + 1)

    def test_a_failed_render_is_retried_after_the_next_poll(self):
        self.cycle(feature())
        self.record("current_temp", nws_alerts.HEADLINES, ["current_temp.py"])
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.renders), 2)                         # the double never records new lines

    def test_failed_refresh_retains_last_good_words_and_only_recovers_after_recorded_delivery(self):
        self.cycle(feature(expires=NOW + timedelta(minutes=1), ends=NOW + timedelta(minutes=1)))
        argv = ["current_temp.py"]
        lines = self.record("current_temp", nws_alerts.HEADLINES, argv)
        media = self.tmp / "current_temp.flac"
        media.write_text(lines[0])
        status_path = self.tmp / nws_alerts.wx_alert_state.ROUTINE_REFRESH_STATUS_FILENAME
        self.at(NOW + timedelta(minutes=5))
        with patch.object(update_local_wx_data.subprocess, "run",
                          return_value=type("Failed", (), {"returncode": 1})()) as failed:
            self.cycle()
            self.at(NOW + timedelta(hours=24))
            self.cycle()
        self.assertEqual(failed.call_count, 2)
        self.assertEqual(media.read_text(), lines[0])
        self.assertEqual(json.loads(status_path.read_text())["failures"],
                         {"current_temp": "regeneration exited 1"})
        # A zero exit without a new record (e.g. a busy renderer) is not recovery.
        self.cycle()
        self.assertIn("current_temp", json.loads(status_path.read_text())["failures"])
        self.record("current_temp", nws_alerts.HEADLINES, argv)
        self.cycle()
        self.assertEqual(json.loads(status_path.read_text())["failures"], {})
        self.assertEqual(self.products(), [])

    def test_retry_child_uses_monitoring_instead_of_direct_failure_email(self):
        from weather_ingest.lib import notify
        with patch.dict(os.environ, {"ISADORAAIR_ROUTINE_REFRESH_MONITORED": "1"}), \
             patch.object(notify.subprocess, "run") as send:
            notify.notify("Current temperature failed", "Regeneration refused")
            send.assert_not_called()
