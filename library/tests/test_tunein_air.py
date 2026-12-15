"""TuneIn AIR (roadmap 3.17): endpoint policy, no redirects, credential-safe diagnostics. Nothing here
reaches the network: every request is a mock."""
from io import StringIO
from unittest import mock

import requests
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from library.management.commands import push_tunein_nowplaying
from library.management.commands.push_tunein_nowplaying import safe_status
from library.models import CategoryKind, PlayEvent, TuneInConfig
from library.services import tunein_endpoint

GET = "library.management.commands.push_tunein_nowplaying.requests.get"
PARTNER_ID = "CANARYID+/=9"
PARTNER_KEY = "CANARY key&secret/+="
SECRETS = (PARTNER_ID, PARTNER_KEY, "CANARYID%2B%2F%3D9", "CANARY+key%26secret%2F%2B%3D",
           "CANARY%20key%26secret%2F%2B%3D", "partnerKey=", "partnerId=")


class Response:
    def __init__(self, status_code, text=""):
        self.status_code, self.text = status_code, text


class EndpointPolicyTests(TestCase):
    def test_default_row_uses_https_and_is_accepted(self):
        config = TuneInConfig.load()
        self.assertEqual(config.api_url, "https://air.radiotime.com/Playing.ashx")
        self.assertEqual(tunein_endpoint.problem(config.api_url), "")
        self.assertEqual(tunein_endpoint.problem("https://air.radiotime.com:443/Playing.ashx"), "")

    def test_refused_values_never_appear_in_the_reason(self):
        for url in ("", "http://air.radiotime.com/Playing.ashx", "ftp://air.radiotime.com/Playing.ashx",
                    "https://opml.radiotime.com/Playing.ashx", "https://air.radiotime.com.evil.test/Playing.ashx",
                    "https://air.radiotime.com./Playing.ashx", "https://air.radiotime.com:8443/Playing.ashx",
                    "https://air.radiotime.com:notaport/Playing.ashx",
                    "https://CANARYUSER:CANARYPASS@air.radiotime.com/Playing.ashx",
                    "https://air.radiotime.com/Playing.ashx?partnerKey=CANARYPASS",
                    "https://air.radiotime.com/Playing.ashx?", "https://air.radiotime.com/Playing.ashx#x",
                    "https://air.radiotime.com/Other.ashx", "https://air.radiotime.com/Playing.ashx/",
                    "https://air.radiotime.com\\@evil.test/Playing.ashx", "https://air.radiotime.com/Playing.ashx ",
                    "https://[::1/Playing.ashx", "//air.radiotime.com/Playing.ashx", "air.radiotime.com/Playing.ashx"):
            reason = tunein_endpoint.problem(url)
            self.assertTrue(reason, url)
            self.assertNotIn("CANARY", reason)
            config = TuneInConfig.load()
            config.api_url = url
            with self.assertRaises(ValidationError, msg=url):
                config.full_clean()


