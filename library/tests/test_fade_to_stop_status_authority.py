"""r0159 O3: the Console status poll's Fade to Stop authority flags.

The flags are advisory: they only decide which controls the Console
enables. The transport API and the engine re-authorize every command.
These tests pin three things:

* the query contract -- one status poll reads each authorization fact at
  most once (StatusAuthorizationQueryContractTests fails on the reviewed
  candidate 7d888cf, where the same lookups repeated up to eight times);
* the flags equal what per-capability authorize() calls decide, across
  the account, role, schedule, revocation and session cases;
* the flags grant nothing: a command is refused whenever fresh
  authorization refuses it, whatever the status poll said.
"""
import datetime as dt
import json
import re
import time
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from authz import evaluator
from authz.evaluator import authorize
from authz.models import RoleCapability, ScheduleAccessConfig, TalentAssignment
from library.models import GroupAccess, StationTimeConfig
from library.services import fade_to_stop_identity as identity, remote_dj_gate_identity as gate

STATUS = "/api/engine/status/"
START_NEXT = "/api/engine/start-next/"
ATTEMPT = "a" * 32
REPLACEMENT = "b" * 32
TZ = ZoneInfo("America/Chicago")
AUTHZ_TABLE = re.compile(r'"(authz_[a-z_]+|auth_group|auth_user_groups)"')


def normalized(sql):
    return re.sub(r"\s+", " ", re.sub(r"\b\d+\b", "?", re.sub(r"'[^']*'", "?", sql)))


def expected_flags(user):
    """The reviewed candidate's own rule, using per-capability authorize()."""
    flags = {}
    for scope, attempt in (("studio", None), ("remote_dj", True)):
        flags[scope] = all(bool(authorize(user, cap, bypass_cache=True)) for cap in identity.capabilities(attempt))
    return flags


@override_settings(SECURE_SSL_REDIRECT=False)
class StatusFixture(TestCase):
    def setUp(self):
        StationTimeConfig.objects.update_or_create(pk=1, defaults={"timezone": "America/Chicago"})
        users = get_user_model()
        remote_dj = Group.objects.get(name="remote_dj")
        self.host = users.objects.create_user("status_host")
        self.host.groups.add(remote_dj)
        self.observer = users.objects.create_user("status_observer")
        self.observer.groups.add(remote_dj)
        self.staff = users.objects.create_user("status_staff", is_staff=True)
        # A read-only Console observer: may read the status feed, holds no capability.
        readers = Group.objects.create(name="status_readers")
        GroupAccess.objects.create(group=readers, allowed_prefixes="/api/engine/status/\n/api/engine/start-next/",
                                   landing_url="/api/engine/status/")
        self.reader = users.objects.create_user("status_reader")
        self.reader.groups.add(readers)
        ScheduleAccessConfig.objects.update_or_create(
            pk=1, defaults={"scheduled_enforcement_enabled": False,
                            "pre_schedule_allowance_minutes": 0, "post_schedule_allowance_minutes": 0})
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "engine_state.json"
        self.enterContext(patch("library.views.ENGINE_STATE_PATH", self.path))
        self.state = {
            "state_revision": {"instance": "engine-1"}, "transport": "PLAYING", "decks": {"A": None, "B": None},
            "fade_to_stop": {"version": 1, "available": True, "active": None, "recent": []},
            "remote_dj_connected": True, "remote_dj_owner": {"attempt_id": ATTEMPT, "user_id": self.host.pk},
        }

    def status(self, user, client=None, *, age=0.0):
        self.path.write_text(json.dumps({**self.state, "timestamp": time.time() - age}))
        client = client or Client()
        client.force_login(user)
        response = client.get(STATUS)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def flags(self, user, client=None):
        return self.status(user, client).get("fade_to_stop_authority")

    def enforce(self):
        ScheduleAccessConfig.objects.filter(pk=1).update(scheduled_enforcement_enabled=True)

    def assign(self, user, **kwargs):
        kwargs.setdefault("day_of_week", 2)
        kwargs.setdefault("start_time", dt.time(18))
        kwargs.setdefault("end_time", dt.time(20))
        return TalentAssignment.objects.create(user=user, **kwargs)

    def at(self, *when):
        """Pin the station clock used for schedule windows (the request clock is untouched)."""
        instant = dt.datetime(*when, tzinfo=TZ)
        real = evaluator._station_local_now
        return patch("authz.evaluator._station_local_now", lambda now=None: real(now or instant))


