"""r0199: what each ALSA control can do decides how it is set, and only what the card then reports counts as done."""
import re
from html.parser import HTMLParser
from subprocess import TimeoutExpired
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from hardware import devices
from hardware.models import AudioInput, AudioOutput
from hardware.tests.amixer_support import Control, amixer, headset, scarlett_solo
from monitoring.models import SystemEvent

# `amixer scontents` of a desktop card, as recorded.
HDA = """\
Simple mixer control 'Master',0
  Capabilities: pvolume pvolume-joined pswitch pswitch-joined
  Playback channels: Mono
  Limits: Playback 0 - 74
  Mono: Playback 74 [100%] [0.00dB] [on]
Simple mixer control 'Headphone',1
  Capabilities: pvolume pswitch
  Playback channels: Front Left - Front Right
  Limits: Playback 0 - 74
  Mono:
  Front Left: Playback 37 [50%] [-27.75dB] [on]
  Front Right: Playback 74 [100%] [0.00dB] [off]
Simple mixer control 'Mic Boost',0
  Capabilities: volume
  Playback channels: Front Left - Front Right
  Capture channels: Front Left - Front Right
  Limits: 0 - 4
  Front Left: 1 [25%] [10.00dB]
  Front Right: 1 [25%] [10.00dB]
Simple mixer control 'IEC958',2
  Capabilities: pswitch pswitch-joined
  Playback channels: Mono
  Mono: Playback [on]
Simple mixer control 'Capture',1
  Capabilities: cvolume cswitch
  Capture channels: Front Left - Front Right
  Limits: Capture 0 - 80
  Front Left: Capture 80 [100%] [6.00dB] [off]
  Front Right: Capture 80 [100%] [6.00dB] [off]
Simple mixer control 'Line Out Mic Switch',0
  Capabilities: enum
  Items: 'Disabled' 'Line Out+Speaker'
  Item0: 'Disabled'
Simple mixer control 'Input Source',1
  Capabilities: cenum
  Items: 'Mic' 'Line' 'Stereo Mix'
  Item0: 'Line'
Simple mixer control 'D10s ',0
  Capabilities: pvolume pvolume-joined pswitch pswitch-joined
  Playback channels: Mono
  Limits: Playback 0 - 127
  Mono: Playback 127 [100%] [0.00dB] [on]
Simple mixer control 'Headset',0
  Capabilities: pvolume cvolume cvolume-joined pswitch pswitch-joined cswitch cswitch-joined
  Playback channels: Front Left - Front Right
  Capture channels: Mono
  Limits: Playback 0 - 100 Capture 0 - 40
  Mono: Capture 20 [50%] [off]
  Front Left: Playback 80 [80%] [on]
  Front Right: Playback 80 [80%] [on]
Simple mixer control 'Line',0
  Capabilities: pswitch cswitch
  Playback channels: Front Left - Front Right
  Capture channels: Front Left - Front Right
  Front Left: Playback [on] Capture [off]
  Front Right: Playback [on] Capture [off]
"""


