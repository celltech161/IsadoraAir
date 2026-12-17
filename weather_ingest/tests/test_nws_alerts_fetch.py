"""Retrieval and response validation: one comma-separated request, bounded retries, a genuine time limit, and no
answer that is mistaken for an all-clear.  No network: the session is a double."""
import json
import threading
import time
import unittest
from datetime import timedelta
from unittest.mock import patch

import requests

from weather_ingest.tests.nws_support import (
    NOW, WRJE_COUNTIES, FakeResponse, PollerHarness, envelope, feature, nws_alerts, update_local_wx_data,
)


class RequestTests(unittest.TestCase):
    def test_one_sorted_duplicate_free_comma_separated_parameter(self):
        url = nws_alerts.alerts_url(WRJE_COUNTIES + ["MOC021"])
        self.assertEqual(url, "https://api.weather.gov/alerts/active?zone="
                              "KSC005,KSC043,KSC103,KSC209,MOC003,MOC021,MOC087,MOC165")
        # What requests really sends: NWS silently honors only the LAST repeated zone parameter.
        sent = requests.Request("GET", url).prepare().url
        self.assertEqual(sent.count("zone="), 1)
        self.assertEqual(sent, url)

    def test_the_single_county_request_is_unchanged(self):
        self.assertEqual(nws_alerts.alerts_url(["KSC143"]), "https://api.weather.gov/alerts/active?zone=KSC143")

    def test_county_order_does_not_change_the_request(self):
        self.assertEqual(nws_alerts.alerts_url(WRJE_COUNTIES), nws_alerts.alerts_url(WRJE_COUNTIES[::-1]))

    def test_no_county_is_a_configuration_failure_and_sends_nothing(self):
        def get(*args, **kwargs):
            self.fail("a request was sent")
        with self.assertRaises(nws_alerts.AlertFetchError) as caught:
            nws_alerts.fetch_alerts(get, [])
        self.assertEqual(caught.exception.kind, "config")


class RetryTests(unittest.TestCase):
    def fetch(self, *answers, **kwargs):
        """Each answer is a response or an exception; returns (result, urls, sleeps)."""
        answers, self.urls, self.sleeps = list(answers), [], []

        def get(url, timeout, stream):
            self.assertTrue(stream)
            self.urls.append(url)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return nws_alerts.fetch_alerts(get, ["KSC143"], sleep=self.sleeps.append, **kwargs)

    def test_transient_failures_are_retried_at_most_twice(self):
        for failure in (requests.ConnectionError("reset"), requests.Timeout("slow"), FakeResponse(429),
                        FakeResponse(503), requests.exceptions.ChunkedEncodingError("cut off")):
            with self.subTest(failure=repr(failure)):
                self.assertEqual(self.fetch(failure, failure, FakeResponse(200, b"{}")), b"{}")
                self.assertEqual((len(self.urls), self.sleeps), (3, [5, 10]))
                with self.assertRaises(nws_alerts.AlertFetchError) as caught:
                    self.fetch(failure, failure, failure)
                self.assertEqual((caught.exception.kind, len(self.urls)), ("upstream", 3))

    def test_a_refused_county_list_is_a_configuration_failure_without_retry(self):
        with self.assertRaises(nws_alerts.AlertFetchError) as caught:
            self.fetch(FakeResponse(400))
        self.assertEqual((caught.exception.kind, caught.exception.status_code, len(self.urls)), ("config", 400, 1))

    def test_other_answers_are_not_retried(self):
        for status in (301, 403, 404):
            with self.subTest(status=status), self.assertRaises(nws_alerts.AlertFetchError) as caught:
                self.fetch(FakeResponse(status))
            self.assertEqual((caught.exception.kind, len(self.urls)), ("upstream", 1))

    def test_no_retry_starts_that_cannot_finish_inside_the_limit(self):
        with self.assertRaises(nws_alerts.AlertFetchError):
            self.fetch(FakeResponse(503), FakeResponse(200, b"{}"), budget=4)
        self.assertEqual((len(self.urls), self.sleeps), (1, []))

    def test_every_response_is_closed(self):
        good, bad = FakeResponse(200, b"{}"), FakeResponse(503)
        self.fetch(bad, good)
        self.assertTrue(good.closed and bad.closed)

    def test_an_oversized_body_is_refused(self):
        with patch.object(nws_alerts, "MAX_BODY_BYTES", 10), self.assertRaises(nws_alerts.AlertFetchError) as caught:
            self.fetch(FakeResponse(200, b"x" * 11))
        self.assertIn("too large", str(caught.exception))


