"""r0159 O3: authorize_many() returns exactly what authorize() returns.

authorize_many() exists so the Console status poll can evaluate several
capabilities with one read of the shared authorization facts. It must not
change a single decision, so every case here compares it against
authorize() called once per capability with the same arguments.
"""
import datetime as dt
import itertools
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from authz.evaluator import (
    SCHEDULE_POLICY_ENFORCE,
    SCHEDULE_POLICY_IGNORE,
    SCHEDULE_POLICY_STRICT,
    STAFF_ROLE_REQUIRED_CAPABILITIES,
    authorize,
    authorize_many,
)
from authz.models import Capability, GroupRole, Role, RoleCapability, ScheduleAccessConfig, TalentAssignment
from library.models import StationTimeConfig

User = get_user_model()
TZ = ZoneInfo("America/Chicago")
SLUGS = (
    "playout.start_next", "playout.manual_mode", "remote_dj.connect", "studio.mic_ptt",
    "remote_dj.emergency_mute", "remote_dj.force_disconnect",
)
POLICIES = (SCHEDULE_POLICY_ENFORCE, SCHEDULE_POLICY_STRICT, SCHEDULE_POLICY_IGNORE)
# Wednesday 2026-09-30; the assignment below is 18:00-20:00 with 10/15 minute allowances.
INSTANTS = (
    dt.datetime(2026, 9, 30, 17, 49, 59, tzinfo=TZ),  # one second before the window
    dt.datetime(2026, 9, 30, 17, 50, 0, tzinfo=TZ),   # window opens
    dt.datetime(2026, 9, 30, 20, 14, 59, tzinfo=TZ),  # last second
    dt.datetime(2026, 9, 30, 20, 15, 0, tzinfo=TZ),   # window closed (expired)
    dt.datetime(2026, 10, 1, 0, 30, 0, tzinfo=TZ),    # inside the cross-midnight row only
)