class PushTests(TestCase):
    def setUp(self):
        CategoryKind.objects.update_or_create(code="music", defaults={"name": "Music", "send_to_tunein_air": True})
        CategoryKind.objects.update_or_create(code="spot", defaults={"name": "Spot", "send_to_tunein_air": True})
        CategoryKind.objects.update_or_create(code="promo", defaults={"name": "Promo", "send_to_tunein_air": False})
        TuneInConfig.objects.update_or_create(pk=1, defaults={
            "station_id": "s1", "partner_id": PARTNER_ID, "partner_key": PARTNER_KEY, "enabled": True})
        self.event = self.play("Music", "Song", "Band", "Record")

    def play(self, kind, title, artist="Band", album=""):
        return PlayEvent.objects.create(started_at=timezone.now(), category_kind=kind, track_title=title,
                                        track_artist=artist, album_title=album)

    def push(self, outcome=None, **options):
        out, err = StringIO(), StringIO()
        side = {"side_effect": outcome} if isinstance(outcome, BaseException) else {
            "return_value": outcome or Response(200)}
        with mock.patch(GET, **side) as get:
            call_command("push_tunein_nowplaying", stdout=out, stderr=err, **options)
        return get, TuneInConfig.load(), out.getvalue() + err.getvalue()

    def assertNoSecrets(self, *texts):
        for text in texts:
            for secret in SECRETS:
                self.assertNotIn(secret, text)

    def test_success_keeps_the_existing_request_and_deduplicates(self):
        get, config, output = self.push()
        (url,), kwargs = get.call_args
        self.assertEqual(url, "https://air.radiotime.com/Playing.ashx")
        self.assertEqual((kwargs["allow_redirects"], kwargs["verify"], kwargs["timeout"]), (False, True, 8.0))
        self.assertEqual(kwargs["params"], {"partnerId": PARTNER_ID, "partnerKey": PARTNER_KEY, "id": "s1",
                                            "title": "Song", "artist": "Band", "album": "Record"})
        self.assertEqual((config.last_push_status, config.last_pushed_play_event_id), ("OK: HTTP 200", self.event.id))
        self.assertEqual(output, "")
        get, _config, _output = self.push()
        get.assert_not_called()

    def test_commercial_flag_and_category_opt_out_are_unchanged(self):
        spot = self.play("Spot", "Ad", "Sponsor")
        get, config, _ = self.push()
        self.assertEqual(get.call_args.kwargs["params"]["commercial"], "true")
        self.assertEqual(config.last_pushed_play_event_id, spot.id)
        self.play("Promo", "Promo")
        get, config, _ = self.push()
        get.assert_not_called()
        self.assertEqual(config.last_pushed_play_event_id, spot.id)

    def test_disabled_and_incomplete_configuration_send_nothing(self):
        TuneInConfig.objects.filter(pk=1).update(enabled=False)
        get, config, output = self.push()
        get.assert_not_called()
        self.assertEqual((config.last_push_status, output), ("", ""))
        TuneInConfig.objects.filter(pk=1).update(enabled=True, partner_key="")
        get, _config, output = self.push()
        get.assert_not_called()
        self.assertIn("incomplete", output)

    def test_an_endpoint_written_without_validation_is_still_refused(self):
        TuneInConfig.objects.filter(pk=1).update(
            api_url="http://CANARYUSER:CANARYPASS@evil.test/Playing.ashx")
        get, config, output = self.push()
        get.assert_not_called()
        self.assertTrue(config.last_push_status.startswith("FAIL: endpoint rejected: "))
        self.assertEqual(safe_status(config.last_push_status), config.last_push_status)
        self.assertIsNone(config.last_pushed_play_event_id)
        self.assertNotIn("CANARY", config.last_push_status + output)

    def test_failures_record_a_class_and_never_the_url_or_body(self):
        leak = f"https://air.radiotime.com/Playing.ashx?partnerId={PARTNER_ID}&partnerKey={PARTNER_KEY} {SECRETS[3]}"
        cases = [
            (requests.exceptions.ConnectTimeout(leak), "FAIL: timed out"),
            (requests.exceptions.ReadTimeout(leak), "FAIL: timed out"),
            (requests.exceptions.SSLError(leak), "FAIL: TLS verification or handshake failed"),
            (requests.exceptions.ConnectionError(leak), "FAIL: connection failed"),
            (requests.exceptions.InvalidURL(leak), "FAIL: request failed"),
            (UnicodeError(leak), "FAIL: request failed"),
            (Response(301, leak), "FAIL: HTTP 301 (redirect not followed)"),
            (Response(302, leak), "FAIL: HTTP 302 (redirect not followed)"),
            (Response(401, leak), "FAIL: HTTP 401 (authentication refused)"),
            (Response(403, leak), "FAIL: HTTP 403 (authentication refused)"),
            (Response(429, leak), "FAIL: HTTP 429 (rate limited)"),
            (Response(404, leak), "FAIL: HTTP 404 (rejected)"),
            (Response(500, leak), "FAIL: HTTP 500 (server error)"),
        ]
        for outcome, expected in cases:
            get, config, output = self.push(outcome)
            self.assertEqual(get.call_count, 1, expected)          # no retry within a run, no HTTP fallback
            self.assertEqual(config.last_push_status, expected)
            self.assertEqual(safe_status(expected), expected)
            self.assertIsNone(config.last_pushed_play_event_id)    # the next timer run tries again
            self.assertNoSecrets(config.last_push_status, output)

    def test_a_status_from_an_earlier_release_is_hidden_in_admin(self):
        old = f"FAIL: HTTP error: Max retries exceeded with url: /Playing.ashx?partnerKey={PARTNER_KEY}"
        TuneInConfig.objects.filter(pk=1).update(last_push_status=old[:200])
        self.client.force_login(get_user_model().objects.create_superuser("admin", password="x"))
        page = self.client.get(reverse("admin:library_tuneinconfig_change", args=[1]), secure=True).content.decode()
        self.assertIn("Hidden: recorded by an earlier version", page)
        self.assertNotIn("Max retries exceeded", page)
        self.assertIn('name="api_url"', page)
        self.assertEqual(TuneInConfig.load().last_push_status, old[:200])       # not rewritten

    def test_admin_refuses_an_insecure_endpoint(self):
        self.client.force_login(get_user_model().objects.create_superuser("admin", password="x"))
        data = {"station_id": "s1", "partner_id": PARTNER_ID, "partner_key": PARTNER_KEY, "enabled": "on",
                "api_url": "http://air.radiotime.com/Playing.ashx"}
        response = self.client.post(reverse("admin:library_tuneinconfig_change", args=[1]), data, secure=True)
        self.assertContains(response, "must start with https://")
        self.assertEqual(TuneInConfig.load().api_url, tunein_endpoint.DEFAULT_URL)


