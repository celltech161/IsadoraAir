"""iWeather alert areas, the new-station gate and alert types: model, admin, discovery, audit, bridge and
diagnostics.  No network."""
import json
import re
import tempfile
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from isadoraair import nws_alert_types, nws_counties
from isadoraair.tts.models import StationTTSVoice
from library.models import StationTimeConfig
from monitoring.models import SystemEvent
from weather import alert_types
from weather.admin import _alert_areas_audit_value
from weather.diagnostics import get_weather_diagnostics
from weather.forms import WeatherConfigForm
from weather.models import WeatherAlertType, WeatherConfig, WeatherVoicePersona

EIGHT = ["MOC087", "MOC003", "MOC021", "MOC165", "KSC043", "KSC005", "KSC103", "KSC209"]
MIXED = ["KSC169", "MOC021", "KSZ049", "NEZ066"]          # counties and public zones in three states


def bridge():
    out = StringIO()
    call_command("dump_weather_config", stdout=out)
    return json.loads(out.getvalue())


class ModelTests(TestCase):
    def setUp(self):
        self.cfg = WeatherConfig.load()

    def test_null_keeps_the_single_code_exactly(self):
        self.assertIsNone(self.cfg.nws_alert_areas)
        WeatherConfig.objects.update(nws_alert_zone="KSZ034")
        self.cfg.refresh_from_db()
        self.cfg.save()
        self.cfg.refresh_from_db()
        self.assertEqual((self.cfg.nws_alert_zone, self.cfg.nws_alert_areas), ("KSZ034", None))
        self.assertEqual(self.cfg.alert_coverage(), (["KSZ034"], "legacy", []))

    def test_save_validates_and_normalizes_without_the_admin(self):
        self.cfg.nws_alert_areas = [" ksc169", "MOC021", "KSC169", "ksz049"]
        self.cfg.save()
        self.cfg.refresh_from_db()
        self.assertEqual((self.cfg.nws_alert_areas, self.cfg.nws_alert_zone), (["KSC169", "MOC021", "KSZ049"],
                                                                                "KSC169"))
        for bad in (["KSC998"], ["KSZ049"], ["KSZ999"], [], "MOC021", [1], {"MOC021": 1}, EIGHT + ["KSC169"]):
            for update_fields in (None, ["nws_alert_areas"]):
                with self.subTest(bad=str(bad)[:30], update_fields=update_fields):
                    self.cfg.nws_alert_areas = bad
                    with self.assertRaises(ValidationError):
                        self.cfg.save(update_fields=update_fields)
        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.nws_alert_areas, ["KSC169", "MOC021", "KSZ049"])

    def test_eight_areas_in_several_states_with_zones_are_accepted_and_the_home_is_first(self):
        for areas in (EIGHT, MIXED, ["KSC143"]):
            with self.subTest(areas=areas):
                self.cfg.nws_alert_zone = "KSC143"
                self.cfg.nws_alert_areas = areas
                self.cfg.save(update_fields=["nws_alert_areas"])
                self.cfg.refresh_from_db()
                self.assertEqual((self.cfg.nws_alert_areas, self.cfg.nws_alert_zone), (areas, areas[0]))
                self.assertEqual(self.cfg.alert_coverage(), (areas, "areas", []))

    def test_unrelated_saves_never_touch_the_setting(self):
        WeatherConfig.objects.update(nws_alert_areas=["KSC998"])          # e.g. written by hand in SQL
        self.cfg.refresh_from_db()
        self.cfg.alert_sound_enabled = False
        self.cfg.save(update_fields=["alert_sound_enabled"])
        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.nws_alert_areas, ["KSC998"])
        codes, source, problems = self.cfg.alert_coverage()
        self.assertEqual((codes, source, len(problems)), ([], "areas", 1))

    def test_the_bridge_exposes_the_effective_list_both_settings_and_the_iweather_settings(self):
        WeatherConfig.objects.update(nws_alert_zone="KSC143")
        StationTimeConfig.objects.update_or_create(pk=1, defaults={"timezone": "America/Denver"})
        data = bridge()
        self.assertEqual((data["nws_alert_areas"], data["nws_alert_areas_configured"], data["nws_alert_zone"]),
                         (["KSC143"], None, "KSC143"))
        self.assertEqual((data["critical_override_enabled"], data["timed_reminders_enabled"],
                          data["timed_reminder_interval_minutes"], data["station_timezone"]),
                         (False, False, 30, "America/Denver"))
        self.assertEqual(data["alert_types"][0], {"name": "Tornado Warning", "announce": True, "reminder": True,
                                                  "beep": True, "critical": True})
        self.cfg.refresh_from_db()
        self.cfg.nws_alert_areas = EIGHT
        self.cfg.save()
        data = bridge()
        self.assertEqual((data["nws_alert_areas"], data["nws_alert_areas_configured"]), (EIGHT, EIGHT))
        WeatherConfig.objects.update(nws_alert_areas=["KSC998"])
        data = bridge()                                 # ingestion sees the bad value and reports it, never []
        self.assertEqual(data["nws_alert_areas_configured"], ["KSC998"])
        self.assertTrue(nws_counties.resolve_coverage(data["nws_alert_areas_configured"], "KSC143")[2])


