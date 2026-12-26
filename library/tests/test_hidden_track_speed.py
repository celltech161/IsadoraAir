"""Hidden Track Detection: the fast paths give the slow paths' answers (r0188).

The detector is the authority. These tests hold the parser, the NumPy checks and the early rejection to it and to the
loader of r0187, which is copied below."""
import json
import math
import random
import re
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from library.models import Artist, Category, CategoryKind, Track
from library.services import hidden_track_detection as h
from library.tests.test_hidden_track_detection import DEFAULT_KWARGS, build_envelope, write_waveform_json

GATE = {name: DEFAULT_KWARGS[name] for name in ("silence_threshold_db", "min_silence_seconds", "min_position_seconds")}


def gate(times, db, **kwargs):
    return h.can_contain_gap(h._finite_array(times), h._finite_array(db), **{**GATE, **kwargs})


def has_span(times, db, *, silence_threshold_db, min_silence_seconds, min_position_seconds):
    """What the gate stands for, by the detector's own functions."""
    spans = h._find_quiet_spans(times, [v <= silence_threshold_db for v in db])
    return any(h._span_extent(times, a, b) >= min_silence_seconds and times[a] >= min_position_seconds for a, b in spans)


def cumulative_r0187(times, envelope_db, threshold):
    cumulative = [0.0] * (len(times) + 1)
    for i in range(len(times)):
        width = h._trailing_width(times, i) if envelope_db[i] >= threshold else 0.0
        cumulative[i + 1] = cumulative[i] + width
    return cumulative


def load_r0187(path):
    """r0187's load_envelope: (skip reason, times, levels, duration)."""
    def finite(values):
        return all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in values)
    reason = h.WaveformSkipReason
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return reason.INVALID_JSON, [], [], None
    if not isinstance(payload, dict):
        return reason.INVALID_JSON, [], [], None
    times, db = payload.get("envelope_times"), payload.get("envelope_db")
    if not times or not db or not isinstance(times, list) or not isinstance(db, list):
        return reason.MISSING_ENVELOPE, [], [], None
    if len(times) != len(db):
        return reason.LENGTH_MISMATCH, [], [], None
    if not finite(times) or not finite(db):
        return reason.NON_FINITE, [], [], None
    duration = payload.get("analysis_duration")
    if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
        duration = times[-1]
    if len(times) < 2 or not duration or duration <= 0:
        return reason.INSUFFICIENT_DATA, [], [], None
    return None, times, db, float(duration)


class EarlyRejectionTests(SimpleTestCase):
    def test_random_envelopes_give_the_detectors_spans(self):
        rng = random.Random(188)
        seen = {True: 0, False: 0}
        found = 0
        for _ in range(1500):
            step = rng.choice((0.01, 0.02, 0.05, 0.05, 0.25, 1.0))
            scale = max(1.0, step / 0.05)
            spec = [(rng.choice((0.05, 0.5, 1.45, 1.5, 1.55, 3, 8, 19.95, 20, 20.05, 40)) * (scale if rng.random() < 0.2 else 1),
                     rng.choice((-10.0, -34.99, -35.0, -35.01, -49.99, -50.0, -50.01, -70.0, -120.0)))
                    for _ in range(rng.randint(1, 14))]
            times, db = build_envelope(spec, step=step)
            if len(times) < 2:
                continue
            if rng.random() < 0.3:  # uneven windows
                t, times = 0.0, []
                for _ in db:
                    t += step * rng.uniform(0.2, 3)
                    times.append(t)
            kwargs = dict(silence_threshold_db=rng.choice((-50.0, -49.99, -70.0, -120.0)),
                          min_silence_seconds=rng.choice((1.0, 5.0, 20.0)),
                          min_position_seconds=rng.choice((0.0, 10.0, 60.0)))
            passed = gate(times, db, **kwargs)
            self.assertEqual(passed, has_span(times, db, **kwargs))
            candidates = h.detect_hidden_track_candidates(times, db, **{**DEFAULT_KWARGS, **kwargs})
            if not passed:
                self.assertEqual(candidates, [])
            seen[passed] += 1
            found += bool(candidates)
        self.assertGreater(min(seen.values()), 200)
        self.assertGreater(found, 40)

    def test_exactly_at_each_threshold(self):
        for silence, start, expected in ((20.0, 90, True), (19.95, 90, False), (20.0, 60.05, True), (25.0, 59.0, False)):
            times, db = build_envelope([(start, -10.0), (silence, -50.0), (40, -10.0)])
            with self.subTest(silence=silence, start=start):
                self.assertEqual(gate(times, db), expected)
                self.assertEqual(bool(h.detect_hidden_track_candidates(times, db, **DEFAULT_KWARGS)), expected)

    def test_all_quiet_none_quiet_and_two_windows(self):
        self.assertFalse(gate([1.0, 2.0], [-10.0, -10.0]))
        self.assertTrue(gate([100.0, 130.0], [-90.0, -90.0]))
        times, db = build_envelope([(120, -120.0)])
        self.assertFalse(gate(times, db))  # begins before the minimum position

    def test_audio_before_the_gap_is_summed_as_before(self):
        rng = random.Random(7)
        for n in (1, 2, 3, 5000):
            times, t = [], 0.0
            for _ in range(n):
                t += rng.uniform(0.001, 0.3)
                times.append(t)
            db = [rng.uniform(-60, 0) for _ in times]
            self.assertEqual(h._cumulative_active_seconds(times, db, -35.0), cumulative_r0187(times, db, -35.0))
        self.assertEqual(h._cumulative_active_seconds([], [], -35.0), [0.0])