class ClosedDiagnosticTests(TestCase):
    """R2: a stored status is displayed only when it is exactly a text this release writes."""

    HIDDEN = "Hidden: recorded by an earlier version"

    def test_the_independent_counterexample_is_hidden(self):
        fake = "FAIL: endpoint rejected: https://SyntheticCanary.invalid/Secret"
        self.assertTrue(safe_status(fake).startswith(self.HIDDEN))
        from django.contrib.admin import site
        from library.admin import TuneInConfigAdmin
        shown = TuneInConfigAdmin(TuneInConfig, site).shown_push_status(TuneInConfig(last_push_status=fake))
        self.assertNotIn("SyntheticCanary", shown)

    def test_encoded_secret_like_and_free_form_values_are_hidden(self):
        values = (
            "FAIL: request failed (SyntheticCanaryError)",
            "FAIL: request failed (Canary%2Bkey%26secret)",
            "FAIL: endpoint rejected: Q0FOQVJZc2VjcmV0",                     # base64-looking text
            "FAIL: endpoint rejected: the endpoint host must be evil.test on the standard HTTPS port",
            "FAIL: HTTP 503 (SyntheticCanary)",
            "FAIL: HTTP 503 (server error) partnerKey=SYNTHETIC",
            "OK: HTTP 200 ",                                                # a trailing byte is not this release
            "FAIL: HTTP \u0662\u0660\u0660",                                  # Arabic-Indic digits, not ASCII
            "OK: HTTP \uff12\uff10\uff10",                                    # full-width digits
            "FAIL: HTTP 99", "FAIL: HTTP 600", "FAIL: HTTP 0200", "FAIL: HTTP 200 (rejected)",
            "partnerKey=SYNTHETIC", "HTTP 500", "fail: timed out", "FAIL: timed out\n",
        )
        for value in values:
            self.assertTrue(safe_status(value).startswith(self.HIDDEN), repr(value))
            self.assertNotIn("SYNTHETIC", safe_status(value).upper())

    def test_every_text_this_release_writes_is_shown_as_written(self):
        writable = {
            "OK: HTTP 200", "OK: HTTP 204", "FAIL: HTTP 301 (redirect not followed)",
            "FAIL: HTTP 401 (authentication refused)", "FAIL: HTTP 429 (rate limited)",
            "FAIL: HTTP 404 (rejected)", "FAIL: HTTP 503 (server error)", "FAIL: timed out",
            "FAIL: TLS verification or handshake failed", "FAIL: connection failed", "FAIL: request failed",
            "FAIL: unexpected HTTP status",
        } | {f"FAIL: endpoint rejected: {reason}" for reason in tunein_endpoint.REASONS}
        for value in writable:
            self.assertEqual(safe_status(value), value)
        self.assertEqual(safe_status(""), "")
        self.assertEqual(safe_status(None), "")

    def test_every_reason_the_policy_can_give_is_in_the_closed_set(self):
        for url in ("", None, "http://x/y", "https://air.radiotime.com/Playing.ashx?a=b", "https://[::1/Playing.ashx",
                    "ftp://air.radiotime.com/Playing.ashx", "https://u:p@air.radiotime.com/Playing.ashx",
                    "https://evil.test/Playing.ashx", "https://air.radiotime.com/x", "https://a b/c", "https://a\\b/c"):
            self.assertIn(tunein_endpoint.problem(url), tunein_endpoint.REASONS, url)

    def test_an_impossible_status_code_is_one_fixed_text(self):
        for code in (0, 99, 600, 999, -1, True, None, "200"):
            self.assertEqual(push_tunein_nowplaying.describe_status_code(code),
                             (False, push_tunein_nowplaying.UNEXPECTED_STATUS))
        self.assertEqual(push_tunein_nowplaying.describe_status_code(204), (True, "HTTP 204"))