class TimeLimitTests(unittest.TestCase):
    """Real threads and a real clock: per-operation socket timeouts would not catch either case."""

    def setUp(self):
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def elapsed(self, get, budget):
        started = time.monotonic()
        with self.assertRaises(nws_alerts.AlertFetchError) as caught:
            nws_alerts.fetch_alerts(get, ["KSC143"], budget=budget)
        return time.monotonic() - started, caught.exception

    def test_a_connection_that_never_answers_ends_at_the_limit(self):
        def get(url, timeout, stream):           # e.g. a name lookup, which no socket timeout covers
            self.release.wait(30)
            raise requests.ConnectionError("late")
        seconds, error = self.elapsed(get, 0.3)
        self.assertLess(seconds, 3)
        self.assertIn("no complete answer within", str(error))

    def test_a_body_that_drips_forever_ends_at_the_limit(self):
        release = self.release

        class Dripping(FakeResponse):
            def iter_content(self, size):
                while not release.wait(0.02):      # every read succeeds quickly
                    yield b" "
        seconds, error = self.elapsed(lambda *a, **k: Dripping(200), 0.3)
        self.assertLess(seconds, 3)
        self.assertEqual((error.kind, error.status_code), ("upstream", 200))

    def test_delays_count_against_the_limit(self):
        with patch.object(nws_alerts, "RETRY_DELAYS", (0.1, 0.1)), patch.object(nws_alerts, "ATTEMPT_SECONDS", 0.2):
            seconds, _error = self.elapsed(lambda *a, **k: self.release.wait(30), 0.45)
        self.assertLess(seconds, 3)

    def test_the_worst_case_fits_the_documented_limit(self):
        self.assertEqual(nws_alerts.FETCH_BUDGET_SECONDS, 45)
        self.assertLess(nws_alerts.FETCH_BUDGET_SECONDS + update_local_wx_data.COORDINATOR_TIMEOUT_SECONDS, 600)


