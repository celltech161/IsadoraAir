"""iWeather RadioText (isadoraair/wx_radiotext.py): conditions, alerts and what happens when sources fail.

Alert snapshots are written by the real poller from NWS-shaped answers (the same harness the alert tests use), and time
is simulated by passing ``now``: nothing sleeps and nothing touches a network."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from isadoraair import nws_alert_types, wx_alert_state, wx_radiotext
from isadoraair import wx_observations as wx
from weather_ingest.tests.nws_support import PollerHarness
from weather_ingest.tests.test_alert_sources import NOW, feature, iso, update_local_wx_data

CENTRAL = ZoneInfo("America/Chicago")
HOME = ("MOC021", "MOC003", "KSC043")


def observation(provider=wx.GW3000, station="", at=None, **values):
    at = at or NOW
    return wx.Observation(provider, station, "Station", at, at, {k: v for k, v in values.items() if v is not None})


def compose(tmp, now=None, **changes):
    arguments = dict(now=now or NOW, tz=CENTRAL, data_dir=tmp, nws_enabled=True, amber_enabled=False, types={},
                     critical_first=True, codes=HOME)
    arguments.update(changes)
    return wx_radiotext.compose(**arguments)


class FormattingTests(PollerHarness):
    def test_an_end_is_said_in_station_time_with_the_day_only_when_it_is_not_today(self):
        now = datetime(2026, 12, 20, 19, 0, tzinfo=timezone.utc)                 # 1 PM Central, Sunday
        said = lambda hours, minutes=0: wx_radiotext.format_end(now + timedelta(hours=hours, minutes=minutes), now, CENTRAL)
        self.assertEqual(said(1, 30), "2:30 PM")
        self.assertEqual(said(2), "3 PM")
        self.assertEqual(said(0, 0), "1 PM")
        self.assertEqual(said(23), "noon Mon")
        self.assertEqual(said(30), "7 PM Mon")
        self.assertEqual(wx_radiotext.format_end(datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc), now, CENTRAL), "noon")
        self.assertEqual(wx_radiotext.format_end(datetime(2026, 12, 21, 6, 0, tzinfo=timezone.utc), now, CENTRAL), "midnight")
        self.assertEqual(said(24 * 8), "1 PM Dec 28")

    def test_every_line_is_complete_and_within_64_characters(self):
        ends = NOW + timedelta(hours=1, minutes=30)
        for event in ("Tornado Warning", "Severe Thunderstorm Warning", "Hurricane Force Wind Warning",
                      "Special Weather Statement", "Extreme Wind Warning"):
            for areas in (["MOC021"], ["MOC021", "MOC003"], ["MOC021", "MOC003", "KSC043"],
                          ["MOC021", "MOC003", "KSC043", "MOC087", "MOC165", "KSC005"]):
                entry = {"event": event, "areas": areas, "ends": iso(ends)}
                line = wx_radiotext.nws_line(entry, NOW, CENTRAL, HOME)
                self.assertLessEqual(len(line), 64, line)
                self.assertIn(event.replace("Thunderstorm", "T-Storm").split()[0], line)
                self.assertTrue(line.endswith(wx_radiotext.format_end(ends, NOW, CENTRAL)), line)       # the end is whole
                self.assertTrue(line.startswith(f"{event}: ") or line.startswith(f"{event.replace('Thunderstorm', 'T-Storm')}: "))

    def test_places_are_named_while_they_fit_then_counted_never_cut_or_dropped(self):
        ends = NOW + timedelta(hours=1)
        one = wx_radiotext.nws_line({"event": "Tornado Warning", "areas": ["MOC021"], "ends": iso(ends)}, NOW, CENTRAL, HOME)
        self.assertIn("Buchanan MO", one)
        two_states = wx_radiotext.nws_line(
            {"event": "Tornado Warning", "areas": ["MOC003", "KSC043", "MOC021"], "ends": iso(ends)}, NOW, CENTRAL, HOME)
        self.assertIn("Buchanan, Andrew MO & Doniphan KS", two_states)         # the home county is named first
        many = wx_radiotext.nws_line(
            {"event": "Severe Thunderstorm Warning",
             "areas": ["MOC021", "MOC003", "KSC043", "MOC087", "MOC165", "KSC005"], "ends": iso(ends)}, NOW, CENTRAL, HOME)
        self.assertRegex(many, r"Buchanan MO \+5 counties until|6 counties until")
        unknown = wx_radiotext.nws_line({"event": "Tornado Warning", "areas": ["ZZC999"], "ends": iso(ends)}, NOW, CENTRAL, HOME)
        self.assertIn("1 area", unknown)                       # an area it cannot name is counted, not omitted

    def test_conditions_from_the_gateway_the_nws_and_with_missing_readings(self):
        gateway = observation(temperature_f=61.2, wind_speed_mph=10, wind_gust_mph=10, wind_direction_deg=315,
                              humidity_pct=40)
        self.assertEqual(wx_radiotext.conditions_line(gateway, place="Minneapolis", sky="Sunny"),
                         "Minneapolis: Sunny, 61F | Wind NW 10 mph | Humidity 40%")
        calm = observation(wx.NWS, "KSTJ", temperature_f=38.4, wind_speed_mph=0, humidity_pct=65)
        self.assertEqual(wx_radiotext.conditions_line(calm, place="St Joseph", sky="Clear"),
                         "St Joseph: Clear, 38F | Wind Calm | Humidity 65%")
        gusty = observation(temperature_f=20, wind_speed_mph=15, wind_gust_mph=31, wind_direction_deg=0)
        self.assertEqual(wx_radiotext.conditions_line(gusty), "20F | Wind N 15 mph, gusts 31")
        # Nothing reported is nothing said, never zero.
        only_humidity = observation(humidity_pct=70)
        self.assertEqual(wx_radiotext.conditions_line(only_humidity, place="Salina"), "Salina: Humidity 70%")
        self.assertEqual(wx_radiotext.conditions_line(observation(), place="Salina"), "")
        no_temperature = observation(wind_speed_mph=5, wind_direction_deg=90)
        self.assertNotIn("0F", wx_radiotext.conditions_line(no_temperature))
        long_place = observation(temperature_f=61, wind_speed_mph=10, wind_gust_mph=22, wind_direction_deg=315,
                                 humidity_pct=40)
        text = wx_radiotext.conditions_line(long_place, place="A Very Long Locality Name Here", sky="Mostly cloudy")
        self.assertLessEqual(len(text), 64)
        self.assertIn("61F", text)


class StationTypes:
    """The poller with a station's own alert type list (the seed), as a configured station has."""

    def station_types(self):
        for name, value in (("ALERT_TYPES", nws_alert_types.seed_rows([])), ("CRITICAL_FIRST", True)):
            p = patch.object(update_local_wx_data, name, value)
            p.start()
            self.addCleanup(p.stop)