class StatusAuthorizationQueryContractTests(StatusFixture):
    """Measured as the difference between a poll that computes the flags and
    the same poll without Fade to Stop support (no flags computed), so
    unrelated session, access-map and owner-identity queries cancel out."""

    def authz_queries(self, user, *, with_flags):
        state = dict(self.state)
        if not with_flags:
            state.pop("fade_to_stop")
        self.path.write_text(json.dumps({**state, "timestamp": time.time()}))
        client = Client()
        client.force_login(user)
        client.get(STATUS)  # warm the session and process caches
        with CaptureQueriesContext(connection) as ctx:
            body = client.get(STATUS).json()
        self.assertEqual("fade_to_stop_authority" in body, with_flags)
        return Counter(normalized(q["sql"]) for q in ctx.captured_queries if AUTHZ_TABLE.search(q["sql"]))

    def flag_queries(self, user):
        return self.authz_queries(user, with_flags=True) - self.authz_queries(user, with_flags=False)

    def scheduled(self):
        self.enforce()
        self.assign(self.host, day_of_week=dt.datetime.now(TZ).weekday(), start_time=dt.time(0),
                    end_time=dt.time(23, 59, 59))

    def test_flags_read_each_authorization_fact_once(self):
        self.scheduled()
        for user in (self.host, self.staff, self.reader):
            repeated = {sql: n for sql, n in self.flag_queries(user).items() if n > 1}
            with self.subTest(user=user.username):
                self.assertEqual(repeated, {}, "the flags repeat an authorization lookup within one poll")

    def test_flag_lookups_stay_bounded(self):
        self.scheduled()
        self.assertTrue(self.flags(self.host)["remote_dj"])
        # At most: Capability rows, granted slugs, ScheduleAccessConfig, TalentAssignments.
        self.assertLessEqual(sum(self.flag_queries(self.host).values()), 4)
        # Staff needs only the Capability rows (studio.mic_ptt and the playout
        # capabilities use the staff compatibility bypass).
        self.assertLessEqual(sum(self.flag_queries(self.staff).values()), 1)
        self.assertLessEqual(sum(self.flag_queries(self.reader).values()), 2)


class StatusAuthorityEquivalenceTests(StatusFixture):
    def assert_flags(self, user, expected, client=None):
        flags = self.flags(user, client)
        self.assertEqual(flags, expected)
        self.assertEqual(flags, expected_flags(user))

    def test_accounts_with_enforcement_off(self):
        self.assert_flags(self.staff, {"studio": True, "remote_dj": True})
        self.assert_flags(self.host, {"studio": False, "remote_dj": True})
        self.assert_flags(self.observer, {"studio": False, "remote_dj": True})
        self.assert_flags(self.reader, {"studio": False, "remote_dj": False})

    def test_missing_capability(self):
        RoleCapability.objects.filter(role__name="Remote Host", capability__slug="playout.start_next").delete()
        self.assert_flags(self.host, {"studio": False, "remote_dj": False})
        self.assert_flags(self.staff, {"studio": True, "remote_dj": True})

    def test_schedule_active_expired_inactive_and_boundary(self):
        self.enforce()
        self.assign(self.host)  # Wednesday 18:00-20:00, no allowances
        self.assign(self.observer, active=False)
        with self.at(2026, 9, 30, 19, 0):
            self.assert_flags(self.host, {"studio": False, "remote_dj": True})
            self.assert_flags(self.observer, {"studio": False, "remote_dj": False})
            self.assert_flags(self.staff, {"studio": True, "remote_dj": True})
        client = Client()
        with self.at(2026, 9, 30, 19, 59, 59):
            self.assert_flags(self.host, {"studio": False, "remote_dj": True}, client)
        with self.at(2026, 9, 30, 20, 0, 0):  # crosses the boundary in the same open Console
            self.assert_flags(self.host, {"studio": False, "remote_dj": False}, client)
        with self.at(2026, 10, 1, 19, 0):  # next day: expired
            self.assert_flags(self.host, {"studio": False, "remote_dj": False})
        TalentAssignment.objects.filter(user=self.host).delete()
        with self.at(2026, 9, 30, 19, 0):
            self.assert_flags(self.host, {"studio": False, "remote_dj": False})

    def test_revocation_reaches_both_open_tabs_on_the_next_poll(self):
        first, second = Client(), Client()
        self.assertEqual(self.flags(self.host, first), {"studio": False, "remote_dj": True})
        self.assertEqual(self.flags(self.host, second), {"studio": False, "remote_dj": True})
        RoleCapability.objects.filter(role__name="Remote Host", capability__slug="playout.manual_mode").delete()
        self.assertEqual(self.flags(self.host, first), {"studio": False, "remote_dj": False})
        self.assertEqual(self.flags(self.host, second), {"studio": False, "remote_dj": False})
        # Losing the group entirely closes the status feed itself.
        self.host.groups.clear()
        first.force_login(self.host)
        self.assertEqual(first.get(STATUS).status_code, 403)

    def test_owner_observer_and_replacement_session(self):
        owner = self.status(self.host)
        observer = self.status(self.observer)
        self.assertEqual(owner["fade_to_stop_authority"], observer["fade_to_stop_authority"])
        # The same capability flags; only the owner's own view says it owns the session.
        self.assertEqual({**owner["remote_dj_owner"], "is_current_user": None},
                         {**observer["remote_dj_owner"], "is_current_user": None})
        self.assertEqual((owner["remote_dj_owner"]["is_current_user"], observer["remote_dj_owner"]["is_current_user"]),
                         (True, False))
        self.assertNotIn("user_id", json.dumps(owner["remote_dj_owner"] or {}))
        self.assertNotIn(ATTEMPT, json.dumps(owner))
        self.state["remote_dj_owner"] = {"attempt_id": REPLACEMENT, "user_id": self.host.pk}
        replaced = self.status(self.host)
        self.assertEqual(replaced["fade_to_stop_authority"], owner["fade_to_stop_authority"])
        self.assertNotEqual(replaced["remote_dj_owner"], owner["remote_dj_owner"])

    def test_stale_or_unsupported_engine_state_grants_nothing(self):
        stale = self.status(self.host, age=30)
        self.assertNotIn("fade_to_stop_authority", stale)
        self.assertEqual((stale["fade_to_stop"]["available"], stale["remote_dj_owner"]), (False, None))
        del self.state["fade_to_stop"]
        old_engine = self.status(self.staff)
        self.assertNotIn("fade_to_stop_authority", old_engine)
        self.assertFalse(old_engine["fade_to_stop"]["available"])
        self.path.unlink()
        client = Client()
        client.force_login(self.staff)
        self.assertNotIn("fade_to_stop_authority", client.get(STATUS).json())