class EnvelopeTests(PollerHarness):
    """E4: an HTTP 200 that is not a complete alert list never clears anything."""

    NOT_AN_ALERT_LIST = {
        "no features": {"type": "FeatureCollection"},
        "features null": {"type": "FeatureCollection", "features": None},
        "features object": {"type": "FeatureCollection", "features": {}},
        "problem document": {"type": "https://api.weather.gov/problems/UnexpectedProblem", "title": "Unexpected"},
        "no type": {"features": []},
        "empty object": {}, "list": [], "null": None, "text": "ok",
    }

    def test_an_answer_without_a_valid_feature_list_keeps_everything(self):
        self.cycle(feature())
        before = {p.name: p.read_bytes() for p in (self.tmp / "active_watches_warnings.json", self.tmp / "alert.txt",
                                                   self.tmp / "warn.txt")}
        bodies = {name: json.dumps(data).encode() for name, data in self.NOT_AN_ALERT_LIST.items()}
        bodies.update({"empty body": b"", "html": b"<html></html>", "cut off": envelope([feature()])[:200],
                       "deeply nested": b"[" * 200000})
        for name, body in bodies.items():
            with self.subTest(answer=name):
                self.body(body)
                self.assertEqual({n: (self.tmp / n).read_bytes() for n in before}, before)
                self.assertEqual((self.status()["ok"], self.status()["kind"]), (False, "upstream"))

    def test_a_first_answer_without_features_creates_no_snapshot(self):
        self.body(b'{"type": "FeatureCollection"}')
        self.assertFalse((self.tmp / "active_watches_warnings.json").exists())

    def test_a_valid_empty_list_is_the_only_all_clear(self):
        self.cycle(feature())
        self.assertEqual(self.cycle(), [])
        self.assertIs(self.status()["ok"], True)
        self.assertFalse((self.tmp / "alert.txt").exists())

    def test_a_next_page_means_absence_proves_nothing(self):
        self.cycle(feature(etn="0001"))
        entries = self.partial(feature(etn="0002", what="Second tornado."))
        self.assertEqual([e["key"] for e in entries], ["KTOP.TO.W.0001", "KTOP.TO.W.0002"])
        self.assertEqual((self.status()["ok"], self.status()["kind"]), (False, "partial"))

    #: The NWS schema's PaginationInfo is an object with exactly one member, "next", a URI.
    INVALID_PAGINATION = {
        "null": None, "true": True, "false": False, "zero": 0, "number": 3, "empty text": "", "text": "next",
        "empty list": [], "list": ["https://api.weather.gov/alerts?cursor=x"], "empty object": {},
        "other member": {"previous": "https://api.weather.gov/alerts?cursor=x"},
        "additional member": {"next": "https://api.weather.gov/alerts?cursor=x", "total": 3},
        **{f"next {value!r}": {"next": value} for value in (
            None, True, False, 0, 1, 2.5, "", " ", "next", "/alerts?cursor=x", "alerts", "https://", "https:///alerts",
            "ftp://api.weather.gov/alerts", "javascript:0", "https://api.weather.gov/a b", "https://[bad/alerts",
            "https://api.weather.gov/\n", [], ["https://api.weather.gov/alerts?cursor=x"], {},
            {"href": "https://api.weather.gov/alerts?cursor=x"})},
    }

    def test_invalid_pagination_never_proves_that_an_answer_is_complete(self):
        for name, value in self.INVALID_PAGINATION.items():
            with self.subTest(pagination=name):
                self.cycle(feature(ident="A", etn="0001"))
                self.body(envelope([], pagination=value))
                self.assertEqual([e["key"] for e in self.snapshot()], ["KTOP.TO.W.0001"])
                self.assertTrue((self.tmp / "alert.txt").exists())
                status = self.status()
                self.assertEqual((status["ok"], status["kind"]), (False, "partial"))
                self.assertIn("pagination information is not valid", status["error"])

    def test_invalid_pagination_still_admits_additions_and_verified_cancellations(self):
        for value in (None, {}, {"next": False}):
            with self.subTest(pagination=value):
                self.cycle(feature(ident="A", etn="0001", sent=NOW - timedelta(minutes=9)),
                           feature(ident="B", etn="0002", sent=NOW - timedelta(minutes=9)))
                self.body(envelope([feature(ident="C", etn="0003", what="Third tornado."),
                                    feature(ident="A2", etn="0001", action="CAN", message_type="Cancel")],
                                   pagination=value))
                self.assertEqual([e["key"][-4:] for e in self.snapshot()], ["0002", "0003"])
                (self.tmp / "nws_alert_history.json").unlink(missing_ok=True)

    def test_a_valid_next_page_is_reported_as_such(self):
        for address in ("https://api.weather.gov/alerts?cursor=eyJ0%3D&limit=500", "http://api.weather.gov/alerts"):
            self.cycle(feature())
            self.body(envelope([], pagination={"next": address}))
            self.assertEqual(len(self.snapshot()), 1)
            self.assertIn("further pages", self.status()["error"])

    def test_an_answer_without_pagination_is_complete(self):
        self.cycle(feature())
        self.body(envelope([]))
        self.assertEqual((self.snapshot(), self.status()["ok"]), ([], True))

    def test_recovery_after_each_kind_of_failure(self):
        self.cycle(feature())
        for body, status in ((b"{}", 200), (b"", 503), (b"", 400)):
            self.body(body, status)
            self.assertIs(self.status()["ok"], False)
            self.cycle(feature())
            self.assertIs(self.status()["ok"], True)


class ConfigurationFailureTests(PollerHarness):
    def test_an_unusable_county_list_is_a_failure_not_an_empty_answer(self):
        self.cycle(feature())
        before = self.snapshot()
        self.counties(problems=["KSC998 is not in the NWS county list."])
        self.feed()                                # would be an all-clear if it were requested
        with patch.object(update_local_wx_data.session, "get") as get:
            update_local_wx_data.update_wx_alerts()
        get.assert_not_called()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((self.status()["ok"], self.status()["kind"]), (False, "config"))
        self.assertIn("KSC998", self.status()["error"])
        self.assertEqual(self.coordinator_runs, 2)

    def test_the_record_names_the_counties_of_the_last_complete_answer(self):
        self.counties("KSC143")
        self.cycle(feature())
        self.counties("KSC143", "MOC021")
        self.feed(status_code=503)
        update_local_wx_data.update_wx_alerts()
        record = self.status()
        self.assertEqual((record["counties"], record["last_complete"]["counties"]), (["KSC143", "MOC021"], ["KSC143"]))
        self.cycle(feature())
        self.assertEqual(self.status()["last_complete"]["counties"], ["KSC143", "MOC021"])

    def test_the_request_uses_the_configured_counties(self):
        self.counties(*WRJE_COUNTIES)
        with patch.object(update_local_wx_data.session, "get", return_value=FakeResponse(200, envelope([]))) as get:
            update_local_wx_data.update_wx_alerts()
        self.assertEqual(get.call_args.args, (nws_alerts.alerts_url(WRJE_COUNTIES),))


if __name__ == "__main__":
    unittest.main()