class LoaderTests(SimpleTestCase):
    GOOD = b'{"analysis_duration": 3, "envelope_times": [0.5, 1.5, 2.5], "envelope_db": [-10, -20.5, -120.0]}'
    CASES = {
        "good": GOOD,
        "nan level": GOOD.replace(b"-20.5", b"NaN"),
        "infinite time": GOOD.replace(b"2.5", b"Infinity"),
        "beyond a double": GOOD.replace(b"-20.5", b"-1e999"),
        "boolean": GOOD.replace(b"-20.5", b"true"),
        "text": GOOD.replace(b"-20.5", b'"-20.5"'),
        "null": GOOD.replace(b"-20.5", b"null"),
        "nested": GOOD.replace(b"-20.5", b"[-20.5]"),
        "nan elsewhere": GOOD.replace(b'{"', b'{"next_start": NaN, "', 1),
        "nan duration": GOOD.replace(b"3,", b"NaN,", 1),
        "no duration": GOOD.replace(b"3,", b"null,", 1),
        "negative duration": GOOD.replace(b"3,", b"-3,", 1),
        "70-bit integer": GOOD.replace(b"-20.5", b"-1180591620717411303424"),
        "lone surrogate": GOOD.replace(b'{"', b'{"x": "\\ud800", "', 1),
        "duplicate key": GOOD[:-1] + b', "envelope_db": [-1, -2, -3]}',
        "lengths differ": GOOD.replace(b"-10, ", b""),
        "no levels": GOOD.replace(b"envelope_db", b"other"),
        "not a list": GOOD.replace(b"[-10, -20.5, -120.0]", b'{"a": 1}'),
        "one window": b'{"envelope_times": [0.5], "envelope_db": [-10]}',
        "cut off": GOOD[:-20], "empty": b"", "list": b"[1]", "not utf-8": b'{"a": "\xff"}', "bom": b"\xef\xbb\xbf" + GOOD,
        "small floats": GOOD.replace(b"-20.5", b"-5e-324").replace(b"-10", b"-0.1000000000000000055511151231257827"),
    }

    def compare(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            for name, raw in self.CASES.items():
                path.write_bytes(raw)
                with self.subTest(name):
                    got = h.load_envelope(str(path))
                    self.assertEqual((got.skip_reason, got.times, got.envelope_db, got.duration), load_r0187(path))
                    self.assertEqual(got.ok, got.skip_reason is None)

    def test_same_verdict_and_values_as_r0187(self):
        self.assertIsNotNone(h.jiter, "jiter is pinned in requirements.txt")
        self.compare()

    def test_the_same_without_jiter(self):
        with patch.object(h, "jiter", None):
            self.compare()

    def test_what_used_to_stop_the_scan_is_now_a_skipped_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            for raw, reason in ((b"[" * 200000, h.WaveformSkipReason.INVALID_JSON),
                                (self.GOOD.replace(b"-20.5", b"9" * 400), h.WaveformSkipReason.NON_FINITE)):
                path.write_bytes(raw)
                self.assertEqual(h.load_envelope(str(path)).skip_reason, reason)
            self.assertEqual(h.load_envelope(tmp).skip_reason, h.WaveformSkipReason.FILE_MISSING)
            path.write_bytes(self.GOOD)
            with patch.object(h, "MAX_WAVEFORM_BYTES", 10):
                self.assertEqual(h.load_envelope(str(path)).skip_reason, h.WaveformSkipReason.INVALID_JSON)

    def test_jiter_alone_accepts_nothing_that_python_refuses(self):
        """Without the way back to Python's parser, whatever is accepted is a whole document with the same values."""
        cases = {**self.CASES, "two documents": self.GOOD + self.GOOD, "trailing nul": self.GOOD + b"\0", "trailing comma": self.GOOD[:-1] + b",}",
                 "leading zero": self.GOOD.replace(b"-20.5", b"-020.5"), "bare point": self.GOOD.replace(b"-20.5", b"-20."),
                 "halfway": self.GOOD.replace(b"-20.5", b"-9007199254740993.0"),
                 **{f"cut at {n}": self.GOOD[:n] for n in range(len(self.GOOD))}}
        accepted = 0
        for name, raw in cases.items():
            with self.subTest(name), patch.object(h.json, "loads", side_effect=ValueError("not here")):
                try:
                    value = h._parse(raw)
                except ValueError:
                    continue
            accepted += 1
            self.assertEqual(repr(value), repr(json.JSONDecoder().decode(raw.decode())), name)
        self.assertGreater(accepted, 10)
        self.assertLess(accepted, len(self.CASES))

    def test_jiter_is_pinned_and_used_here_only(self):
        root = Path(settings.BASE_DIR)
        requirements = (root / "requirements.txt").read_text()
        self.assertRegex(requirements, r"(?m)^jiter==\d+\.\d+\.\d+$")
        self.assertNotIn("orjson", requirements)
        users = [p.relative_to(root).as_posix() for p in root.rglob("*.py") if "tests" not in p.parts and "venv" not in p.parts
                 and re.search(r"(?m)^\s*(import|from)\s+(jiter|orjson)\b", p.read_text(errors="replace"))]
        self.assertEqual(users, ["library/services/hidden_track_detection.py"])


@override_settings(SECURE_SSL_REDIRECT=False)
class CountTests(TestCase):
    def test_only_the_first_batch_counts(self):
        kind, _ = CategoryKind.objects.get_or_create(code="test-ht-count", defaults={"name": "Test"})
        category = Category.objects.create(code="HTCOUNT", name="HT Count", kind=kind)
        self.client.force_login(User.objects.create_superuser("htcount", "htcount@example.invalid", "pw"))
        artist, _ = Artist.get_or_create_ci("Count Artist")
        times, db = build_envelope([(10, -10.0)])
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(5):
                path = Path(tmp) / f"{i}.json"
                write_waveform_json(path, times, db)
                Track.objects.create(filepath=f"/tmp/does-not-exist/c{i}.flac", filename=f"c{i}.flac", title=str(i),
                                     artist=artist, category=category, ready2air=True, waveform_path=str(path))
            body = {"silence_threshold_db": "-50", "min_silence_seconds": "20", "resumed_audio_threshold_db": "-35",
                    "min_resumed_audio_seconds": "15", "required_active_ratio_percent": "60",
                    "min_position_seconds": "60", "category": "HTCOUNT"}
            totals, counts, considered = [], [], 0
            with patch.object(h.scan_for_hidden_tracks_batch, "__defaults__", (None, 2)):
                while True:
                    with CaptureQueriesContext(connection) as queries:
                        data = self.client.post(reverse("library:api-hidden-track-scan"), data=body).json()
                    totals.append(data["total_eligible"])
                    counts.append(sum("COUNT(" in q["sql"] for q in queries.captured_queries))
                    considered += data["summary"]["tracks_considered"]
                    if data["is_last_batch"]:
                        break
                    body["cursor"] = data["next_cursor"]
        self.assertEqual((totals, counts, considered), ([5, None, None], [1, 0, 0], 5))