class NullEndpointTests(TestCase):
    """R1: the column is nullable with no database default, and NULL means the secure default."""

    def setUp(self):
        CategoryKind.objects.update_or_create(code="music", defaults={"name": "Music", "send_to_tunein_air": True})
        PlayEvent.objects.create(track_title="Song", track_artist="Artist", category_kind="Music",
                                 started_at=timezone.now())
        TuneInConfig.objects.update_or_create(pk=1, defaults={
            "station_id": "s1", "partner_id": PARTNER_ID, "partner_key": PARTNER_KEY, "enabled": True})

    def old_release_row(self):
        """The INSERT a process that predates the column makes: no api_url in it."""
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM library_tuneinconfig")
            cursor.execute(
                "INSERT INTO library_tuneinconfig (id, station_id, partner_id, partner_key, enabled, "
                "last_pushed_play_event_id, last_pushed_at, last_push_status) "
                "VALUES (1, 's1', %s, %s, true, NULL, NULL, '')", [PARTNER_ID, PARTNER_KEY])

    def push(self, outcome=None):
        with mock.patch(GET, return_value=outcome or Response(200)) as get:
            call_command("push_tunein_nowplaying", stdout=StringIO(), stderr=StringIO())
        return get

    def test_the_column_has_no_database_default_and_allows_null(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT is_nullable, column_default FROM information_schema.columns "
                           "WHERE table_name = 'library_tuneinconfig' AND column_name = 'api_url'")
            self.assertEqual(cursor.fetchone(), ("YES", None))

    def test_an_old_release_insert_works_and_resolves_to_the_secure_default(self):
        self.old_release_row()
        row = TuneInConfig.objects.get(pk=1)
        self.assertIsNone(row.api_url)
        self.assertEqual(row.effective_api_url, tunein_endpoint.DEFAULT_URL)
        get = self.push()
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.args[0], "https://air.radiotime.com/Playing.ashx")
        self.assertIs(get.call_args.kwargs["allow_redirects"], False)
        self.assertIs(get.call_args.kwargs["verify"], True)

    def test_null_cannot_bypass_destination_validation(self):
        """The resolved default goes through the same check as any other value: were it ever not an
        acceptable HTTPS endpoint, nothing would be sent."""
        self.old_release_row()
        for bad in ("http://air.radiotime.com/Playing.ashx", "https://evil.test/Playing.ashx", ""):
            with mock.patch.object(tunein_endpoint, "DEFAULT_URL", bad):
                get = self.push()
            get.assert_not_called()
            self.assertTrue(TuneInConfig.objects.get(pk=1).last_push_status.startswith("FAIL: endpoint rejected: "))

    def test_explicit_invalid_values_fail_closed_and_are_not_defaulted(self):
        for bad in ("", " ", "http://air.radiotime.com/Playing.ashx", "https://evil.test/Playing.ashx",
                    "https://air.radiotime.com/Playing.ashx?x=1", "air.radiotime.com/Playing.ashx", "null", "None"):
            TuneInConfig.objects.filter(pk=1).update(api_url=bad, last_push_status="")
            get = self.push()
            get.assert_not_called()
            row = TuneInConfig.objects.get(pk=1)
            self.assertTrue(row.last_push_status.startswith("FAIL: endpoint rejected: "), repr(bad))
            self.assertEqual(row.api_url, bad)                                  # never rewritten to the default
            self.assertIsNone(row.last_pushed_play_event_id)

    def test_admin_shows_the_effective_default_for_a_null_row_and_refuses_an_empty_field(self):
        self.old_release_row()
        self.client.force_login(get_user_model().objects.create_superuser("admin", password="x"))
        url = reverse("admin:library_tuneinconfig_change", args=[1])
        page = self.client.get(url, secure=True).content.decode()
        self.assertIn('value="https://air.radiotime.com/Playing.ashx"', page)
        data = {"station_id": "s1", "partner_id": PARTNER_ID, "partner_key": PARTNER_KEY, "enabled": "on", "api_url": ""}
        response = self.client.post(url, data, secure=True)
        self.assertContains(response, "This field is required")
        self.assertIsNone(TuneInConfig.objects.get(pk=1).api_url)               # nothing was saved
        data["api_url"] = "https://air.radiotime.com/Playing.ashx"
        self.assertEqual(self.client.post(url, data, secure=True).status_code, 302)
        self.assertEqual(TuneInConfig.objects.get(pk=1).api_url, tunein_endpoint.DEFAULT_URL)