class AlertTests(StationTypes, PollerHarness):
    def setUp(self):
        super().setUp()
        self.station_types()
        self.counties(*HOME)

    def snapshot_for(self, *features, **kw):
        self.cycle(*features)
        return self.tmp

    def warning(self, event="Tornado Warning", ugc=("MOC021",), same=("029021",), etn="0001", sig="W", phen="TO", **kw):
        return feature(event, ugc=ugc, same=same, etn=etn, sig=sig, phen=phen, **kw)

    def test_an_alert_replaces_conditions_with_its_hazard_place_and_end(self):
        self.snapshot_for(self.warning(expires=NOW + timedelta(hours=1, minutes=30), ends=NOW + timedelta(hours=1, minutes=30)))
        result = compose(self.tmp, observation=observation(temperature_f=50))
        self.assertEqual(len(result.lines), 1)
        self.assertRegex(result.lines[0], r"^Tornado Warning: Buchanan MO until \d{1,2}(:\d\d)? [AP]M$")
        self.assertEqual((result.alerts, result.conditions), (1, False))
        # Without it the station shows its conditions.
        self.assertTrue(compose(self.tmp, now=NOW + timedelta(hours=2), observation=observation(temperature_f=50)).conditions)

    def test_independent_places_and_deadlines_each_get_their_own_line(self):
        late = NOW + timedelta(hours=3)
        soon = NOW + timedelta(hours=1)
        # One tornado warning (one event number) whose parts end at different times.
        self.snapshot_for(
            self.warning(ugc=("MOC021", "KSC043"), same=("029021", "020043"), etn="0010", expires=soon, ends=soon,
                         ident="urn:oid:p1"),
            self.warning(ugc=("MOC003",), same=("029003",), etn="0010", expires=late, ends=late, ident="urn:oid:p2"))
        lines = compose(self.tmp).lines
        # The two counties that end together are one line, not two; the one that ends later is its own.
        self.assertEqual(len(lines), 2, lines)
        shared = next(line for line in lines if "Buchanan" in line)
        self.assertIn("Doniphan KS", shared)
        later = next(line for line in lines if "Andrew" in line)
        self.assertNotEqual(shared.rsplit(" until ", 1)[1], later.rsplit(" until ", 1)[1])
        for line in lines:
            self.assertLessEqual(len(line), 64)

    def test_the_same_warning_for_several_counties_is_one_line(self):
        end = NOW + timedelta(hours=1)
        self.snapshot_for(self.warning(ugc=("MOC021", "MOC003"), same=("029021", "029003"), expires=end, ends=end))
        self.assertEqual(len(compose(self.tmp).lines), 1)

    def test_several_warnings_are_all_represented_most_critical_and_home_first(self):
        end = NOW + timedelta(hours=1)
        self.snapshot_for(
            self.warning("Flash Flood Warning", ugc=("KSC043",), same=("020043",), etn="0021", phen="FF", expires=end, ends=end),
            self.warning("Severe Thunderstorm Warning", ugc=("MOC003",), same=("029003",), etn="0022", phen="SV", expires=end, ends=end),
            self.warning("Tornado Warning", ugc=("MOC021",), same=("029021",), etn="0023", expires=end, ends=end))
        lines = compose(self.tmp).lines
        # All three are critical: the home county's first, then the station's alert type order.
        self.assertEqual([line.split(":")[0] for line in lines],
                         ["Tornado Warning", "Severe Thunderstorm Warning", "Flash Flood Warning"])
        self.assertEqual(len(set(lines)), 3)

    def test_watches_and_advisories_are_not_shown_unless_the_station_chooses_them(self):
        end = NOW + timedelta(hours=1)
        self.snapshot_for(self.warning("Tornado Watch", sig="A", etn="0031", expires=end, ends=end))
        self.assertEqual(compose(self.tmp).lines, ())
        chosen = compose(self.tmp, types={"Tornado Watch": {"announce": True, "reminder": True, "radiotext": True}})
        self.assertEqual(len(chosen.lines), 1)
        off = compose(self.tmp, types={"Tornado Watch": {"announce": True, "reminder": True, "radiotext": True},
                                       "Tornado Warning": {"announce": True, "reminder": True, "radiotext": False}})
        self.assertEqual(len(off.lines), 1)
        self.assertEqual(wx_radiotext.type_allows("Test", {"Test": {"radiotext": True}}), False)

    def test_a_type_the_station_switched_off_for_both_announcing_and_reminding_stays_off_by_default(self):
        self.assertFalse(wx_radiotext.type_allows("Tornado Warning", {"Tornado Warning": {"announce": False, "reminder": False,
                                                                                         "radiotext": None}}))
        self.assertTrue(wx_radiotext.type_allows("Tornado Warning", {}))                      # unlisted: the earlier rules
        self.assertTrue(wx_radiotext.type_allows("Tornado Warning", {"Tornado Warning": {"announce": False,
                                                                                        "reminder": True,
                                                                                        "radiotext": None}}))

    def test_an_alert_ends_when_its_end_passes_even_with_both_pollers_stopped(self):
        end = NOW + timedelta(minutes=40)
        self.snapshot_for(self.warning(expires=end, ends=end))
        before = compose(self.tmp, now=NOW + timedelta(minutes=39, seconds=59))
        after = compose(self.tmp, now=NOW + timedelta(minutes=40, seconds=1))
        self.assertEqual(len(before.lines), 1)
        self.assertEqual(after.lines, ())
        # The answer says when it stops being true, so a caller that caches it never overstays.
        self.assertLessEqual(before.expires_at, end)

    def test_an_incomplete_or_failed_answer_is_not_an_all_clear_but_never_outlives_the_alert(self):
        end = NOW + timedelta(hours=2)
        self.snapshot_for(self.warning(expires=end, ends=end))
        self.feed(status_code=503)                                           # NWS is down
        update_local_wx_data.update_wx_alerts()
        still = compose(self.tmp, now=NOW + timedelta(minutes=30))
        self.assertEqual(len(still.lines), 1)                                # what was established is kept...
        self.assertEqual(compose(self.tmp, now=NOW + timedelta(hours=3)).lines, ())     # ...within its own validity
        # A partial answer that does not list the warning does not end it either.
        self.partial(self.warning("Tornado Watch", sig="A", etn="0099", expires=end, ends=end))
        self.assertEqual(len(compose(self.tmp, now=NOW + timedelta(minutes=45)).lines), 1)

    def test_an_unreadable_snapshot_is_unknown_not_empty_and_conditions_continue(self):
        (self.tmp / "active_watches_warnings.json").write_text("{not json")
        result = compose(self.tmp, observation=observation(temperature_f=50))
        self.assertTrue(result.conditions)
        self.assertTrue(result.sources["nws"].startswith("malformed"))
        self.assertTrue(any("nws" in problem for problem in result.problems))
        missing = compose(self.tmp / "nowhere", observation=observation(temperature_f=50))
        self.assertEqual((missing.sources["nws"], missing.conditions), ("missing", True))

    def test_a_cancelled_alert_is_gone_and_a_test_message_never_appears(self):
        end = NOW + timedelta(hours=2)
        self.snapshot_for(self.warning(etn="0050", expires=end, ends=end, ident="urn:oid:a50"))
        self.assertEqual(len(compose(self.tmp).lines), 1)
        self.snapshot_for(self.warning(etn="0050", action="CAN", message_type="Cancel", expires=end, ends=end,
                                       references=("urn:oid:a50",), ident="urn:oid:c50"))
        self.assertEqual(compose(self.tmp).lines, ())
        self.snapshot_for(self.warning(etn="0051", status="Test", expires=end, ends=end))
        self.assertEqual(compose(self.tmp).lines, ())

    def test_a_switched_off_source_shows_nothing_at_once(self):
        end = NOW + timedelta(hours=2)
        self.snapshot_for(self.warning(expires=end, ends=end))
        off = compose(self.tmp, nws_enabled=False, observation=observation(temperature_f=50))
        self.assertEqual((off.alerts, off.conditions, off.sources["nws"]), (0, True, "disabled"))

    def test_more_alerts_than_lines_are_counted_and_amber_and_other_alerts_keep_a_line(self):
        # Eight critical warnings, one AMBER alert and one non-critical warning.
        critical = [(f"Tornado Warning {i}", {}, "nws") for i in range(8)]
        chosen, left = wx_radiotext.choose_alerts(critical, [("AMBER line", {}, "amber")], [("Other line", {}, "nws")])
        names = [item[0] for item in chosen]
        self.assertEqual(len(chosen), wx_radiotext.MAX_ALERT_LINES)
        self.assertIn("AMBER line", names)
        self.assertIn("Other line", names)
        self.assertEqual(names[0], "Tornado Warning 0")
        self.assertEqual(left, 5)                                            # the rest are counted, not lost
        everything = wx_radiotext.choose_alerts([], [], [])
        self.assertEqual(everything, ([], 0))

    def test_a_long_list_ends_with_a_count_of_what_is_not_shown(self):
        ends = [NOW + timedelta(hours=2, minutes=m) for m in range(8)]
        codes = ("MOC021", "MOC003", "KSC043")
        features = [self.warning(ugc=(codes[i % 3],), same=(("029021", "029003", "020043")[i % 3],), etn=f"02{i}",
                                 expires=ends[i], ends=ends[i]) for i in range(8)]
        self.snapshot_for(*features)
        lines = compose(self.tmp).lines
        self.assertEqual(len(lines), wx_radiotext.MAX_ALERT_LINES + 1)
        self.assertRegex(lines[-1], r"^\+\d+ more alerts? active$")

    def test_alerts_are_rechecked_against_the_settings_of_the_moment(self):
        end = NOW + timedelta(hours=1)
        self.snapshot_for(self.warning("Tornado Warning", expires=end, ends=end),
                          self.warning("Flash Flood Warning", phen="FF", ugc=("MOC003",), same=("029003",), etn="0071",
                                       expires=end, ends=end))
        first = compose(self.tmp, critical_first=True).lines
        second = compose(self.tmp, critical_first=False).lines
        self.assertEqual(sorted(first), sorted(second))                      # the same alerts, in the station's order


