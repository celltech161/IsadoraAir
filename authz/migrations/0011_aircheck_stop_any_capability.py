"""2.1-B Release D corrections (D7): explicit cross-owner Aircheck Stop.

* ``aircheck.stop_any`` -- stop (or cancel) a manual Aircheck recording another
  account opened, a scheduler-owned recording, or a recording carrying
  independently authorized scheduled coverage, under the existing scheduled
  recording confirmation. Without it an account holding ``aircheck.control``
  may stop only the recording it opened itself, and only while that Stop would
  not interrupt scheduled coverage.

Granted to Station Administrator only. Like the Remote DJ emergency controls
it is in STAFF_ROLE_REQUIRED_CAPABILITIES, so ordinary Django staff need an
explicit role binding; superuser remains break-glass. Not schedule-restricted.
No GroupAccess path is added: the existing Aircheck routes still apply, and
the base ``aircheck.control`` grant is still required.

RunPython (data) migration, append-only on top of 0010 in the same shape: at
release time it needs a migration-authorization companion or local approval
(docs/UPDATE_CENTER.md, "Trusted companion migration authorization").
"""
from django.db import migrations


NEW_CAPABILITIES = (
    ("aircheck.stop_any", "Stop any Aircheck recording (station override)", False),
)

ROLE_CAPABILITIES = {
    "Station Administrator": ("aircheck.stop_any",),
}


def forwards(apps, schema_editor):
    Capability = apps.get_model("authz", "Capability")
    Role = apps.get_model("authz", "Role")
    RoleCapability = apps.get_model("authz", "RoleCapability")

    capabilities = {}
    for slug, label, requires_schedule in NEW_CAPABILITIES:
        capability, _ = Capability.objects.update_or_create(
            slug=slug,
            defaults={"label": label, "requires_schedule": requires_schedule},
        )
        capabilities[slug] = capability

    for role_name, slugs in ROLE_CAPABILITIES.items():
        role = Role.objects.filter(name=role_name).first()
        if role is None:
            continue
        for slug in slugs:
            RoleCapability.objects.get_or_create(role=role, capability=capabilities[slug])


def backwards(apps, schema_editor):
    Capability = apps.get_model("authz", "Capability")
    Role = apps.get_model("authz", "Role")
    RoleCapability = apps.get_model("authz", "RoleCapability")

    for role_name, slugs in ROLE_CAPABILITIES.items():
        role = Role.objects.filter(name=role_name).first()
        if role is not None:
            RoleCapability.objects.filter(role=role, capability__slug__in=slugs).delete()
    Capability.objects.filter(slug__in=[slug for slug, _label, _requires_schedule in NEW_CAPABILITIES]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("authz", "0010_remote_dj_admin_capabilities"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