class Inventory(SimpleTestCase):
    def test_a_recorded_card(self):
        got = [(c["control_id"], c["label"], c["direction"], c["has_enum"], c["has_volume"], devices.mixer_value(c), c["min"], c["max"])
               for c in devices.parse_mixer_contents(HDA)]
        self.assertEqual(got, [
            ("Master,0", "Master", "playback", False, True, 100, 0, 74),
            ("Headphone,1", "Headphone (1)", "playback", False, True, 50, 0, 74),
            ("Mic Boost,0", "Mic Boost", None, False, True, 25, 0, 4),
            ("IEC958,2", "IEC958 (2)", "playback", False, False, True, None, None),
            ("Capture,1", "Capture (1)", "capture", False, True, 100, 0, 80),
            ("Line Out Mic Switch,0", "Line Out Mic Switch", None, True, False, "Disabled", None, None),
            ("Input Source,1", "Input Source (1)", "capture", True, False, "Line", None, None),
            ("D10s ,0", "D10s", "playback", False, True, 100, 0, 127),
            ("Headset,0", "Headset (playback)", "playback", False, True, 80, 0, 100),
            ("Headset,0,capture", "Headset (capture)", "capture", False, True, 50, 0, 40),
            ("Line,0", "Line (playback)", "playback", False, False, True, None, None),
            ("Line,0,capture", "Line (capture)", "capture", False, False, False, None, None)])

    def access(self, cards):
        with amixer(cards):
            return {c["control_id"]: c["access"] for c in devices.list_mixer_controls(1)}

    def test_read_only_is_what_the_card_says_not_the_name(self):
        got = self.access({1: [*scarlett_solo(), Control("Ready", cswitch=True, read_only=True), Control("Ready", index=1, cswitch=True),
                               Control("Level", pvolume=3, cvolume=3)]})
        self.assertEqual([name for name, access in got.items() if access == "read_only"], ["Sync Status,0", "Ready,0"])
        self.assertEqual({access for name, access in got.items() if name not in ("Sync Status,0", "Ready,0")}, {"writable"})

    def test_a_control_whose_access_is_not_known_is_not_called_writable(self):
        got = self.access({1: [Control("Plain", pswitch=True), Control("Renamed", pswitch=True, element="Something Else"),
                               Control("Asleep", pswitch=True, access="rwi-----"), Control("Two", volume=3),
                               Control("Two", volume=3, read_only=True), Control("Choice", enum="A", items=("A", "B"), element="Choice2")]})
        self.assertEqual(got, {"Plain,0": "writable", "Renamed,0": "unknown", "Asleep,0": "unknown", "Two,0": "unknown", "Choice,0": "unknown"})

    def test_without_the_access_list_no_control_can_be_set(self):
        for answer in ((None, "no"), ("", None), ("numid=1,iface=CARD,name='x'\n", None)):
            with self.subTest(answer=answer), amixer({1: [*scarlett_solo(), headset()]}) as run, \
                    patch.object(devices, "_amixer", wraps=devices._amixer) as call:
                real = call._mock_wraps
                call.side_effect = lambda card, *words: answer if words == ("contents",) else real(card, *words)
                controls = devices.list_mixer_controls(1)
                self.assertEqual({c["access"] for c in controls}, {"unknown"})
                for control in controls:
                    result = devices.set_mixer_control(1, control, devices.mixer_value(control))
                    self.assertFalse(result.applied)
                    self.assertIn("could not be confirmed", result.problem)
                self.assertEqual(run.written, [])

    def test_a_card_that_is_gone_or_busy_has_no_controls(self):
        for failure in (None, TimeoutExpired("amixer", 5), FileNotFoundError("amixer"), PermissionError("amixer")):
            with self.subTest(failure=failure), amixer({}) as run:
                if failure:
                    run.failure = lambda _command: (_ for _ in ()).throw(failure)
                self.assertEqual(devices.list_mixer_controls(3), [])


class SettingAControl(SimpleTestCase):
    def setUp(self):
        self.cards = {1: [*scarlett_solo(), headset(), Control("Line", pswitch=True, cswitch=False), Control("Capture", cvolume=40, cswitch=True, steps=80),
                          Control("Capture", index=1, cvolume=40, cswitch=True, steps=80), Control("Mic Boost", volume=1, steps=4),
                          Control("Stuck", cswitch=False, stuck=True)]}

    def put(self, control_id, value):
        with amixer(self.cards) as run:
            control = next(c for c in devices.list_mixer_controls(1) if c["control_id"] == control_id)
            return devices.set_mixer_control(1, control, value), run.written

    def test_every_kind_gets_its_own_words(self):
        for control_id, value, words in (
                ("Line In 1 Air,0", True, ["Line In 1 Air,0", "cap"]), ("Line In 1 Air,0", False, ["Line In 1 Air,0", "nocap"]),
                ("Direct Monitor,0", True, ["Direct Monitor,0", "on"]), ("Direct Monitor,0", False, ["Direct Monitor,0", "off"]),
                ("Line,0", False, ["Line,0", "off"]), ("Line,0,capture", True, ["Line,0", "cap"]),
                ("Headset,0", 30, ["Headset,0", "playback", "30%"]), ("Headset,0,capture", 75, ["Headset,0", "capture", "75%"]),
                ("Capture,1", 50, ["Capture,1", "50%"]), ("Line In 2 Level,0", "Inst", ["Line In 2 Level,0", "Inst"])):
            with self.subTest(control_id=control_id, value=value):
                result, written = self.put(control_id, value)
                self.assertEqual((result.applied, result.value, written), (True, value, [words]), result)

    def test_one_direction_and_one_index_leave_the_others_alone(self):
        self.put("Headset,0,capture", 10)
        self.put("Capture,1", 10)
        by_name = {(c.name, c.index): c.values for c in self.cards[1]}
        self.assertEqual(by_name["Headset", 0], {"pvolume": 80, "cvolume": 10, "pswitch": True, "cswitch": True})
        self.assertEqual((by_name["Capture", 0]["cvolume"], by_name["Capture", 1]["cvolume"]), (40, 8))

    def test_a_control_of_few_steps_takes_the_nearest(self):
        result, _ = self.put("Mic Boost,0", 40)
        self.assertEqual((result.applied, result.value), (True, 50))

    def test_what_does_not_happen_is_not_reported_as_done(self):
        for control_id, value, problem, writes in (("Stuck,0", True, "kept another value", 1), ("Sync Status,0", "Locked", "only reports", 0),
                                                   ("Line In 2 Level,0", "Other", "does not offer", 0), ("Capture,0", 101, "between 0 and 100", 0)):
            with self.subTest(control_id=control_id):
                result, written = self.put(control_id, value)
                self.assertFalse(result.applied)
                self.assertIn(problem, result.problem)
                self.assertEqual(len(written), writes)


