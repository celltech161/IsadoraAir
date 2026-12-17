"""The multi-county NWS alert setting: model, admin form, discovery, audit, bridge and diagnostics.  No network."""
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

from isadoraair import nws_counties
from isadoraair.tts.models import StationTTSVoice
from monitoring.models import SystemEvent
from weather.admin import _alert_counties_audit_value
from weather.diagnostics import get_weather_diagnostics
from weather.forms import WeatherConfigForm
from weather.models import WeatherConfig, WeatherVoicePersona

EIGHT = ["MOC087", "MOC003", "MOC021", "MOC165", "KSC043", "KSC005", "KSC103", "KSC209"]


def bridge():
    out = StringIO()
    call_command("dump_weather_config", stdout=out)
    return json.loads(out.getvalue())


class ModelTests(TestCase):
    def setUp(self):
        self.cfg = WeatherConfig.load()

    def test_null_keeps_the_single_code_exactly(self):
        self.assertIsNone(self.cfg.nws_alert_counties)
        WeatherConfig.objects.update(nws_alert_zone="KSZ034")
        self.cfg.refresh_from_db()
        self.cfg.save()
        self.cfg.refresh_from_db()
        self.assertEqual((self.cfg.nws_alert_zone, self.cfg.nws_alert_counties), ("KSZ034", None))
        self.assertEqual(self.cfg.alert_coverage(), (["KSZ034"], "legacy", []))

    def test_save_validates_and_normalizes_without_the_admin(self):
        self.cfg.nws_alert_counties = [" moc021", "KSC043", "MOC021"]
        self.cfg.save()
        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.nws_alert_counties, ["MOC021", "KSC043"])
        for bad in (["KSC998"], ["KSZ034"], [], "MOC021", [1], {"MOC021": 1},
                    sorted(nws_counties.catalogue()["counties"])[:51]):
            for update_fields in (None, ["nws_alert_counties"]):
                with self.subTest(bad=str(bad)[:30], update_fields=update_fields):
                    self.cfg.nws_alert_counties = bad
                    with self.assertRaises(ValidationError):
                        self.cfg.save(update_fields=update_fields)
        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.nws_alert_counties, ["MOC021", "KSC043"])

    def test_the_single_code_stays_inside_the_list_for_older_software(self):
        self.cfg.nws_alert_zone = "KSC143"
        self.cfg.nws_alert_counties = ["MOC021", "KSC043"]
        self.cfg.save(update_fields=["nws_alert_counties"])
        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.nws_alert_zone, "MOC021")
        self.cfg.nws_alert_zone = "KSC043"
        self.cfg.save()
        self.assertEqual(self.cfg.nws_alert_zone, "KSC043")

    def test_unrelated_saves_never_touch_the_setting(self):
        WeatherConfig.objects.update(nws_alert_counties=["KSC998"])       # e.g. written by hand in SQL
        self.cfg.refresh_from_db()
        self.cfg.alert_sound_enabled = False
        self.cfg.save(update_fields=["alert_sound_enabled"])
        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.nws_alert_counties, ["KSC998"])
        codes, source, problems = self.cfg.alert_coverage()
        self.assertEqual((codes, source, len(problems)), ([], "counties", 1))

    def test_the_bridge_exposes_the_effective_list_and_both_settings(self):
        WeatherConfig.objects.update(nws_alert_zone="KSC143")
        data = bridge()
        self.assertEqual((data["nws_alert_counties"], data["nws_alert_counties_configured"], data["nws_alert_zone"]),
                         (["KSC143"], None, "KSC143"))
        self.cfg.refresh_from_db()
        self.cfg.nws_alert_counties = EIGHT
        self.cfg.save()
        data = bridge()
        self.assertEqual((data["nws_alert_counties"], data["nws_alert_counties_configured"]), (EIGHT, EIGHT))
        WeatherConfig.objects.update(nws_alert_counties=["KSC998"])
        data = bridge()                                 # ingestion sees the bad value and reports it, never []
        self.assertEqual(data["nws_alert_counties_configured"], ["KSC998"])
        self.assertTrue(nws_counties.resolve_coverage(data["nws_alert_counties_configured"], "KSC143")[2])


