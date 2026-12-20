"""iWeather Release C: the forecasts' music bed -- the real ffmpeg mix, measured, and wx_forecast.py around it.

The voice is a 1000 Hz tone and the bed a 300 Hz tone, so each can be measured by itself inside the mix.  No TTS, no
station media; synthesis and publication are doubles, the encode and the mix are real."""
import array
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT.parent))
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "lib"))

from isadoraair import wx_products  # noqa: E402
from weather_ingest.tests.test_wx_forecast import wx_forecast  # noqa: E402  (patched import)

import music_bed  # noqa: E402
import speech_audio  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
SR = 44100
VOICE_HZ, BED_HZ = 1000, 300


def ffmpeg(*argv):
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *argv], check=True, capture_output=True)


def tone(path, hz, seconds, amplitude, *, rate=SR, channels=1, extra=()):
    wave = f"{amplitude}*sin(2*PI*{hz}*t)"
    ffmpeg("-f", "lavfi", "-i", f"aevalsrc={'|'.join([wave] * channels)}:s={rate}:d={seconds}", *extra, str(path))


def samples(path):
    """The decoded audio, mixed to mono, as integers."""
    raw = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-ac", "1", "-f", "s16le",
                          "-"], check=True, capture_output=True).stdout
    return array.array("h", raw)


def level(audio, hz, start, seconds=0.5):
    """Amplitude (0..1) of the ``hz`` component in ``[start, start + seconds)``."""
    window = audio[int(start * SR):int((start + seconds) * SR)]
    step = 2 * math.pi * hz / SR
    re = sum(s * math.cos(step * i) for i, s in enumerate(window))
    im = sum(s * math.sin(step * i) for i, s in enumerate(window))
    return 2 * math.hypot(re, im) / len(window) / 32768


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "stream=codec_name,sample_rate,channels:format=duration:format_tags", "-of", "json",
                          str(path)], check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def seconds_of(path):
    return float(probe(path)["format"]["duration"])


