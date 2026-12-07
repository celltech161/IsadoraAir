"""2.1-B Release D (D2, D3): shared cassette control, tooltips and recording-rule badges.

Rendered-page checks for the Console and the Remote DJ page, plus the
presentation vocabulary shipped in the static scripts. Behaviour over time
(4 s transient notices, polling, red-over-yellow) is exercised in a real
browser by the Release D browser QA; these tests pin the markup and text.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.test import TestCase, override_settings

from authz.models import ScheduleAccessConfig

STATIC = Path(settings.BASE_DIR) / "aircheck" / "static" / "aircheck"


def button(page, ident):
    match = re.search(rf'<button[^>]*\bid="{ident}"[^>]*>(.*?)</button>', page, re.S)
    assert match, f"{ident} missing"
    return match.group(0), match.group(1)


@override_settings(SECURE_SSL_REDIRECT=False)
class CassetteControlTests(TestCase):
    def setUp(self):
        config = ScheduleAccessConfig.load()
        config.scheduled_enforcement_enabled = False
        config.save()
        self.superuser = User.objects.create_superuser("rd_su", "su@example.invalid", "pw")
        self.remote_host = User.objects.create_user("rd_remote", password="pw")
        self.remote_host.groups.add(Group.objects.get(name="remote_dj"))

    def console(self):
        self.client.force_login(self.superuser)
        return self.client.get("/").content.decode("utf-8")

    def test_console_cassette_is_an_icon_with_elapsed_time_and_no_text_state(self):
        whole, inner = button(self.console(), "manualAircheckBtn")
        self.assertIn('title="Toggle Aircheck recording."', whole)
        self.assertIn('data-aircheck="idle"', whole)
        self.assertIn('aria-label="Toggle Aircheck recording. Aircheck unavailable"', whole)
        self.assertIn('class="manual-aircheck-icon"', inner)
        self.assertIn('id="manualAircheckTime"', inner)              # elapsed time stays
        self.assertNotIn("manualAircheckLabel", inner)                # no ON / OFF / REC text
        self.assertNotIn("ops-icon-chip", inner)                      # no gray circle
        visible = re.sub(r"<[^>]+>", "", inner).replace("--:--:--", "").strip()
        self.assertEqual(visible, "")

    def test_cassette_colours_red_wins_over_yellow(self):
        page = self.console()
        css = page[page.index("#manualAircheckBtn"):]
        finalizing = css.index('#manualAircheckBtn[data-aircheck="finalizing"]')
        recording = css.index('#manualAircheckBtn[data-aircheck="recording"]')
        self.assertIn("#facc15", css[finalizing:recording])            # yellow
        self.assertIn("#ef4444", css[recording:recording + 400])       # red
        script = (STATIC / "manual_console.js").read_text()
        self.assertIn("=== 'true' ? 'recording' : finalizing ? 'finalizing' : 'idle'", script)
        self.assertNotIn("manualAircheckLabel", script)

    def test_manual_and_remote_mic_tooltips_on_both_pages(self):
        console = self.console()
        whole, _ = button(console, "manualModeBtn")
        self.assertIn('title="Manual stops automatic playlist advancement."', whole)
        self.assertIn("btn.title = 'Manual stops automatic playlist advancement.';", console)
        self.assertIn("const RDJ_CALIBRATE_TITLE = 'Click to calibrate your mic level before connecting.';", console)
        self.client.force_login(self.remote_host)
        remote = self.client.get("/remote-dj/").content.decode("utf-8")
        whole, _ = button(remote, "manualModeBtn")
        self.assertIn('title="Manual stops automatic playlist advancement."', whole)
        self.assertIn("btn.title = RDJ_CALIBRATE_TITLE;", remote)
        self.assertNotIn('id="manualAircheckBtn"', remote)           # Remote DJ gains no recorder control

    def test_transient_notices_use_a_four_second_timer_keyed_on_content(self):
        script = (STATIC / "manual_console.js").read_text()
        self.assertIn("const TRANSIENT_MS = 4000;", script)
        self.assertIn("const TOOLTIP = 'Toggle Aircheck recording.';", script)
        # A repeated poll with the same notice keeps the original timer.
        self.assertIn("if (!entry || entry.key !== key) {", script)
        self.assertIn("now - entry.since >= TRANSIENT_MS", script)


class RuleBadgeTests(TestCase):
    def test_operator_vocabulary_is_scheduled_inherited_excluded(self):
        for name in ("schedule_recording.js", "recording.js"):
            with self.subTest(script=name):
                script = (STATIC / name).read_text()
                for word in ("Scheduled", "Inherited", "Excluded"):
                    self.assertIn(word, script)
                for gone in ("'Explicit'", "'Assigned'", "ASSIGNED", "EXPLICIT", ">Explicit<"):
                    self.assertNotIn(gone, script)
        css = (STATIC / "schedule_recording.css").read_text()
        self.assertIn(".rec-tag-scheduled", css)
        self.assertIn(".rec-tag-excluded", css)
        scheduled = css[css.index(".rec-tag-scheduled"):].split("}")[0]
        self.assertNotRegex(scheduled, r"#(ef4444|dc2626|f87171|b91c1c)")  # red stays reserved