class AmberTests(StationTypes, PollerHarness):
    def setUp(self):
        super().setUp()
        self.station_types()

    def amber(self, **changes):
        entry = {"identifier": "A1", "event_code": "CAE", "event": "Child Abduction Emergency", "sender_name": "KBI",
                 "headline": "AMBER Alert", "text": "Child taken.", "text_core": "Child taken.",
                 "expires": iso(NOW + timedelta(hours=3)), "areas": ["020169"]}
        entry.update(changes)
        return entry

    def write(self, *entries):
        (self.tmp / "active_amber_alerts.json").write_text(json.dumps(list(entries)))

    def test_an_amber_alert_is_shown_with_its_sender_and_end_only_when_the_station_allows_it(self):
        self.write(self.amber())
        shown = compose(self.tmp, amber_enabled=True)
        self.assertEqual(shown.lines, (f"AMBER Alert (KBI) until {wx_radiotext.format_end(NOW + timedelta(hours=3), NOW, CENTRAL)}",))
        off = compose(self.tmp, amber_enabled=False, observation=observation(temperature_f=50))
        self.assertEqual((off.alerts, off.sources["amber"], off.conditions), (0, "disabled", True))

    def test_an_expired_or_open_ended_amber_alert_is_never_shown(self):
        self.write(self.amber(expires=iso(NOW - timedelta(minutes=1))), self.amber(identifier="A2", expires=None))
        self.assertEqual(compose(self.tmp, amber_enabled=True).lines, ())
        self.write(self.amber())
        self.assertEqual(compose(self.tmp, now=NOW + timedelta(hours=3, seconds=1), amber_enabled=True).lines, ())

    def test_blue_and_missing_person_alerts_use_their_own_names(self):
        self.write(self.amber(event_code="BLU", event="Blue Alert", identifier="B"),
                   self.amber(event_code="MEP", event="Missing and Endangered Persons", identifier="M"))
        lines = compose(self.tmp, amber_enabled=True).lines
        self.assertEqual(sorted(line.split(" (")[0] for line in lines), ["Blue Alert", "Missing Person Alert"])

    def test_an_unavailable_amber_source_does_not_hide_weather_alerts_or_the_reverse(self):
        end = NOW + timedelta(hours=1)
        self.counties(*HOME)
        self.cycle(feature("Tornado Warning", ugc=("MOC021",), same=("029021",), expires=end, ends=end))
        result = compose(self.tmp, amber_enabled=True)            # no AMBER snapshot at all
        self.assertEqual((len(result.lines), result.sources["amber"]), (1, "missing"))
        self.write(self.amber())
        (self.tmp / "active_watches_warnings.json").write_text("[broken")
        result = compose(self.tmp, amber_enabled=True)
        self.assertEqual(len(result.lines), 1)
        self.assertTrue(result.lines[0].startswith("AMBER Alert"))

    def test_weather_that_is_critical_comes_before_amber_and_amber_before_other_weather(self):
        end = NOW + timedelta(hours=1)
        self.counties(*HOME)
        self.cycle(feature("Tornado Warning", ugc=("MOC021",), same=("029021",), etn="0201", expires=end, ends=end),
                   feature("Winter Storm Warning", phen="WS", ugc=("MOC003",), same=("029003",), etn="0202",
                           expires=end, ends=end))
        self.write(self.amber())
        types = {"Tornado Warning": {"announce": True, "reminder": True, "radiotext": None},
                 "Winter Storm Warning": {"announce": True, "reminder": True, "radiotext": None}}
        lines = compose(self.tmp, amber_enabled=True, types=types).lines
        self.assertEqual([line.split(":")[0].split(" (")[0] for line in lines],
                         ["Tornado Warning", "AMBER Alert", "Winter Storm Warning"])


class ConditionsFreshnessTests(PollerHarness):
    def test_an_observation_that_is_no_longer_current_is_not_used_by_the_caller_but_this_ends_with_it(self):
        result = compose(self.tmp, observation=observation(at=NOW, temperature_f=50))
        self.assertEqual(result.expires_at, NOW + timedelta(seconds=wx.MAX_AGE_SECONDS[wx.GW3000]))
        nws = compose(self.tmp, observation=observation(wx.NWS, "KSTJ", at=NOW, temperature_f=50))
        self.assertEqual(nws.expires_at, NOW + timedelta(seconds=wx.MAX_AGE_SECONDS[wx.NWS]))

    def test_nothing_useful_means_no_lines(self):
        self.assertEqual(compose(self.tmp).lines, ())
        self.assertEqual(compose(self.tmp, observation=observation()).lines, ())
