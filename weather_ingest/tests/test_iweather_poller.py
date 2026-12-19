"""The five-minute poller with each observation source: alerts first, observations apart from them."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import requests

from weather_ingest.tests.nws_support import PollerHarness, feature, update_local_wx_data as poller
from weather_ingest.tests.test_observation_providers import Gw3000Tests, kstj


class Answer:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


class PollerObservationTests(PollerHarness):
    def setUp(self):
        super().setUp()
        self.now = datetime.now(timezone.utc)
        self.order = []
        real = poller.update_wx_alerts

        def alerts():
            self.order.append("alerts")
            real()
        self.replace(DATA_FILE=str(self.tmp / "latest_weather.json"), SKY_FILE=str(self.tmp / "sky_condition.json"),
                     PROCESSED_FILE=str(self.tmp / "processed_weather.json"), update_wx_alerts=alerts,
                     RDS_FILE_1=str(self.tmp / "rds_temp.txt"), RDS_FILE_2=str(self.tmp / "rds_wind.txt"),
                     PRESSURE_HISTORY_FILE=str(self.tmp / "pressure_history.json"),
                     get_nws_cloud_cover=lambda force_refresh=False: ({}, 0.0, 10))

    def replace(self, **names):
        for name, value in names.items():
            p = patch.object(poller, name, value)
            p.start()
            self.addCleanup(p.stop)

    def station(self, provider, answer=None):
        self.replace(CFG={**poller.CFG, "observation_provider": provider, "nws_observation_station": "KSTJ",
                          "nws_user_agent": "IsadoraAir-iWeather/1.0"})
        real_get = poller.session.get

        def get(url, *args, **kwargs):
            if "/observations" not in url:
                return real_get(url, *args, **kwargs)
            self.order.append("observations")
            if isinstance(answer, Exception):
                raise answer
            return Answer(answer)
        p = patch.object(poller.session, "get", get)
        p.start()
        self.addCleanup(p.stop)

    def gateway(self, minutes_old=0):
        at = self.now - timedelta(minutes=minutes_old)
        (self.tmp / "latest_weather.json").write_text(json.dumps(
            {**Gw3000Tests.REPORT, "PASSKEY": "S3CRET", "timestamp": at.isoformat()}))

    def run_poller(self):
        self.feed(feature())
        poller._main_body()

    def read(self, name):
        return json.loads((self.tmp / name).read_text())

    def rds(self):
        return [(self.tmp / name).read_text() if (self.tmp / name).exists() else None
                for name in ("rds_temp.txt", "rds_wind.txt")]

    def test_a_gateway_station(self):
        self.station("gw3000")
        self.gateway()
        self.run_poller()
        self.assertEqual(self.rds()[0].split(" | ")[0], "Temp: 43F")
        self.assertIn("Barometer: 30.12", self.rds()[1])
        self.assertNotIn("S3CRET", (self.tmp / "processed_weather.json").read_text())
        self.assertNotIn("S3CRET", (self.tmp / "observation_status.json").read_text())
        self.assertTrue(self.read("observation_status.json")["ok"])
        self.assertEqual(self.read("sky_condition.json")["observations"], "gw3000")

    def test_a_silent_gateway_is_an_outage_and_the_alerts_go_on(self):
        self.station("gw3000")
        self.gateway()
        self.run_poller()
        self.gateway(minutes_old=40)
        self.run_poller()
        self.assertEqual(len(self.snapshot()), 1)
        self.assertEqual(self.rds(), ["", ""])                  # old conditions are not broadcast as the present ones
        self.assertFalse(self.read("observation_status.json")["ok"])

    def test_an_nws_station_after_the_alerts(self):
        self.station("nws", kstj(timestamp=self.now.isoformat()))
        self.run_poller()
        self.assertEqual(self.order, ["alerts", "observations"])
        self.assertEqual(self.rds()[0].split(" | ")[0], "Temp: 35F")
        self.assertEqual(self.read("sky_condition.json")["source_used"], "OBSERVATION")
        self.assertFalse((self.tmp / "processed_weather.json").exists())

    def test_an_nws_outage_does_not_fail_the_run_or_the_alerts(self):
        self.station("nws", requests.exceptions.ReadTimeout())
        self.run_poller()
        self.assertEqual(len(self.snapshot()), 1)
        status = self.read("observation_status.json")
        self.assertEqual((status["ok"], status["stage"]), (False, "retrieval"))
        self.assertEqual(self.rds(), [None, None])

    def test_no_provider_is_complete_and_makes_no_observation_request(self):
        self.station("none")
        self.run_poller()
        self.assertEqual((self.order, len(self.snapshot())), (["alerts"], 1))
        self.assertFalse((self.tmp / "observation_status.json").exists())
        self.assertEqual(self.rds(), [None, None])

    def test_failed_alerts_do_not_stop_the_observations(self):
        self.station("gw3000")
        self.gateway()
        self.replace(update_wx_alerts=lambda: (_ for _ in ()).throw(RuntimeError("alerts")))
        with self.assertRaisesRegex(RuntimeError, "alerts"):
            poller._main_body()
        self.assertTrue(self.read("observation_status.json")["ok"])

    def test_the_pressure_trend_needs_three_hours_of_the_same_source(self):
        self.station("gw3000")
        self.gateway()
        self.run_poller()
        self.assertIsNone(self.read("sky_condition.json")["pressure_trend"])