class Form(HTMLParser):
    """The fields a browser would send back from a page, hidden ones included."""

    def __init__(self, text):
        super().__init__()
        self.data, self._select = {}, None
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "input" and "name" in a and "disabled" not in a and a.get("type") not in ("submit", "file"):
            if a.get("type") != "checkbox" or "checked" in a:
                self.data[a["name"]] = a.get("value", "on")
        elif tag == "select":
            self._select = None if "disabled" in a else a.get("name")
        elif tag == "option" and self._select and "selected" in a:
            self.data[self._select] = a.get("value", "")


class TheAdminPage(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("op", password="x"))
        self.enterContext(patch("hardware.signals.enqueue_engine_command"))
        self.store = self.enterContext(patch("hardware.admin._alsa_store"))
        for name in ("list_input_devices", "list_output_devices"):
            self.enterContext(patch(f"hardware.admin.{name}", return_value=[("plughw:4,0", "Card")]))
        self.enterContext(patch("hardware.admin.list_alsa_card_identities", return_value=[]))
        self.cards = {4: [*scarlett_solo(), headset()]}
        self.input = AudioInput.objects.create(name="Mic", device="plughw:4,0")
        self.amixer = self.enterContext(amixer(self.cards))

    def page(self, obj=None):
        obj = obj or self.input
        self.url = reverse(f"admin:hardware_{obj._meta.model_name}_change", args=[obj.pk])
        response = self.client.get(self.url, secure=True)
        self.assertEqual(response.status_code, 200)
        text = response.content.decode()
        self.fields = {m[2].replace(" (%)", "").strip(" :\n"): m[1]
                       for m in re.finditer(r'<label[^>]*for="id_(mixer_\d+)"[^>]*>([^<]*)</label>', text)}
        return Form(text).data, text

    def save(self, data, **changes):
        """Send the page with these labels changed (False: box unticked); what the next page tells."""
        for label, value in changes.items():
            name = self.fields[label.replace("_", " ")]
            data.pop(name, None)
            if value is not False:
                data[name] = "on" if value is True else value
        self.amixer.calls.clear()
        response = self.client.post(self.url, data, follow=True, secure=True)
        self.assertTrue(response.redirect_chain[-1][0].endswith(reverse(self.url_list())), response.redirect_chain)
        self.input.refresh_from_db()
        return [(m.level_tag, str(m)) for m in response.context["messages"] if m.level_tag != "success"]

    def url_list(self):
        return "admin:hardware_audioinput_changelist" if "audioinput" in self.url else "admin:hardware_audiooutput_changelist"

    def value(self, name):
        return next(c.values for c in self.cards[4] if c.name == name)

    def test_a_capture_switch_is_applied_and_stored(self):
        data, text = self.page()
        self.assertEqual(self.save(data, Line_In_1_Air=True), [])
        self.assertEqual(self.amixer.written, [["Line In 1 Air,0", "cap"]])
        self.assertTrue(self.value("Line In 1 Air")["cswitch"])
        self.assertEqual(self.input.mixer_control_values, {"Line In 1 Air,0": True})
        self.store.assert_called_once()

    def test_a_save_without_mixer_changes_touches_no_control(self):
        """The first save of a page used to write every control of the card, phantom power included."""
        self.input.mixer_control_values = {"Line In 1 Phantom Power,0": True}        # recorded, though the card refused it
        self.input.save()
        data, text = self.page()
        data["gain_db"] = "3"
        self.assertEqual(self.save(data), [])
        self.assertEqual(self.amixer.written, [])
        self.assertEqual((self.input.gain_db, self.input.mixer_control_values), (3, {"Line In 1 Phantom Power,0": True}))
        self.store.assert_not_called()

    def test_the_page_shows_what_the_card_has_and_a_refused_change_can_be_tried_again(self):
        control = next(c for c in self.cards[4] if c.name == "Line In 1 Air")
        control.stuck = True
        for _attempt in range(2):
            data, text = self.page()
            self.assertNotIn(self.fields["Line In 1 Air"], data)        # still off, whatever was asked before
            told = self.save(data, Line_In_1_Air=True, Line_In_2_Level="Inst")
            self.assertEqual(told, [("error", "'Line In 1 Air' was not changed: the sound card accepted the command but kept another value.")])
            self.assertIn(["Line In 1 Air,0", "cap"], self.amixer.written)
            self.assertEqual(self.input.mixer_control_values, {"Line In 2 Level,0": "Inst"})        # the other one is done
        self.assertEqual(SystemEvent.objects.get(title="Sound card did not take a mixer change").detail["controls"],
                         [{"control": "Line In 1 Air", "problem": "the sound card accepted the command but kept another value"}])
        control.stuck = False
        data, text = self.page()
        self.assertEqual(self.save(data, Line_In_1_Air=True), [])
        self.assertEqual(self.input.mixer_control_values, {"Line In 1 Air,0": True, "Line In 2 Level,0": "Inst"})

    def test_a_read_only_control_is_shown_and_never_written(self):
        data, text = self.page()
        name = self.fields["Sync Status"]
        self.assertRegex(text, rf'<select name="{name}"[^>]* disabled')
        self.assertIn("it cannot be changed", text)
        self.assertEqual(self.save({**data, name: "Locked"}, Line_In_1_Air=True), [])
        self.assertEqual(self.amixer.written, [["Line In 1 Air,0", "cap"]])

    def test_both_halves_of_a_headset_are_on_their_own_pages(self):
        data, text = self.page()
        self.assertEqual(self.save(data, **{"Headset_(capture)": "60"}), [])
        output = AudioOutput.objects.create(name="Phones", device="plughw:4,0")
        data, text = self.page(output)
        self.assertEqual(list(self.fields), ["Headset (playback)"])
        self.assertEqual(self.save(data, **{"Headset_(playback)": "30"}), [])
        self.assertEqual(self.value("Headset"), {"pvolume": 30, "cvolume": 60, "pswitch": True, "cswitch": True})
        output.refresh_from_db()
        self.assertEqual((self.input.mixer_control_values, output.mixer_control_values), ({"Headset,0,capture": 60}, {"Headset,0": 30}))

    def test_a_card_that_disappeared_meanwhile(self):
        data, text = self.page()
        card = self.cards.pop(4)
        # The page itself is rebuilt without controls on the way in, so nothing of them is saved.
        self.save(data, Line_In_1_Air=True)
        self.assertEqual((self.amixer.written, self.input.mixer_control_values), ([], {}))
        self.cards[4] = card

    def test_a_card_that_stops_answering_ends_the_attempts(self):
        data, text = self.page()
        def fail(command):
            if command[3] in ("sset", "sget"):
                raise TimeoutExpired("amixer", 5)
        self.amixer.failure = fail
        told = self.save(data, Line_In_1_Air=True, Line_In_2_Level="Inst")
        self.assertEqual(told, [("error", "'Line In 1 Air' was not changed: the sound card did not answer in time; the controls after it were not tried.")])
        self.assertEqual((len(self.amixer.written), self.input.mixer_control_values), (1, {}))
        self.store.assert_not_called()

    def test_a_page_made_for_another_card_changes_nothing(self):
        data, text = self.page()
        self.cards[4] = [Control("Line In 1 Phantom Power", cswitch=False), *scarlett_solo()]       # another card under this number
        told = self.save(data, Line_In_1_Air=True)
        self.assertEqual([t[0] for t in told], ["error"])
        self.assertIn("not the ones this page was made for", told[0][1])
        self.assertEqual((self.amixer.written, self.input.mixer_control_values), ([], {}))

    def refused(self, told, said):
        self.assertEqual([level for level, _ in told], ["error"], told)
        self.assertIn(said, told[0][1])
        self.assertEqual((self.amixer.written, self.input.mixer_control_values), ([], {}))
        self.store.assert_not_called()

    def test_a_control_of_unknown_access_is_shown_and_never_written(self):
        next(c for c in self.cards[4] if c.name == "Line In 1 Phantom Power").element = "Another Name"
        data, text = self.page()
        name = self.fields["Line In 1 Phantom Power"]
        self.assertRegex(text, rf'<input type="checkbox" name="{name}"[^>]* disabled')
        self.assertNotIn(f"initial-{name}", data)
        self.assertIn("could not be confirmed that it can be changed", text)
        self.assertEqual(self.save({**data, name: "on"}, Line_In_1_Air=True), [])        # a made-up field counts for nothing
        self.assertEqual(self.amixer.written, [["Line In 1 Air,0", "cap"]])

    def test_the_access_list_is_missing_when_the_page_is_made_or_when_it_is_saved(self):
        def no_contents(command):
            if command[3] == "contents":
                raise TimeoutExpired("amixer", 5)
        data, _text = self.page()
        self.amixer.failure = no_contents
        self.refused(self.save(data, Line_In_1_Air=True), "were not changed")
        blind, _text = self.page()
        self.assertEqual([name for name in blind if name.startswith("mixer_") and name != "mixer_signature"], [])
        blind["gain_db"] = "2"
        self.assertEqual(self.save(blind), [])                       # the page's own settings are saved as ever
        self.assertEqual((self.input.gain_db, self.amixer.written), (2, []))

    def test_a_card_that_cannot_be_identified_is_not_written(self):
        data, _text = self.page()
        for names in (None, {}, {5: "Card4"}):
            with self.subTest(names=names):
                self.amixer.names = names
                self.refused(self.save(dict(data), Line_In_1_Air=True), "were not changed")
                blind, _text = self.page()
                self.assertEqual([name for name in blind if name.startswith("mixer_") and name != "mixer_signature"], [])

    def test_an_equal_card_of_another_identity_is_not_written(self):
        data, _text = self.page()
        self.amixer.names = {4: "Other"}
        self.refused(self.save(data, Line_In_1_Air=True), "not the ones this page was made for")

    def test_a_page_without_its_signature_changes_nothing(self):
        data, _text = self.page()
        del data["mixer_signature"]
        self.refused(self.save(data, Line_In_1_Air=True), "not the ones this page was made for")

    def test_a_control_that_lost_its_access_meanwhile(self):
        data, _text = self.page()
        next(c for c in self.cards[4] if c.name == "Line In 1 Air").access = "r-------"
        self.refused(self.save(data, Line_In_1_Air=True), "were not changed")

    def test_another_card_between_two_changes_ends_the_attempts(self):
        data, _text = self.page()

        def swap(command):
            if command[3] == "sget":
                self.amixer.names = {4: "Other"}
        self.amixer.failure = swap
        told = self.save(data, Line_In_1_Air=True, Line_In_2_Level="Inst")
        self.assertEqual(len(self.amixer.written), 1)
        self.assertEqual(self.input.mixer_control_values, {})        # what was read back may be the other card's
        self.assertEqual([level for level, _ in told], ["error"], told)
        self.assertIn("another sound card", told[0][1])

    def test_a_value_changed_elsewhere_meanwhile_is_left_as_it_is(self):
        data, text = self.page()
        self.value("Headset")["cvolume"] = 5
        self.assertEqual(self.save(data, Line_In_1_Air=True), [])
        self.assertEqual(self.value("Headset")["cvolume"], 5)