class Fixtures(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="isadoraair-musicbed-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.voice = self.tmp / "voice.wav"
        tone(self.voice, VOICE_HZ, 5, 0.25, rate=24000)        # the shape the TTS engine hands over

    def bed(self, name="bed.wav", seconds=30, amplitude=0.25, **kwargs):
        path = self.tmp / name
        tone(path, BED_HZ, seconds, amplitude, **kwargs)
        return path

    def mix(self, bed, gain=-13.0, name="mixed.flac", speech_gain=0.0):
        out = self.tmp / name
        music_bed.mix_flac(self.voice, {"path": str(bed), "gain_db": gain}, out, speech_gain,
                           {"artist": "Station Weather", "title": "3-Day Forecast (Max)"})
        return out


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is not available")
class MixTests(Fixtures):
    def test_timing_with_wav_mp3_and_flac_beds(self):
        for name in ("bed.wav", "bed.mp3", "bed.flac"):
            with self.subTest(bed=name):
                out = self.mix(self.bed(name, channels=2), name=name + ".out.flac")
                info = probe(out)
                stream = info["streams"][0]
                self.assertEqual((stream["codec_name"], stream["sample_rate"], stream["channels"]), ("flac", "44100", 2))
                self.assertAlmostEqual(float(info["format"]["duration"]), 1 + 5 + 3, delta=0.05)
                audio = samples(out)
                intro = level(audio, BED_HZ, 0.3)
                self.assertGreater(intro, 0.03)                                    # music from the start
                self.assertLess(level(audio, VOICE_HZ, 0.3), 0.001)                # the voice has not begun
                self.assertGreater(level(audio, VOICE_HZ, 1.05), 0.1)              # ... and has, at 1 s
                self.assertAlmostEqual(level(audio, BED_HZ, 3.0), intro, delta=intro * 0.02)
                self.assertLess(level(audio, VOICE_HZ, 6.1), 0.001)                # voice over at 6 s
                self.assertAlmostEqual(level(audio, BED_HZ, 7.25), intro * 0.5, delta=intro * 0.06)   # mid-fade
                self.assertLess(level(audio, BED_HZ, 8.9, 0.1), intro * 0.06)      # silence at the end

    def test_the_voice_is_exactly_as_loud_as_without_a_bed(self):
        plain = self.tmp / "plain.flac"
        speech_audio.encode_flac(["-i", str(self.voice)], plain, 4.0, {})
        mixed = self.mix(self.bed(), speech_gain=4.0)
        self.assertAlmostEqual(seconds_of(plain), 1 + 5, delta=0.05)
        for start in (1.1, 3.0, 5.4):
            self.assertAlmostEqual(level(samples(mixed), VOICE_HZ, start), level(samples(plain), VOICE_HZ, start),
                                   delta=0.002)

    def test_bed_gain_is_relative_to_the_file_and_independent_of_the_voice(self):
        bed = self.bed(channels=2)
        unity, default = samples(self.mix(bed, gain=0.0, name="a.flac")), samples(self.mix(bed, name="b.flac"))
        self.assertAlmostEqual(level(unity, BED_HZ, 0.3), 0.25, delta=0.003)
        self.assertAlmostEqual(level(default, BED_HZ, 0.3), 0.25 * 10 ** (-13 / 20), delta=0.002)
        self.assertAlmostEqual(level(unity, VOICE_HZ, 2.0), level(default, VOICE_HZ, 2.0), delta=0.002)

    def test_a_short_bed_is_repeated_to_the_end(self):
        tone(self.voice, VOICE_HZ, 30, 0.25, rate=24000)
        out = self.mix(self.bed(seconds=12, channels=2))       # loops start 10 s apart: in phase, so level is steady
        self.assertAlmostEqual(seconds_of(out), 34, delta=0.05)
        audio = samples(out)
        intro = level(audio, BED_HZ, 0.3)
        for second in range(0, 31):
            self.assertAlmostEqual(level(audio, BED_HZ, second), intro, delta=intro * 0.05, msg=f"at {second} s")

    def test_the_finished_mix_is_peak_limited(self):
        loud = self.bed(amplitude=0.95, channels=2)
        audio = samples(self.mix(loud, gain=6.0, speech_gain=12.0))
        self.assertLessEqual(max(abs(s) for s in audio), int(speech_audio.LIMITER_CEILING * 32768) + 40)

    def test_the_bed_s_own_tags_never_reach_the_recording(self):
        bed = self.bed("tagged.mp3", extra=("-metadata", "title=Some Song", "-metadata", "album=Some Album"))
        tags = {k.lower(): v for k, v in probe(self.mix(bed))["format"]["tags"].items()}
        self.assertEqual((tags["artist"], tags["title"]), ("Station Weather", "3-Day Forecast (Max)"))
        self.assertNotIn("album", tags)

    def test_an_unusable_bed_is_refused(self):
        (self.tmp / "not-audio.mp3").write_text("this is not audio")
        for path, message in ((self.tmp / "absent.wav", "cannot be read"),
                              (self.tmp / "not-audio.mp3", "cannot be read"),
                              (self.bed("short.wav", seconds=5), "shorter than 10 seconds")):
            with self.subTest(path=path.name):
                with self.assertRaisesRegex(music_bed.MusicBedError, message):
                    self.mix(path)
        with self.assertRaisesRegex(music_bed.MusicBedError, "No music bed file"):
            self.mix("")

    def test_copies_cover_the_recording(self):
        self.assertEqual(music_bed.copies_needed(60, 44), 1)
        self.assertEqual(music_bed.copies_needed(12, 34), 5)            # 4 would just reach; one spare
        for bed, total in ((10, 11), (10.5, 300), (31, 62)):
            copies = music_bed.copies_needed(bed, total)
            self.assertGreaterEqual(copies * bed - (copies - 1) * music_bed.CROSSFADE_SECONDS, total)

    def test_configuration(self):
        self.assertIsNone(music_bed.configured({}))
        self.assertIsNone(music_bed.configured({"forecast_music_bed": {"enabled": False, "path": "/x.wav"}}))
        self.assertEqual(music_bed.configured({"forecast_music_bed": {"enabled": True, "path": "/x.wav",
                                                                      "gain_db": -9}}),
                         {"path": "/x.wav", "gain_db": -9.0})


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is not available")
class ForecastHarness(Fixtures):
    """wx_forecast.main() with a fixed announcement: what is published, what is reused, what is reported."""

    MODE = "3day"

    def setUp(self):
        super().setUp()
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.library = self.tmp / "music"
        self.asset = self.bed(channels=2)
        self.published = self.library / "WxForecast" / "forecast.flac"
        self.syntheses, self.deliveries, self.text = 0, 0, "Sunny, with a high of fifty."
        self.cfg = {"products": {}, "forecast_music_bed": {"enabled": True, "path": str(self.asset), "gain_db": -13.0}}
        patches = [
            patch.object(wx_forecast, "DATA_DIR", self.data),
            patch.object(wx_forecast, "LIBRARY_ROOT", self.library),
            patch.object(wx_forecast, "CFG", self.cfg),
            patch.object(wx_forecast, "resolve_voice", return_value=("day", {"name": "Max", "logical_voice": "m"})),
            patch.object(wx_forecast, "build_announcement", side_effect=lambda mode, voice: (
                self.text, {"source_kind": "live", "source_age_seconds": 0, "used_fallback": False})),
            patch.object(wx_forecast, "generate_wav_with_piper", side_effect=self._synthesize),
            patch.object(wx_forecast, "deliver", side_effect=self._deliver),
            patch.object(wx_forecast, "notify"),
            patch.object(sys, "argv", ["wx_forecast.py", "--mode", self.MODE, "--voice", "auto"]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _synthesize(self, text, wav_path, voice):
        self.syntheses += 1
        shutil.copy(self.voice, wav_path)
        return True

    def _deliver(self, path, category, filename, **kwargs):
        self.deliveries += 1
        dest = self.library / category / filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, dest)
        return dest

    def run_forecast(self):
        self.assertTrue(wx_forecast.main())
        return round(seconds_of(self.published))

    def status(self):
        return wx_products.read_music_bed_status(self.data, self.MODE)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is not available")
class ForecastRenderTests(ForecastHarness):
    def test_without_a_bed_the_recording_and_its_identity_are_what_they_were(self):
        self.cfg["forecast_music_bed"]["enabled"] = False
        self.assertEqual(self.run_forecast(), 1 + 5)
        direct = self.tmp / "direct.flac"
        speech_audio.encode_flac(["-i", str(self.voice)], direct, speech_audio.gain_db_for("forecast", None), {})
        self.assertEqual(samples(self.published), samples(direct))
        record = json.loads((self.data / "rendered" / "WxForecast.json").read_text())
        legacy = hashlib.sha256(json.dumps([self.text, "m", "3-Day Forecast (Max)"]).encode()).hexdigest()
        self.assertEqual(record["words"], legacy)               # nothing is rendered again merely by upgrading
        self.assertIsNone(self.status())
        tone(self.asset, BED_HZ, 40, 0.1)                       # a disabled bed's file is irrelevant
        self.cfg["forecast_music_bed"]["gain_db"] = -3.0
        self.run_forecast()
        self.assertEqual(self.syntheses, 1)

    def test_a_mixed_recording_is_reused_until_something_about_the_bed_changes(self):
        self.assertEqual(self.run_forecast(), 1 + 5 + 3)
        self.assertEqual((self.status()["ok"], self.status()["problem"]), (True, None))
        self.run_forecast()
        self.assertEqual(self.syntheses, 1)
        self.cfg["forecast_music_bed"]["gain_db"] = -9.0
        self.run_forecast()
        self.assertEqual(self.syntheses, 2)
        replacement = self.bed("new.wav", seconds=30, amplitude=0.1, channels=2)
        os.replace(replacement, self.asset)                      # another recording at the same path
        self.run_forecast()
        self.assertEqual(self.syntheses, 3)
        other = self.bed("other.wav", channels=2)
        self.cfg["forecast_music_bed"]["path"] = str(other)
        self.run_forecast()
        self.assertEqual(self.syntheses, 4)
        with patch.object(wx_products, "BED_ALGORITHM", wx_products.BED_ALGORITHM + 1):
            self.run_forecast()
        self.assertEqual(self.syntheses, 5)
        self.cfg["forecast_music_bed"]["enabled"] = False
        self.assertEqual(self.run_forecast(), 1 + 5)
        self.assertEqual(self.syntheses, 6)

    def test_a_missing_bed_publishes_voice_only_reports_and_recovers(self):
        self.run_forecast()
        kept = self.asset.read_bytes()
        self.asset.unlink()
        self.assertEqual(self.run_forecast(), 1 + 5)
        self.assertFalse(self.status()["ok"])
        self.assertIn("cannot be read", self.status()["problem"])
        self.assertEqual(self.run_forecast(), 1 + 5)             # the fallback is never taken as good enough
        self.assertEqual(self.syntheses, 3)
        self.asset.write_bytes(kept)
        self.assertEqual(self.run_forecast(), 1 + 5 + 3)
        self.assertTrue(self.status()["ok"])
        self.run_forecast()
        self.assertEqual(self.syntheses, 4)

    def test_a_failed_mix_falls_back_to_voice_only(self):
        with patch.object(music_bed, "ffmpeg_args", return_value=["ffmpeg", "-not-an-option"]):
            self.assertEqual(self.run_forecast(), 1 + 5)
        self.assertIn("Mixing failed", self.status()["problem"])

    def test_when_nothing_can_be_encoded_the_last_recording_stays(self):
        self.run_forecast()
        before = self.published.read_bytes()
        self.text = "Rain."
        with patch.object(music_bed, "mix_flac", side_effect=music_bed.MusicBedError("broken")), \
                patch.object(wx_forecast, "convert_to_flac", return_value=False):
            self.assertFalse(wx_forecast.main())
        self.assertEqual((self.published.read_bytes(), self.deliveries), (before, 1))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is not available")
class ManualRegenerationTests(ForecastHarness):
    """wx_forecast.py --manual, and the lock it shares with the timers."""

    def manual(self, job="job-1"):
        with patch.object(sys, "argv", ["wx_forecast.py", "--mode", self.MODE, "--voice", "auto", "--manual", job]):
            return wx_forecast.main()

    def progress(self):
        return wx_products.read_regeneration(self.data, self.MODE)

    def test_it_renders_although_nothing_changed_and_says_how_it_went(self):
        self.run_forecast()
        states = []
        real = wx_products.write_regeneration
        with patch.object(wx_products, "write_regeneration",
                          side_effect=lambda d, m, r: (states.append(r["state"]), real(d, m, r))):
            self.assertTrue(self.manual())
        self.assertEqual(self.syntheses, 2)
        self.assertEqual(states, ["rendering", "mixing", "publishing", "done"])
        self.assertEqual((self.progress()["job"], self.progress()["message"]), ("job-1", "Published with the music bed."))

    def test_voice_only_fallback_and_failure_are_reported(self):
        self.asset.unlink()
        self.assertTrue(self.manual())
        self.assertIn("Published as voice only", self.progress()["message"])
        with patch.object(wx_forecast, "deliver", side_effect=RuntimeError("disk full")):
            self.assertFalse(self.manual("job-2"))
        self.assertEqual((self.progress()["state"], self.progress()["job"]), ("failed", "job-2"))
        self.assertIn("disk full", self.progress()["message"])

    def test_an_unexpected_error_is_reported_too(self):
        with patch.object(wx_forecast, "build_announcement", side_effect=KeyError("surprise")):
            with self.assertRaises(KeyError):
                self.manual()
        self.assertEqual(self.progress()["state"], "failed")

    def test_only_one_run_renders_a_forecast_at_a_time(self):
        with wx_products.render_lock(self.data, self.MODE, 0) as held, \
                patch.object(wx_products, "MANUAL_WAIT_SECONDS", 0), patch.object(wx_products, "RENDER_WAIT_SECONDS", 0):
            self.assertTrue(held)
            self.assertFalse(self.manual())
            self.assertFalse(wx_forecast.main())                   # the timer's run
            self.assertEqual((self.syntheses, self.deliveries), (0, 0))
            self.assertIn("already being rendered", self.progress()["message"])
        with wx_products.render_lock(self.data, "1day", 0):        # the other forecast does not block this one
            self.assertTrue(wx_forecast.main())

    def test_a_lock_that_cannot_be_established_renders_and_publishes_nothing(self):
        self.run_forecast()
        before = self.published.read_bytes()
        lock = self.data / wx_products.RENDER_LOCK_FILENAME.format(mode=self.MODE)
        lock.unlink()
        lock.mkdir()                                                   # cannot be opened for writing
        with self.assertRaises(wx_products.RenderLockUnavailable):
            with wx_products.render_lock(self.data, self.MODE, 0):
                self.fail("rendered without a lock")
        self.assertFalse(self.manual())
        self.assertFalse(wx_forecast.main())                           # the timer's run
        self.assertEqual((self.syntheses, self.deliveries), (1, 1))
        self.assertEqual(self.published.read_bytes(), before)
        self.assertEqual(self.progress()["state"], "failed")
        self.assertIn("previous recording stays", self.progress()["message"])
        self.assertIn("cannot be opened", wx_forecast.notify.call_args.args[1])

    def test_a_lock_that_cannot_be_taken_fails_closed_too(self):
        with patch.object(wx_products.fcntl, "flock", side_effect=OSError(37, "No locks available")):
            self.assertFalse(wx_forecast.main())
        self.assertEqual((self.syntheses, self.deliveries), (0, 0))
        self.assertIn("No locks available", wx_forecast.notify.call_args.args[1])

    def test_the_recorded_refresh_command_is_the_timer_s_not_the_manual_one(self):
        with patch.object(wx_forecast.nws_alerts, "record_alert_words") as record:
            self.manual()
        self.assertEqual(record.call_args.args[4], ["wx_forecast.py", "--mode", "3day", "--voice", "auto"])


class OnlyForecastsGetABedTests(unittest.TestCase):
    def test_no_other_producer_mixes_one(self):
        for name in ("current_temp.py", "wx_alert.py", "wx_alert_beep.py", "amber_alert.py"):
            path = PROJECT_ROOT / name
            if path.exists():
                self.assertNotIn("music_bed", path.read_text(), name)


if __name__ == "__main__":
    unittest.main()