class StatusFlagsGrantNothingTests(StatusFixture):
    def setUp(self):
        super().setUp()
        self.enqueue = self.enterContext(patch("library.views.enqueue_engine_command"))

    def post(self, user, client=None, *, remote=True, attempt=ATTEMPT):
        self.path.write_text(json.dumps({**self.state, "timestamp": time.time()}))
        body = {"action": identity.STOP, "client_request_id": "operator-press-0001", "engine_instance": "engine-1",
                "expected": {"live_decks": [{"slot": "A", "log_item_id": 19, "generation": 2}]}}
        if remote:
            body.update(attempt_id=attempt, control_key=gate.control_key_for(user.pk, attempt))
        client = client or Client()
        client.force_login(user)
        with patch("library.views._read_fresh_engine_state", return_value=dict(self.state)):
            return client.post(START_NEXT, body, content_type="application/json")

    def test_revoked_after_status_cannot_execute(self):
        client = Client()
        self.assertTrue(self.flags(self.host, client)["remote_dj"])
        RoleCapability.objects.filter(role__name="Remote Host", capability__slug="playout.manual_mode").delete()
        self.assertEqual(self.post(self.host, client).status_code, 403)
        self.enqueue.assert_not_called()

    def test_schedule_expiry_after_status_cannot_execute(self):
        self.enforce()
        self.assign(self.host)
        client = Client()
        with self.at(2026, 9, 30, 19, 59, 59):
            self.assertTrue(self.flags(self.host, client)["remote_dj"])
            admitted = self.post(self.host, client)
            self.assertEqual(admitted.status_code, 202, admitted.content)
        self.enqueue.reset_mock()
        with self.at(2026, 9, 30, 20, 0, 0):
            self.assertEqual(self.post(self.host, client).status_code, 403)
        self.enqueue.assert_not_called()

    def test_forged_status_flags_do_not_admit_a_command(self):
        allow_all = lambda user, slugs, **kwargs: {s: evaluator._allowed("forged") for s in slugs}  # noqa: E731
        with patch("authz.evaluator.authorize_many", allow_all):
            self.assertEqual(self.flags(self.reader), {"studio": True, "remote_dj": True})
            self.assertEqual(self.post(self.reader, remote=False).status_code, 403)
            self.assertEqual(self.post(self.reader).status_code, 403)
        self.enqueue.assert_not_called()

    def test_observer_and_replaced_session_cannot_execute(self):
        observer = self.post(self.observer)
        self.assertEqual((observer.status_code, observer.json().get("reason")), (409, "not_current_session"),
                         observer.content)
        self.state["remote_dj_owner"] = {"attempt_id": REPLACEMENT, "user_id": self.host.pk}
        replaced = self.post(self.host)
        self.assertEqual((replaced.status_code, replaced.json().get("reason")), (409, "not_current_session"),
                         replaced.content)
        self.enqueue.assert_not_called()