class AuthorizeManyEquivalenceTests(TestCase):
    def setUp(self):
        StationTimeConfig.objects.update_or_create(pk=1, defaults={"timezone": "America/Chicago"})
        ScheduleAccessConfig.objects.update_or_create(
            pk=1, defaults={"pre_schedule_allowance_minutes": 10, "post_schedule_allowance_minutes": 15})
        remote_dj = Group.objects.get(name="remote_dj")
        self.host = User.objects.create_user("many_host")
        self.host.groups.add(remote_dj)
        TalentAssignment.objects.create(user=self.host, day_of_week=2, start_time=dt.time(18), end_time=dt.time(20))
        TalentAssignment.objects.create(user=self.host, day_of_week=2, start_time=dt.time(23),
                                        end_time=dt.time(1))  # derived crosses_midnight
        self.inactive_row = User.objects.create_user("many_inactive_row")
        self.inactive_row.groups.add(remote_dj)
        TalentAssignment.objects.create(user=self.inactive_row, day_of_week=2, start_time=dt.time(18),
                                        end_time=dt.time(20), active=False)
        self.unassigned = User.objects.create_user("many_unassigned")
        self.unassigned.groups.add(remote_dj)
        self.nobody = User.objects.create_user("many_no_groups")
        self.disabled = User.objects.create_user("many_disabled", is_active=False)
        self.disabled.groups.add(remote_dj)
        self.staff = User.objects.create_user("many_staff", is_staff=True)
        self.staff_admin = User.objects.create_user("many_staff_admin", is_staff=True)
        admins = Group.objects.create(name="many_station_admin")
        GroupRole.objects.create(group=admins, role=Role.objects.get(name="Station Administrator"))
        self.staff_admin.groups.add(admins)
        self.superuser = User.objects.create_user("many_super", is_staff=True, is_superuser=True)
        # Two groups whose roles overlap, one of them with no GroupRole at all.
        role = Role.objects.create(name="Many Extra Role")
        RoleCapability.objects.create(role=role, capability=Capability.objects.get(slug="studio.mic_ptt"))
        extra = Group.objects.create(name="many_extra")
        GroupRole.objects.create(group=extra, role=role)
        self.two_groups = User.objects.create_user("many_two_groups")
        self.two_groups.groups.add(remote_dj, extra, Group.objects.create(name="many_unbound"))
        TalentAssignment.objects.create(user=self.two_groups, day_of_week=2, start_time=dt.time(18),
                                        end_time=dt.time(20))

    def users(self):
        return (AnonymousUser(), None, self.host, self.inactive_row, self.unassigned, self.nobody,
                self.disabled, self.staff, self.staff_admin, self.superuser, self.two_groups)

    def assert_equivalent(self, label=""):
        for user, policy, now, bypass in itertools.product(self.users(), POLICIES, INSTANTS, (True, False)):
            many = authorize_many(user, SLUGS, now=now, schedule_policy=policy, bypass_cache=bypass)
            self.assertEqual(tuple(many), SLUGS)
            for slug in SLUGS:
                with self.subTest(label=label, user=getattr(user, "username", user), policy=policy,
                                  now=now.isoformat(), bypass=bypass, slug=slug):
                    self.assertEqual(
                        many[slug],
                        authorize(user, slug, now=now, schedule_policy=policy, bypass_cache=bypass),
                    )

    def test_matrix_with_enforcement_off_and_on(self):
        for enabled in (False, True):
            ScheduleAccessConfig.objects.filter(pk=1).update(scheduled_enforcement_enabled=enabled)
            self.assert_equivalent(f"enforcement={enabled}")

    def test_missing_capability_and_explicit_role_changes(self):
        ScheduleAccessConfig.objects.filter(pk=1).update(scheduled_enforcement_enabled=True)
        RoleCapability.objects.filter(role__name="Remote Host", capability__slug="playout.manual_mode").delete()
        self.assert_equivalent("manual_mode revoked")
        GroupRole.objects.filter(group__name="many_station_admin").delete()
        self.assert_equivalent("station_admin unbound")

    def test_unknown_slug_raises_like_authorize(self):
        with self.assertRaises(ValueError):
            authorize(self.host, "no.such_capability")
        with self.assertRaises(ValueError):
            authorize_many(self.host, ["playout.start_next", "no.such_capability"])
        with self.assertRaises(ValueError):
            authorize_many(None, ["no.such_capability"])

    def test_duplicate_slugs_collapse_in_order(self):
        many = authorize_many(self.host, ["studio.mic_ptt", "playout.start_next", "studio.mic_ptt"])
        self.assertEqual(tuple(many), ("studio.mic_ptt", "playout.start_next"))

    def test_staff_role_required_capabilities_stay_role_bound(self):
        self.assertTrue(STAFF_ROLE_REQUIRED_CAPABILITIES & set(SLUGS))
        plain = authorize_many(self.staff, SLUGS, bypass_cache=True)
        self.assertFalse(plain["remote_dj.emergency_mute"])
        self.assertTrue(plain["playout.start_next"])

    def test_nothing_is_retained_between_calls(self):
        ScheduleAccessConfig.objects.filter(pk=1).update(scheduled_enforcement_enabled=True)
        inside = INSTANTS[1]
        self.assertTrue(authorize_many(self.host, SLUGS, now=inside, bypass_cache=True)["remote_dj.connect"])
        RoleCapability.objects.filter(role__name="Remote Host", capability__slug="remote_dj.connect").delete()
        self.assertFalse(authorize_many(self.host, SLUGS, now=inside, bypass_cache=True)["remote_dj.connect"])
        TalentAssignment.objects.filter(user=self.host).update(active=False)
        self.assertEqual(authorize_many(self.host, ["playout.start_next"], now=inside, bypass_cache=True)
                         ["playout.start_next"].code, "inactive_assignment")

    def test_each_fact_is_read_once_per_call(self):
        ScheduleAccessConfig.objects.filter(pk=1).update(scheduled_enforcement_enabled=True)
        authorize(self.host, "remote_dj.connect")  # load the process-wide station timezone cache
        with CaptureQueriesContext(connection) as many:
            authorize_many(self.host, SLUGS, now=INSTANTS[1], bypass_cache=True)
        # Capability rows, the user's granted slugs, ScheduleAccessConfig, TalentAssignments.
        self.assertEqual(len(many), 4, [q["sql"] for q in many])
        with CaptureQueriesContext(connection) as single:
            for slug in SLUGS:
                authorize(self.host, slug, now=INSTANTS[1], bypass_cache=True)
        self.assertGreater(len(single), 4 * len(SLUGS))
