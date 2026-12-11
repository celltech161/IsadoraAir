"""Guarded Chromium and Firefox qualification of the rendered Console and Admin."""
import json
import unittest
from urllib.parse import urlparse

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import Client, override_settings

from library.models import PlayoutTransportConfig, UITheme
from library.tests.test_start_next_browser_2_23 import (
    DESKTOP, MOBILE_LANDSCAPE, MOBILE_PORTRAIT, START_NEXT, _StartNextBrowserBase, sn_state, sync_playwright,
)

STOP = "fade_to_stop"
ATTEMPT = "o" * 24
OWNER = {"identity": "known", "display_name": "Fixture Host", "is_current_user": True, "gate_generation": 1}
ADMIN = "/admin/library/playouttransportconfig/1/change/"


class _FadeToStopBrowserBase(_StartNextBrowserBase):
    def setUp(self):
        super().setUp()
        self.set_transport()

    def _route(self, route, request):
        if request.method == "POST" and urlparse(request.url).path == START_NEXT:
            self.posts.append((START_NEXT, request.post_data))
            self.request_serial += 1
            return route.fulfill(status=202, json={
                "ok": True, "accepted": True, "executed": False, "outcome": "queued",
                "request_id": self.request_id,
            })
        return super()._route(route, request)

    @property
    def request_id(self):
        return f"{self.request_serial:032x}"

    def set_transport(self, *, live="A", active=None, recent=(), remote=False, allowed=True, **extra):
        if remote:
            extra.update(remote_dj_connected=True, remote_dj_owner={**OWNER, "browser_key": self.browser_key(ATTEMPT)})
        self.state = sn_state(
            live=live or "A", manual_mode=bool(active), remote_dj_owner_supported=True,
            fade_to_stop_authority={"studio": allowed, "remote_dj": allowed},
            fade_to_stop={"version": 1, "available": not active and bool(live),
                          "reason": "interruption_active" if active else None, "active": active, "recent": list(recent)},
            **extra,
        )
        if live is None:
            self.state["decks"] = {"A": None, "B": None}

    def press(self, page, selector="#fadeToStopBtn"):
        page.locator(selector).click()
        page.wait_for_function("() => !!fadeStopUi.pending?.requestId")
        return self.sn_posts()[-1]

    def expect_status(self, page, message):
        self.repoll(page, "(msg) => document.querySelector('#fadeToStopStatus').textContent.includes(msg)", message)

    def hold(self, client=None, *, remote=False, phase="holding", outcome="completed", request_id=None):
        return {
            "request_id": request_id or self.request_id,
            "client_request_id": client,
            "engine_instance": self.engine_instance,
            "owner_scope": "remote_dj" if remote else "studio",
            "owner_browser_key": self.browser_key(ATTEMPT) if remote else None,
            "accepted_at": self.state["timestamp"] - 0.2, "fade_ends_at": self.state["timestamp"] + 0.8,
            "phase": phase, "outcome": outcome,
        }

    def owning_page(self, *, viewport=DESKTOP, live="A"):
        self.set_transport(remote=True, live=live)
        page = self.open_console(self.host, "/remote-dj/", viewport=viewport)
        self.assertTrue(page.locator("#fadeToStopBtn").is_disabled())
        self.become_owner_browser(page, ATTEMPT)
        self.repoll(page, "() => !document.querySelector('#fadeToStopBtn').disabled")
        return page

    def test_actual_layout_approved_icon_themes_and_mobile_deck_order(self):
        studio = self.open_console(self.superuser, viewport=DESKTOP)
        remote = self.owning_page()
        for page, name in ((studio, "desktop-studio-dark"), (remote, "desktop-remote-dark")):
            deck, start, stop = (self.box(page, sel) for sel in ("#deck-A", "#startNextBtn", "#fadeToStopBtn"))
            self.assertAlmostEqual(start["top"], deck["top"], delta=1)
            self.assertAlmostEqual(stop["bottom"], deck["bottom"], delta=1)
            self.assertAlmostEqual(start["height"], stop["height"], delta=1)
            self.assertAlmostEqual(start["width"], stop["width"], delta=1)
            self.assertLess(start["bottom"], stop["top"])
            self.assertGreaterEqual(stop["height"], 44)
            icon = page.get_by_role("button", name="Fade to Stop", exact=True).locator("svg")
            self.assertEqual(icon.get_attribute("aria-hidden"), "true")
            self.assertEqual(icon.locator("path").get_attribute("d"), "M15 3H33L45 15V33L33 45H15L3 33V15Z")
            self.assertEqual(icon.locator("rect").evaluate_all("els => els.map(e => e.getAttribute('height'))"),
                             ["24", "20", "16", "12", "8", "4"])
            self.no_horizontal_overflow(page)
            page.evaluate("() => document.activeElement.blur()")
            self.shot(page, name)
        remote.set_viewport_size(MOBILE_LANDSCAPE)
        self.no_horizontal_overflow(remote)
        self.assertGreaterEqual(self.box(remote, "#fadeToStopBtn")["height"], 44)
        self.shot(remote, "mobile-landscape-remote-dark")

        theme = UITheme.load()
        theme.bg_dark, theme.bg_darker, theme.panel_bg = "#f8fafc", "#e2e8f0", "#ffffff"
        theme.text_main, theme.text_muted = "#0f172a", "#475569"
        theme.border_subtle, theme.accent = "rgba(15, 23, 42, 0.25)", "#15803d"
        theme.deck_text_shadow_color = "rgba(255, 255, 255, 0.0)"
        theme.save()
        portrait = self.owning_page(viewport=MOBILE_PORTRAIT, live="B")
        live, start, stop, preview = (self.box(portrait, sel) for sel in
                                     ("#deck-B", "#startNextBtn", "#fadeToStopBtn", "#deck-A"))
        self.assertLessEqual(live["bottom"], start["top"])
        self.assertLessEqual(start["bottom"], stop["top"])
        self.assertLessEqual(stop["bottom"], preview["top"])
        self.assertAlmostEqual(start["width"], stop["width"], delta=1)
        self.assertGreaterEqual(stop["height"], 44)
        self.assertGreaterEqual(self.contrast(portrait, "#fadeToStopBtn"), 4.5)
        self.no_horizontal_overflow(portrait)
        self.shot(portrait, "mobile-portrait-remote-light")
        self.assertEqual(self.posts, [])

    def test_keyboard_queue_fade_completion_and_bound_start_next_auto_manual(self):
        page = self.open_console(self.superuser)
        fade = page.get_by_role("button", name="Fade to Stop", exact=True)
        fade.focus()
        self.assertEqual(fade.evaluate("el => getComputedStyle(el).outlineStyle"), "solid")
        fade.press("Enter")
        page.evaluate("() => { document.querySelector('#fadeToStopBtn').click(); sendFadeStop('fade_to_stop'); }")
        page.wait_for_function("() => !!fadeStopUi.pending?.requestId")
        self.assertEqual(len(self.sn_posts()), 1)
        first = self.sn_posts()[0]
        self.assertEqual(first["action"], STOP)
        self.assertEqual(first["expected"]["live_decks"], [{"slot": "A", "log_item_id": 5101, "generation": 7}])
        self.assertIn("queued", page.locator("#fadeToStopStatus").inner_text())

        hold = self.hold(first["client_request_id"], phase="fading", outcome=None)
        self.set_transport(active=hold)
        self.expect_status(page, "Fading playing decks")
        self.assertTrue(page.locator("#startNextBtn").is_disabled())
        hold.update(phase="holding", outcome="completed")
        self.set_transport(live=None, active=hold)
        self.expect_status(page, "Completed — Manual hold")
        for selector, action in (("#startNextBtn", "fade_to_stop_start_next"),
                                 ("#manualModeBtn", "fade_to_stop_auto"), ("#keepManualBtn", "fade_to_stop_manual")):
            with self.subTest(action=action):
                body = self.press(page, selector)
                self.assertEqual(body["action"], action)
                self.assertEqual(body["interruption_id"], hold["request_id"])
                self.assertEqual(body["expected"], {"live_decks": []})
                result = {"request_id": self.request_id, "action": action, "outcome": "completed"}
                self.set_transport(recent=[result], live="A")
                if action == "fade_to_stop_start_next":
                    self.state["fade_to_stop"]["recent"] = []
                    self.state["start_next"]["recent"] = [{"request_id": self.request_id, "outcome": "completed"}]
                self.repoll(page, "() => fadeStopUi.pending === null")
                self.expect_status(page, {
                    "fade_to_stop_start_next": "Next item started", "fade_to_stop_auto": "Hold released",
                    "fade_to_stop_manual": "remaining in Manual",
                }[action])
                hold = self.hold(request_id="f" * 32)
                self.set_transport(active=hold, live=None)
                self.repoll(page, "() => !document.querySelector('#startNextBtn').disabled")
        self.assertEqual(len(self.posts), 4)

    def test_observer_replacement_stale_and_background_navigation_protection(self):
        owner = self.owning_page()
        press = self.press(owner)
        hold = self.hold(press["client_request_id"], remote=True)
        self.set_transport(remote=True, active=hold)
        self.expect_status(owner, "Completed — Manual hold")
        observer = self.open_console(self.host, "/remote-dj/")
        for selector in ("#fadeToStopBtn", "#startNextBtn", "#manualModeBtn"):
            self.assertTrue(observer.locator(selector).is_disabled())
        self.assertFalse(observer.locator("#keepManualBtn").is_visible())
        observer.evaluate("() => { startNext(); toggleManualMode(); sendFadeStop('fade_to_stop'); }")
        self.assertEqual(len(self.posts), 1)
        owner.bring_to_front()
        owner.evaluate("""() => {
          const link = document.createElement('a');
          link.id = 'fixtureNav';
          link.href = '/schedule/';
          link.textContent = 'Fixture navigation';
          document.body.prepend(link);
        }""")
        owner.locator("#fixtureNav").click()
        self.assertTrue(owner.locator("#rdjLinkDialog").is_visible())
        owner.locator("#rdjLinkDialog").get_by_text("Stay on this page").click()
        self.assertTrue(owner.url.endswith("/remote-dj/"))
        owner.evaluate("""() => {
          Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
          document.dispatchEvent(new Event('visibilitychange'));
        }""")
        observer.bring_to_front()
        self.status_fails = True
        owner.evaluate("() => { statusInFlightSeq = 0; poll(); }")
        owner.wait_for_function("() => !latestStatusOk && document.querySelector('#manualModeBtn').disabled")
        owner.evaluate("() => { toggleManualMode(); startNext(); }")
        self.assertEqual(len(self.posts), 1)
        self.status_fails = False
        self.engine_instance = "engine-run-2"
        self.set_transport(remote=True, active=self.hold(remote=True, request_id="f" * 32))
        self.state["remote_dj_owner"]["browser_key"] = self.browser_key("replacement-attempt")
        owner.bring_to_front()
        self.repoll(owner, "() => candidateRevision?.instance === 'engine-run-2'")
        self.repoll(owner, "() => acceptedRevision?.instance === 'engine-run-2'")
        self.assertTrue(owner.locator("#manualModeBtn").is_disabled())
        self.assertEqual(len(self.posts), 1)

    def test_engine_refusal_and_unconfirmed_result_remain_distinct(self):
        page = self.open_console(self.superuser)
        self.press(page)
        refused = {"action": STOP, "request_id": self.request_id, "outcome": "refused", "reason": "target_changed"}
        self.set_transport(recent=[refused])
        self.expect_status(page, "refused: the decks changed")
        self.press(page)
        outcome = {"action": STOP, "request_id": self.request_id, "outcome": "unconfirmed", "reason": "fade_deadline"}
        self.set_transport(recent=[outcome], active=self.hold(outcome="unconfirmed"))
        self.expect_status(page, "Fade outcome unconfirmed")
        self.assertTrue(page.locator("#fadeToStopBtn").is_disabled())

    def test_actual_admin_sliders_persistence_and_server_validation(self):
        from active_messages.services import CONTROL
        from authz.models import Capability

        # TransactionTestCase flushes migration seeds between browsers. The
        # real Admin sidebar consults Active Messages' seeded capability.
        Capability.objects.get_or_create(slug=CONTROL, defaults={"label": CONTROL})
        config = PlayoutTransportConfig.load()
        config.start_next_fade_ms = 3000
        config.save()
        client = Client()
        client.force_login(self.superuser)
        context = self.browser.new_context(viewport={"width": 1220, "height": 850}, color_scheme="light")
        self.addCleanup(context.close)
        context.add_cookies([{"name": "sessionid", "value": client.cookies["sessionid"].value, "url": self.live_server_url}])
        page = context.new_page()
        page.set_default_timeout(8_000)
        response = page.goto(self.live_server_url + ADMIN)
        self.assertEqual(urlparse(page.url).path, ADMIN, (response.status, page.title(), page.url))
        self.assertEqual(response.status, 200, (page.title(), page.locator("body").inner_text()[:300]))
        enabled = page.get_by_label("Enable Fade to Stop silence recovery")
        timeout = page.get_by_role("slider", name="Continuous silence timeout")
        threshold = page.get_by_role("slider", name="Silence threshold")
        required = page.locator("#id_recover_owning_session")
        self.assertIn("Recover Auto after owning Remote DJ session terminates",
                      page.locator("label[for=id_recover_owning_session]").inner_text())
        self.assertTrue(required.is_checked() and required.is_disabled())
        self.assertEqual(page.get_by_label("Start Next / Fade to Stop duration (ms)").input_value(), "3000")
        timeout.press("ArrowRight")
        threshold.press("ArrowLeft")
        self.assertEqual(page.locator("output").all_text_contents(), ["35 s", "-56 dBFS"])
        self.shot(page, "admin-enabled")
        enabled.uncheck()
        self.assertFalse(timeout.is_visible() or threshold.is_visible())
        self.shot(page, "admin-disabled")
        page.get_by_role("button", name="Save", exact=True).click()
        page.goto(self.live_server_url + ADMIN)
        self.assertFalse(enabled.is_checked())
        enabled.check()
        self.assertEqual((timeout.input_value(), threshold.input_value()), ("35", "-56"))
        page.evaluate("""() => document.querySelector('form#playouttransportconfig_form').addEventListener('formdata', event => {
          event.formData.set('fade_stop_silence_timeout_s', '7');
          event.formData.set('fade_stop_silence_threshold_dbfs', '-71');
        })""")
        page.get_by_role("button", name="Save", exact=True).click()
        page.locator(".field-fade_stop_silence_timeout_s .errorlist").wait_for()
        self.assertTrue(page.locator(".field-fade_stop_silence_threshold_dbfs .errorlist").is_visible())
        self.assertEqual(PlayoutTransportConfig.load().fade_stop_silence_timeout_s, 35)
        self.assertFalse(PlayoutTransportConfig.load().fade_stop_silence_enabled)


for _name in dir(_StartNextBrowserBase):
    if _name.startswith("test_"):
        setattr(_FadeToStopBrowserBase, _name, None)


@unittest.skipIf(sync_playwright is None, "Playwright not available")
@override_settings(SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False)
class FadeToStopChromiumTests(_FadeToStopBrowserBase, StaticLiveServerTestCase):
    BROWSER = "chromium"


@unittest.skipIf(sync_playwright is None, "Playwright not available")
@override_settings(SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False)
class FadeToStopFirefoxTests(_FadeToStopBrowserBase, StaticLiveServerTestCase):
    BROWSER = "firefox"
