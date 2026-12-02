"""Roadmap 2.5D Aircheck start/stop authorization (the independent recorder command
endpoint since 2.1-A retired the Legacy Aircheck start/stop endpoints)."""
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse

from aircheck.manual import protocol
from authz.models import Capability, GroupRole, Role, RoleCapability
from library.models import GroupAccess


User = get_user_model()


@override_settings(SECURE_SSL_REDIRECT=False)
class AircheckControlAuthorizationTests(TestCase):
    def setUp(self):
        reach_group = Group.objects.create(name="Aircheck Reachability Only")
        GroupAccess.objects.create(group=reach_group, allowed_prefixes="/api/aircheck/")
        self.reachable = User.objects.create_user("aircheck_reachable", password="pw")
        self.reachable.groups.add(reach_group)

        capable_group = Group.objects.create(name="Aircheck Control Operators")
        GroupAccess.objects.create(group=capable_group, allowed_prefixes="/api/aircheck/")
        capable_role = Role.objects.create(name="Aircheck Control Operator")
        RoleCapability.objects.create(
            role=capable_role,
            capability=Capability.objects.get(slug="aircheck.control"),
        )
        GroupRole.objects.create(group=capable_group, role=capable_role)
        self.capable = User.objects.create_user("aircheck_capable", password="pw")
        self.capable.groups.add(capable_group)

        self.staff = User.objects.create_user("aircheck_staff", password="pw", is_staff=True)
        self.superuser = User.objects.create_superuser(
            "aircheck_superuser", "aircheck_superuser@example.invalid", "pw"
        )

    def _post(self):
        return self.client.post(
            reverse("aircheck:manual-command"),
            {"action": "start", "command_id": str(uuid4())},
            content_type="application/json",
        )

    def test_unauthenticated_control_is_rejected(self):
        with patch("aircheck.manual.protocol.request") as service:
            response = self._post()
        self.assertIn(response.status_code, (302, 401, 403))
        service.assert_not_called()

    def test_reachability_without_capability_does_not_grant_control(self):
        self.client.force_login(self.reachable)
        with patch("aircheck.manual.protocol.request") as service:
            response = self._post()
        self.assertEqual(response.status_code, 403)
        service.assert_not_called()

    def test_capable_user_crosses_the_control_boundary(self):
        self.client.force_login(self.capable)
        with patch("aircheck.manual.protocol.request", side_effect=lambda message, **_: {
                "command_id": protocol.authenticate(message)["command_id"], "accepted": True}) as service:
            response = self._post()
        self.assertEqual(response.status_code, 200)
        service.assert_called_once()

    def test_staff_and_superuser_compatibility_is_retained(self):
        for user in (self.staff, self.superuser):
            self.client.force_login(user)
            with self.subTest(user=user.username), patch(
                "aircheck.manual.protocol.request",
                side_effect=lambda message, **_: {
                    "command_id": protocol.authenticate(message)["command_id"], "accepted": True},
            ) as service:
                response = self._post()
                self.assertEqual(response.status_code, 200)
                service.assert_called_once()
            self.client.logout()

    def test_manual_status_read_requires_the_aircheck_capability(self):
        # The legacy status read was capability-free; with it retired, the only status endpoint
        # is the independent recorder's, which has always required aircheck.control.
        self.client.force_login(self.reachable)
        self.assertEqual(self.client.get(reverse("aircheck:manual-status")).status_code, 403)
        self.client.force_login(self.capable)
        response = self.client.get(reverse("aircheck:manual-status"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "disabled")

    def test_retired_legacy_endpoints_are_gone_for_every_role(self):
        for user in (self.reachable, self.capable, self.staff, self.superuser):
            self.client.force_login(user)
            for suffix in ("status", "start", "stop"):
                for method in ("get", "post"):
                    with self.subTest(user=user.username, suffix=suffix, method=method):
                        response = getattr(self.client, method)(f"/api/aircheck/{suffix}/")
                        self.assertEqual(response.status_code, 404)
            self.client.logout()
