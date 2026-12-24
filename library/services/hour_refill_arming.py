"""Roadmap 2.27: may the hour-refill runner install, and what decided it.

The one place that combines the policy's three-state ``install_arming`` with
the legacy station flag ``HOUR_REFILL_INSTALL_ARMED``. The engine's runner,
the installer's locked re-check, the status module and Django Admin all ask
here. Arming never overrides the master switch or Observation only.
"""
from __future__ import annotations

from django.conf import settings

ARMING_LEGACY = "legacy"
ARMING_ALLOW = "allow"
ARMING_DISALLOW = "disallow"

SOURCE_ADMIN = "admin"
SOURCE_LEGACY = "legacy_env"
SOURCE_UNKNOWN = "unknown_setting"


def host_armed():
    """The legacy .env flag as THIS process read it when it started."""
    return getattr(settings, "HOUR_REFILL_INSTALL_ARMED", False) is True


def resolve_arming(setting):
    """(armed, source). A value this code does not know is never armed."""
    if setting == ARMING_ALLOW:
        return True, SOURCE_ADMIN
    if setting == ARMING_DISALLOW:
        return False, SOURCE_ADMIN
    if setting == ARMING_LEGACY:
        return host_armed(), SOURCE_LEGACY
    return False, SOURCE_UNKNOWN
