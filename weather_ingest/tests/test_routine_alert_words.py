"""iWeather: routine Weather audio that speaks alert lines (the temperature's reminders, a forecast's descriptions)
is rendered again after the NWS poll that finds those lines no longer current -- bounded invalidation of rotation
audio.  Audio that spoke no alert is left to its own schedule."""
import json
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

    def products(self, now=NOW):
        return nws_alerts.stale_routine_products(self.tmp, now)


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