class GateTests(TestCase):
    """A new station polls but does not alert until its areas are confirmed; an upgraded station is unchanged."""

    def test_a_new_station_starts_from_the_starter_area_with_alerts_off(self):
        cfg = WeatherConfig.load()
        self.assertEqual((cfg.nws_alert_zone, cfg.alert_confirmation_required, cfg.alerts_enabled),
                         ("KSC143", True, False))
        self.assertFalse(bridge()["alerts_enabled"])
        cfg.alerts_confirmed_at = timezone.now()
        cfg.save()
        self.assertTrue(bridge()["alerts_enabled"])

    def test_an_upgraded_station_row_is_not_gated(self):
        WeatherConfig.objects.create(pk=1, voice_schedule=[["default", 0, 23]])     # a row from before 0010
        cfg = WeatherConfig.load()
        self.assertEqual((cfg.alert_confirmation_required, cfg.alerts_enabled), (False, True))
        self.assertTrue(bridge()["alerts_enabled"])


class AlertTypeTests(TestCase):
    def test_the_seed_preserves_each_earlier_rule(self):
        WeatherConfig.load()
        self.assertGreater(alert_types.seed(), 100)
        rows = {t.name: t for t in WeatherAlertType.objects.all()}
        self.assertNotIn("Test", rows)
        self.assertEqual(list(WeatherAlertType.objects.values_list("name", flat=True)[:4]),
                         ["Tornado Warning", "Extreme Wind Warning", "Severe Thunderstorm Warning",
                          "Flash Flood Warning"])
        self.assertEqual({n for n, t in rows.items() if t.beep}, {
            "Tornado Warning", "Severe Thunderstorm Warning", "Tornado Watch", "Severe Thunderstorm Watch"})
        self.assertEqual({n for n, t in rows.items() if t.announce},
                         {n for n in rows if n.endswith(("Watch", "Warning"))})
        self.assertFalse(rows["Special Weather Statement"].announce)
        self.assertTrue(rows["Tornado Warning"].critical and not rows["Tornado Watch"].critical)

    def test_an_intentionally_empty_beep_list_stays_empty_and_the_seed_runs_once(self):
        cfg = WeatherConfig.load()
        cfg.alert_sound_trigger_events = []
        cfg.save()
        alert_types.seed()
        self.assertFalse(WeatherAlertType.objects.filter(beep=True).exists())
        WeatherAlertType.objects.filter(name="Tornado Warning").delete()
        WeatherAlertType.objects.filter(name="Flood Watch").update(announce=False)
        self.assertEqual(alert_types.seed(), 0)
        self.assertFalse(WeatherAlertType.objects.filter(name="Tornado Warning").exists())
        self.assertFalse(WeatherAlertType.objects.get(name="Flood Watch").announce)

    def test_an_unlisted_type_follows_the_earlier_rules_after_every_listed_type(self):
        listed = [{"name": "Flood Watch", "announce": False, "reminder": True, "beep": False, "critical": False}]
        self.assertEqual(nws_alert_types.policy("Flood Watch", listed), (0, False, True, False, False))
        rank, announce, reminder, beep, critical = nws_alert_types.policy("Tornado Warning", listed, ["tornado"])
        self.assertEqual((announce, reminder, beep, critical), (True, True, True, False))
        self.assertGreater(rank, 0)
        self.assertEqual(nws_alert_types.policy("Air Quality Alert", listed)[1:], (False, False, False, False))


