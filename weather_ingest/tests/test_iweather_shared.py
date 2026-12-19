"""The modules the Admin and the announcers share: spoken identity, the station-local file, products."""
import fcntl
import json
import tempfile
import unittest
from pathlib import Path

from isadoraair import wx_announcement, wx_products, wx_station_config

KOGR = {"spoken_station_name": "Oak Grove Radio", "spoken_frequency": "ninety-eight point five",
        "spoken_locality": "Minneapolis"}
CLAIRA = {"name": "Claira", "signoff": "I'm Claira Sky."}
EXAMPLE = Path(__file__).resolve().parents[2] / "deploy" / "iweather-station.example.json"


class AnnouncementTests(unittest.TestCase):
    def test_the_standard_signoff_is_word_for_word_kogrs(self):
        self.assertEqual(wx_announcement.closing(KOGR, CLAIRA, 9),
                         "For Oak Grove Radio ninety-eight point five, I'm Claira Sky.")
        self.assertEqual(wx_announcement.opening(KOGR, CLAIRA, 9), "")

    def test_a_station_without_an_identity_names_nobody(self):
        self.assertEqual(wx_announcement.closing({}, CLAIRA, 9), "I'm Claira Sky.")
        self.assertEqual(wx_announcement.closing({}, {"name": "", "signoff": None}, 9), "")
        self.assertEqual(wx_announcement.closing({"spoken_station_name": "Test FM"}, {}, 9),
                         "You're listening to Test FM.")

    def test_own_introduction_signoff_and_greeting(self):
        identity = {**KOGR, "time_of_day_greeting": True, "forecast_intro": "This is {announcer} with {locality} weather.",
                    "forecast_signoff": "{station_name}, {frequency}. {announcer_signoff}"}
        for hour, part in ((0, "morning"), (11, "morning"), (12, "afternoon"), (16, "afternoon"), (17, "evening")):
            self.assertEqual(wx_announcement.opening(identity, CLAIRA, hour),
                             f"Good {part}. This is Claira with Minneapolis weather.")
        self.assertEqual(wx_announcement.closing(identity, CLAIRA, 9),
                         "Oak Grove Radio, ninety-eight point five. I'm Claira Sky.")

    def test_only_the_listed_placeholders_and_no_template_language(self):
        self.assertEqual(wx_announcement.problems("From {station_name}, {time_of_day}.", KOGR), [])
        for text in ("{passkey}", "{{ 7*7 }}", "{% now %}", "{station_name.__class__}", "{station_name!r}",
                     "{station_name", "a\nb", "x" * 301, "{0}"):
            with self.subTest(text=text[:20]):
                self.assertTrue(wx_announcement.problems(text, KOGR))
        self.assertTrue(wx_announcement.problems("{frequency}", {}))            # its setting is blank
        self.assertEqual(wx_announcement.render("{station_name}", {"station_name": "{announcer}"}), "{announcer}")


class StationFileTests(unittest.TestCase):
    def load(self, content, mode=0o640):
        with tempfile.TemporaryDirectory() as holder:
            path = Path(holder) / "iweather.json"
            path.write_text(content if isinstance(content, str) else json.dumps(content))
            path.chmod(mode)
            return wx_station_config.load(path)

    def test_the_file_is_optional_and_the_shipped_example_is_valid(self):
        missing = wx_station_config.load("/nonexistent/iweather.json")
        self.assertEqual((missing.state, missing.gateway_restricted), ("missing", False))
        self.assertEqual(self.load(EXAMPLE.read_text()).state, "ok")

    def test_settings_are_read(self):
        got = self.load({"gw3000": {"passkey": "ABC", "allowed_networks": ["192.0.2.7", "198.51.100.0/24"]}})
        self.assertEqual((got.state, got.passkey, len(got.allowed_networks), got.readable_by_everyone),
                         ("ok", "ABC", 2, False))
        self.assertTrue(self.load({}, mode=0o644).readable_by_everyone)

    def test_a_mistake_makes_the_file_invalid_without_repeating_its_values(self):
        for content in ("{", "[]", {"gw3000": {"pass_key": "S3CRET"}}, {"gw3000": {"passkey": ["S3CRET"]}},
                        {"gw3000": {"allowed_networks": ["S3CRET"]}}, {"gw3000": {"allowed_networks": "S3CRET"}},
                        {"nws": {"contact": "S3CRET"}}, {"S3CRET": {}}, '{"gw3000": "S3CRET"}'):
            with self.subTest(content=str(content)[:40]):
                got = self.load(content)
                self.assertEqual(got.state, "invalid")
                self.assertTrue(got.problems)
                self.assertNotIn("S3CRET", " ".join(got.problems) + repr(got))


class ClientIdentityTests(unittest.TestCase):
    def test_the_contact_is_optional_and_can_never_break_the_header(self):
        self.assertEqual(wx_station_config.user_agent("weather@example.org"),
                         "IsadoraAir-iWeather/1.0 (weather@example.org)")
        for contact in ("", None, "a\r\nX-Header: 1", "a b@example.org"):
            self.assertEqual(wx_station_config.user_agent(contact), "IsadoraAir-iWeather/1.0")


class ProductTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.dir = Path(holder.name)
        self.audio = self.dir / "forecast.flac"
        self.audio.write_bytes(b"published")
        self.product = wx_products.FORECAST

    def confirm(self, words="Sunny.", voice="v", title="t", now=1100.0):
        return wx_products.confirm_unchanged(self.dir, self.product, self.audio, words, voice, title, now)

    def test_only_an_explicit_off_is_off(self):
        for choice, off in ((False, True), (True, False), (None, False)):
            self.assertIs(wx_products.switched_off({"products": {"forecast": choice}}, self.product), off)
        self.assertFalse(wx_products.switched_off({}, self.product))

    def test_unchanged_words_keep_the_audio_and_renew_its_confirmation(self):
        self.assertFalse(self.confirm())                                        # nothing is known about it yet
        wx_products.record_published(self.dir, self.product, self.audio, "Sunny.", "v", "t", now=1000.0)
        self.assertTrue(self.confirm())
        self.assertEqual(wx_products.confirmed_at(self.dir, self.product, self.audio), 1100.0)

    def test_anything_different_is_rendered_again(self):
        wx_products.record_published(self.dir, self.product, self.audio, "Sunny.", "v", "t", now=1000.0)
        self.assertFalse(self.confirm(words="Rain."))
        self.assertFalse(self.confirm(voice="w"))
        self.assertFalse(self.confirm(now=1000.0 + wx_products.MAX_REUSE_SECONDS))
        self.assertFalse(self.confirm(now=900.0))
        self.audio.write_bytes(b"something else")
        self.assertFalse(self.confirm())
        self.assertIsNone(wx_products.confirmed_at(self.dir, self.product, self.audio))
        self.audio.unlink()
        self.assertFalse(self.confirm())

    def test_one_routine_synthesis_at_a_time_without_ever_blocking_for_good(self):
        with open(self.dir / wx_products.SLOT_FILENAME, "a") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            waits = []

            def release(seconds):
                waits.append(seconds)
                fcntl.flock(other, fcntl.LOCK_UN)
            with wx_products.routine_speech_slot(self.dir, 60, release) as held:
                self.assertTrue(held)
            self.assertEqual(waits, [1])
            fcntl.flock(other, fcntl.LOCK_EX)
            with wx_products.routine_speech_slot(self.dir, 0) as held:
                self.assertFalse(held)
        with wx_products.routine_speech_slot(self.dir / "absent") as held:
            self.assertFalse(held)


if __name__ == "__main__":
    unittest.main()