@override_settings(SECURE_SSL_REDIRECT=False)
class AdminTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("counties-admin", "c@example.invalid", "pw"))
        voice = StationTTSVoice.objects.create(name="counties_voice", enabled=True, provider_voice="af_jessica",
                                               engine=StationTTSVoice.Engine.KOKORO)
        WeatherVoicePersona.objects.create(slot="default", tts_voice=voice)
        self.cfg = WeatherConfig.objects.create(pk=1, voice_schedule=[["default", 0, 23]], nws_alert_zone="KSC143")
        self.change_url = reverse("admin:weather_weatherconfig_change", args=[1])
        self.discovery_url = reverse("admin:weather_weatherconfig_nws_discovery")

    def form_errors(self, text):
        form = WeatherConfigForm(data={"nws_alert_counties_text": text}, instance=WeatherConfig.objects.get(pk=1))
        form.is_valid()
        return " ".join(form.errors.get("nws_alert_counties_text", [])), form

    def store(self, counties):
        cfg = WeatherConfig.objects.get(pk=1)
        cfg.nws_alert_counties = counties
        cfg.save()

    def page(self):
        with patch("socket.socket.connect", side_effect=AssertionError("network")) as connect, \
                patch("weather.nws_discovery.requests.Session.get") as get:
            body = self.client.get(self.change_url).content.decode()
        get.assert_not_called()
        self.assertFalse([c for c in connect.call_args_list if "weather.gov" in str(c)])
        return body

    def test_input_by_line_or_comma_is_normalized(self):
        errors, form = self.form_errors("moc021, KSC043\r\nksc043\n\n KSC005 ")
        self.assertEqual((errors, form.instance.nws_alert_counties), ("", ["MOC021", "KSC043", "KSC005"]))

    def test_unusable_input_is_refused_with_the_reason(self):
        for text, expected in (("KSZ034", "forecast-zone"), ("KSC998", "not in the NWS county list"),
                               ("029021", "not an NWS county code"), ("KSC143 nonsense", "not an NWS county code")):
            self.assertIn(expected, self.form_errors(text)[0])
        self.assertIn("At most 50", self.form_errors(" ".join(sorted(nws_counties.catalogue()["counties"])[:51]))[0])

    def test_blank_means_unchanged_only_while_no_list_was_saved(self):
        self.assertEqual(self.form_errors("")[0], "")
        self.store(["MOC021"])
        self.assertIn("At least one county", self.form_errors("")[0])

    def test_the_page_shows_names_states_and_explanations(self):
        self.store(EIGHT)
        body = self.page()
        for expected in ("MOC021 (Buchanan, MO)", "KSC043 (Doniphan, KS)", "forecast-zone codes", "SAME area codes"):
            self.assertIn(expected, body)

    def test_the_page_explains_a_legacy_forecast_zone_and_an_unusable_list(self):
        WeatherConfig.objects.update(nws_alert_zone="KSZ034")
        self.assertIn("tornado and severe thunderstorm warnings and watches are left out", self.page())
        WeatherConfig.objects.update(nws_alert_counties=["KSC998"])
        body = self.page()
        self.assertIn("NWS alerts are not polled", body)
        self.assertRegex(body, r"<textarea[^>]*nws_alert_counties_text[^>]*>\s*KSC998")     # shown for repair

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

    def test_a_save_through_the_page_is_stored_audited_and_explains_the_moved_single_code(self):
        response = self.post_page(nws_alert_counties_text="\n".join(EIGHT))
        if response.status_code != 302:
            self.fail(response.context["adminform"].form.errors)
        self.cfg.refresh_from_db()
        self.assertEqual((self.cfg.nws_alert_counties, self.cfg.nws_alert_zone), (EIGHT, "MOC087"))
        page = self.client.get(self.change_url).content.decode()
        self.assertIn("The single alert county was set to MOC087 (Holt, MO)", page)
        event = SystemEvent.objects.filter(title="Weather configuration updated").latest("id")
        change = event.detail["changes"]["nws_alert_counties"]
        self.assertIsNone(change["old"])
        self.assertEqual(change["new"]["count"], 8)
        self.assertIn("MOC021 (Buchanan, MO)", change["new"]["counties"])
        self.assertEqual(event.detail["apply_modes"]["nws_alert_counties"], "next_weather_ingest_cycle")

    def test_a_save_without_changes_keeps_null_and_is_not_audited(self):
        self.assertEqual(self.post_page().status_code, 302)
        self.cfg.refresh_from_db()
        self.assertEqual((self.cfg.nws_alert_counties, self.cfg.nws_alert_zone), (None, "KSC143"))
        for event in SystemEvent.objects.filter(title="Weather configuration updated"):
            self.assertNotIn("nws_alert_counties", event.detail["changed_fields"])
            self.assertNotIn("nws_alert_zone", event.detail["changed_fields"])

    def test_the_audit_never_copies_an_unusable_value(self):
        self.assertEqual(_alert_counties_audit_value(["<script>", "KSC143"])["representation"],
                         "invalid_county_list_omitted")

    # ---- discovery ----

    def apply(self, county="KSC143"):
        response = self.client.post(self.discovery_url, {
            "action": "apply", "grid_id": "EAX", "grid_x": "30", "grid_y": "60", "county_ugc": county}, follow=True)
        self.cfg.refresh_from_db()
        return response.content.decode()

    def test_apply_without_a_list_behaves_as_before(self):
        self.apply("MOC021")
        self.assertEqual((self.cfg.nws_alert_zone, self.cfg.nws_alert_counties), ("MOC021", None))

    def test_apply_never_discards_a_list_and_adds_the_missing_local_county(self):
        self.store(EIGHT)
        self.assertIn("are unchanged", self.apply("MOC021"))
        self.assertEqual((self.cfg.nws_alert_zone, self.cfg.nws_alert_counties), ("MOC021", EIGHT))
        self.assertIn("MOC049 (Clinton, MO) was added", self.apply("MOC049"))
        self.assertEqual((self.cfg.nws_alert_zone, self.cfg.nws_alert_counties), ("MOC049", EIGHT + ["MOC049"]))

    def test_apply_changes_nothing_when_the_list_cannot_take_the_county(self):
        fifty = [c for c in sorted(nws_counties.catalogue()["counties"]) if c != "MOC049"][:50]
        for stored, county in ((fifty, "MOC049"), (["KSC998"], "MOC049"), (EIGHT, "MOC998"), (EIGHT, "nonsense")):
            WeatherConfig.objects.update(nws_alert_counties=stored, nws_alert_zone="MOC021", nws_forecast_office="TOP")
            self.apply(county)
            with self.subTest(county=county, stored=len(stored)):
                self.assertEqual((self.cfg.nws_alert_counties, self.cfg.nws_alert_zone, self.cfg.nws_forecast_office),
                                 (stored, "MOC021", "TOP"))

    def test_the_preview_says_what_apply_will_do(self):
        self.store(EIGHT)
        with patch("weather.admin.fetch_nws_point", return_value={
                "grid_id": "EAX", "grid_x": 30, "grid_y": 60, "county_ugc": "MOC021", "forecast_zone_ugc": "MOZ020"}):
            body = self.client.post(self.discovery_url, {"action": "discover"}).content.decode()
        self.assertIn("MOC165 (Platte, MO)", body)
        self.assertIn("Apply adds it", re.sub(r"\s+", " ", body))


class DiagnosticsTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="isadoraair-counties-diag-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.now = timezone.now()
        WeatherConfig.load()

    def fact(self, *, counties=None, zone="KSC143", polled=None, age=2, **record):
        WeatherConfig.objects.update(nws_alert_counties=counties, nws_alert_zone=zone)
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
        self.assertEqual(setup_status._FRIENDLY_LABELS["nws_alert_coverage"], "NWS Alert Counties")