@override_settings(SECURE_SSL_REDIRECT=False)
class AdminTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("areas-admin", "c@example.invalid", "pw"))
        voice = StationTTSVoice.objects.create(name="areas_voice", enabled=True, provider_voice="af_jessica",
                                               engine=StationTTSVoice.Engine.KOKORO)
        WeatherVoicePersona.objects.create(slot="default", tts_voice=voice)
        self.cfg = WeatherConfig.objects.create(pk=1, voice_schedule=[["default", 0, 23]], nws_alert_zone="KSC143")
        self.change_url = reverse("admin:weather_weatherconfig_change", args=[1])
        self.discovery_url = reverse("admin:weather_weatherconfig_nws_discovery")

    def form(self, home="KSC143", extra=()):
        form = WeatherConfigForm(data={"nws_alert_zone": home, "additional_alert_areas": list(extra)},
                                 instance=WeatherConfig.objects.get(pk=1))
        form.is_valid()
        return form

    def errors(self, form, field):
        return " ".join(form.errors.get(field, []))

    def store(self, areas):
        cfg = WeatherConfig.objects.get(pk=1)
        cfg.nws_alert_areas = areas
        cfg.save()

    def page(self):
        with patch("socket.socket.connect", side_effect=AssertionError("network")) as connect, \
                patch("weather.nws_discovery.requests.Session.get") as get:
            body = self.client.get(self.change_url).content.decode()
        get.assert_not_called()
        self.assertFalse([c for c in connect.call_args_list if "weather.gov" in str(c)])
        return body

    def test_home_and_additional_areas_make_one_list_with_the_home_first(self):
        form = self.form(" ksc169 ", ["MOC021", "KSZ049", "KSC169"])
        self.assertEqual((self.errors(form, "nws_alert_zone"), self.errors(form, "additional_alert_areas")), ("", ""))
        self.assertEqual(form.instance.nws_alert_areas, ["KSC169", "MOC021", "KSZ049"])

    def test_unusable_input_is_refused_on_the_field_it_concerns(self):
        for home, extra, field, expected in (
                ("KSZ049", ["MOC021"], "nws_alert_zone", "cannot be the home area"),
                ("KSC998", ["MOC021"], "nws_alert_zone", "not in the NWS county list"),
                ("KSC143", EIGHT, "additional_alert_areas", "At most 8"),
                ("KSC143", ["KSZ999"], "additional_alert_areas", "Select a valid choice")):
            with self.subTest(home=home, extra=extra[:2]):
                self.assertIn(expected, self.errors(self.form(home, extra), field))

    def test_without_additional_areas_the_earlier_single_code_rule_applies(self):
        form = self.form("KSZ034")                                  # an existing zone code keeps working
        self.assertEqual((self.errors(form, "nws_alert_zone"), form.instance.nws_alert_areas), ("", None))
        self.assertIn("not an NWS county or zone code", self.errors(self.form("nonsense"), "nws_alert_zone"))
        self.store(["KSC143", "MOC021"])
        self.assertEqual(self.form("KSC143").instance.nws_alert_areas, ["KSC143"])     # a list stays a list

    def test_the_page_shows_names_a_searchable_selector_and_explanations(self):
        self.store(["KSC143", "MOC021", "KSZ049"])
        body = self.page()
        for expected in ("KSC143 (Ottawa, KS) -- home county", "MOC021 (Buchanan, MO)",
                         "KSZ049 (", "forecast zone", "SAME area codes", "Automatic alerts are on",
                         'class="selectfilter"', "<datalist", "Saline, KS -- county KSC169",
                         "Which alert types are announced"):
            self.assertIn(expected, body)
        self.assertIn("not in the Weather Alert Type list", body)                     # the type list decides

    def test_the_page_explains_a_legacy_forecast_zone_and_an_unusable_list(self):
        WeatherConfig.objects.update(nws_alert_zone="KSZ034")
        self.assertIn("tornado and severe thunderstorm warnings and watches are left out", self.page())
        WeatherConfig.objects.update(nws_alert_areas=["KSC998"])
        self.assertIn("NWS alerts are not polled", self.page())

    def post_page(self, **changes):
        """The change page exactly as a browser would send it back, with ``changes``."""
        form = self.client.get(self.change_url).context["adminform"].form
        data = {}
        for name, field in form.fields.items():
            value = form.get_initial_for_field(field, name)
            if name == "voice_schedule":
                for hour in range(24):
                    data[f"voice_schedule_{hour}"] = "default"
            elif value is True:
                data[name] = "on"
            elif value not in (None, False):
                data[name] = getattr(value, "pk", value)
        data.update(changes)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.change_url, data)

    def test_a_save_through_the_page_is_stored_and_audited(self):
        response = self.post_page(nws_alert_zone="MOC087", additional_alert_areas=EIGHT[1:])
        if response.status_code != 302:
            self.fail(response.context["adminform"].form.errors)
        self.cfg.refresh_from_db()
        self.assertEqual((self.cfg.nws_alert_areas, self.cfg.nws_alert_zone), (EIGHT, "MOC087"))
        event = SystemEvent.objects.filter(title="Weather configuration updated").latest("id")
        change = event.detail["changes"]["nws_alert_areas"]
        self.assertIsNone(change["old"])
        self.assertEqual(change["new"]["count"], 8)
        self.assertIn("MOC021 (Buchanan, MO)", change["new"]["areas"])
        self.assertEqual(event.detail["apply_modes"]["nws_alert_areas"], "next_weather_ingest_cycle")

    def test_a_save_without_changes_keeps_null_the_beep_list_and_is_not_audited(self):
        WeatherConfig.objects.update(alert_sound_trigger_events=["Tornado"])
        self.assertEqual(self.post_page().status_code, 302)
        self.cfg.refresh_from_db()
        self.assertEqual((self.cfg.nws_alert_areas, self.cfg.nws_alert_zone, self.cfg.alert_sound_trigger_events),
                         (None, "KSC143", ["Tornado"]))
        for event in SystemEvent.objects.filter(title="Weather configuration updated"):
            self.assertNotIn("nws_alert_areas", event.detail["changed_fields"])
            self.assertNotIn("nws_alert_zone", event.detail["changed_fields"])

    def test_a_new_station_is_confirmed_only_by_the_explicit_checkbox(self):
        WeatherConfig.objects.update(alert_confirmation_required=True)
        body = self.page()
        self.assertIn("Automatic alerts are off on this new station", body)
        self.assertIn("Turn on automatic alerts for these areas", body)
        self.assertEqual(self.post_page(nws_alert_zone="KSC169").status_code, 302)
        self.cfg.refresh_from_db()
        self.assertFalse(self.cfg.alerts_enabled)
        self.assertEqual(self.post_page(confirm_alert_areas="on").status_code, 302)
        self.cfg.refresh_from_db()
        self.assertTrue(self.cfg.alerts_enabled)
        self.assertNotIn("Turn on automatic alerts for these areas", self.page())
        event = SystemEvent.objects.filter(title="Weather configuration updated").latest("id")
        self.assertIn("alerts_confirmed_at", event.detail["changed_fields"])

    def test_the_alert_type_list_is_sortable_editable_and_audited(self):
        body = self.client.get(reverse("admin:weather_weatheralerttype_changelist")).content.decode()
        self.assertIn("Tornado Warning", body)
        self.assertIn("Order is announcement priority", body)
        flood = WeatherAlertType.objects.get(name="Flood Watch")
        url = reverse("admin:weather_weatheralerttype_change", args=[flood.pk])
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, {"name": "Flood Watch", "reminder": "on", "beep": "on"})
        self.assertEqual(response.status_code, 302)
        flood.refresh_from_db()
        self.assertEqual((flood.announce, flood.reminder, flood.beep), (False, True, True))
        event = SystemEvent.objects.filter(title="Weather alert type Flood Watch updated").get()
        self.assertEqual(set(event.detail["changed_fields"]), {"announce", "beep"})

    def test_the_audit_never_copies_an_unusable_value(self):
        self.assertEqual(_alert_areas_audit_value(["<script>", "KSC143"])["representation"],
                         "invalid_area_list_omitted")

    # ---- discovery ----

    def apply(self, county="KSC143"):
        response = self.client.post(self.discovery_url, {
            "action": "apply", "grid_id": "EAX", "grid_x": "30", "grid_y": "60", "county_ugc": county}, follow=True)
        self.cfg.refresh_from_db()
        return response.content.decode()

    def test_apply_without_a_list_behaves_as_before(self):
        self.apply("MOC021")
        self.assertEqual((self.cfg.nws_alert_zone, self.cfg.nws_alert_areas), ("MOC021", None))

    def test_apply_makes_the_county_home_and_keeps_the_previous_home(self):
        self.store(["MOC021", "KSC043"])
        self.assertIn("other alert areas are unchanged", self.apply("MOC021"))
        self.assertEqual((self.cfg.nws_alert_zone, self.cfg.nws_alert_areas), ("MOC021", ["MOC021", "KSC043"]))
        self.assertIn("MOC021 (Buchanan, MO) is kept", self.apply("MOC049"))
        self.assertEqual((self.cfg.nws_alert_zone, self.cfg.nws_alert_areas),
                         ("MOC049", ["MOC049", "MOC021", "KSC043"]))
        self.apply("KSC043")
        self.assertEqual(self.cfg.nws_alert_areas, ["KSC043", "MOC049", "MOC021"])

    def test_apply_changes_nothing_when_the_list_cannot_take_the_county(self):
        for stored, county in ((EIGHT, "MOC049"), (["KSC998"], "MOC049"), (EIGHT, "MOC998"), (EIGHT, "nonsense")):
            WeatherConfig.objects.update(nws_alert_areas=stored, nws_alert_zone=stored[0], nws_forecast_office="TOP")
            self.apply(county)
            with self.subTest(county=county, stored=len(stored)):
                self.assertEqual((self.cfg.nws_alert_areas, self.cfg.nws_alert_zone, self.cfg.nws_forecast_office),
                                 (stored, stored[0], "TOP"))

    def test_the_preview_says_what_apply_will_do(self):
        self.store(EIGHT)
        with patch("weather.admin.fetch_nws_point", return_value={
                "grid_id": "EAX", "grid_x": 30, "grid_y": 60, "county_ugc": "MOC021", "forecast_zone_ugc": "MOZ020"}):
            body = self.client.post(self.discovery_url, {"action": "discover"}).content.decode()
        self.assertIn("MOC165 (Platte, MO)", body)
        self.assertIn("previous home county is kept as an additional area", re.sub(r"\s+", " ", body))


class DiagnosticsTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="isadoraair-counties-diag-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.now = timezone.now()
        WeatherConfig.load()

    def fact(self, *, counties=None, zone="KSC143", polled=None, age=2, **record):
        WeatherConfig.objects.update(nws_alert_areas=counties, nws_alert_zone=zone)
        path = self.dir / "nws_alert_fetch_status.json"
        path.unlink(missing_ok=True)
        if polled is not None or record:
            at = (self.now - timedelta(minutes=age)).isoformat()
            data = {"ok": True, "kind": None, "checked_at": at, "status_code": 200, "error": None,
                    "failing_since": None, "last_complete": polled and {"checked_at": at, "counties": polled}}
            if record:
                data.update(ok=False, failing_since=at, **record)
            path.write_text(json.dumps(data))
        return get_weather_diagnostics(now=self.now, data_dir=self.dir).get("nws_alert_coverage")

    def test_states(self):
        two = ["KSC143", "MOC021"]
        cases = (
            ("never polled", dict(), "ready", "KSC143 (Ottawa, KS)"),
            ("as polled", dict(counties=two, polled=two), "ready", "MOC021 (Buchanan, MO)"),
            ("just saved", dict(counties=two, polled=["KSC143", "KSC169"]), "ready",
             "not polled yet: MOC021; still in the last snapshot: KSC169"),
            ("polling stopped", dict(counties=two, polled=["KSC143"], age=60), "degraded", "not in effect yet"),
            ("new list fails", dict(counties=two, polled=["KSC143"], kind="upstream", status_code=503), "degraded",
             "not in effect yet"),
            ("refused by NWS", dict(counties=two, kind="config", status_code=400, error="HTTP 400"), "needs_attention",
             "refused"),
            ("partial", dict(polled=["KSC143"], kind="partial", error="1 problem(s)"), "degraded", "incomplete"),
            ("unusable", dict(counties=["KSC998"]), "needs_attention", "unusable"),
            ("legacy zone", dict(zone="KSZ034"), "degraded", "forecast-zone"),
            ("legacy unknown", dict(zone="KSC999"), "needs_attention", "not in the NWS county list"),
        )
        for name, arguments, state, text in cases:
            with self.subTest(name):
                fact = self.fact(**arguments)
                self.assertEqual(fact.state, state, fact.summary)
                self.assertIn(text, fact.summary)

    def test_unknown_earlier_cancellations_are_shown_until_a_complete_answer(self):
        since = "2026-01-01T00:00:00Z"
        for kind in ("upstream", "partial", "local"):
            with self.subTest(kind=kind):
                fact = self.fact(polled=["KSC143"], kind=kind, unverified_since=since)
                self.assertEqual((fact.state, fact.evidence["unverified_since"]), ("degraded", since))
                self.assertIn("cancellations may be unknown", fact.summary)
        self.assertEqual(self.fact(counties=["KSC998"], kind="config", unverified_since=since).state, "needs_attention")
        for arguments in (dict(), dict(kind="upstream", unverified_since="soon"), dict(kind="upstream")):
            self.assertNotIn("unverified_since", self.fact(polled=["KSC143"], **arguments).evidence)

    def test_evidence_has_both_coverages_and_the_legacy_setting(self):
        fact = self.fact(counties=["KSC143", "MOC021"], polled=["KSC143"])
        self.assertEqual((fact.evidence["saved_counties"], fact.evidence["last_polled_counties"],
                          fact.evidence["legacy_nws_alert_zone"]), (["KSC143", "MOC021"], ["KSC143"], "KSC143"))

    def test_a_damaged_record_is_not_an_error(self):
        for content in ("{", "[]", '{"last_complete": 1}', '{"last_complete": {"checked_at": "x", "counties": [1]}}'):
            self.fact()
            (self.dir / "nws_alert_fetch_status.json").write_text(content)
            fact = get_weather_diagnostics(now=self.now, data_dir=self.dir).get("nws_alert_coverage")
            self.assertIsNone(fact.evidence["last_polled_counties"])

    def test_it_is_part_of_the_setup_status_page(self):
        from weather import setup_status
        self.assertIn("nws_alert_coverage", setup_status._EXACT_KEY_GROUPS)
        self.assertEqual(setup_status._FRIENDLY_LABELS["nws_alert_coverage"], "NWS Alert Areas")
