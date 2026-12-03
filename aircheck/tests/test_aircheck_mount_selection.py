"""Filesystem discovery and the Aircheck configuration form's mount selections."""

import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from aircheck.admin_forms import ManualAircheckConfigForm
from aircheck.manual import mounts, storage
from aircheck.manual.configuration import storage_settings
from aircheck.models import ManualAircheckConfig

MOUNTINFO = r"""34 2 252:0 / / rw,relatime shared:1 - ext4 /dev/mapper/vg-root rw
25 34 0:25 / /sys rw - sysfs sysfs rw
26 34 0:26 / /proc rw - proc proc rw
27 34 0:7 / /dev rw - devtmpfs udev rw
28 34 0:28 / /run rw - tmpfs tmpfs rw
40 34 0:40 / /tmp rw - tmpfs tmpfs rw
29 25 0:29 / /sys/firmware/efi/efivars rw - efivarfs efivarfs rw
53 34 259:1 / /srv/isadoraair rw,noatime shared:128 - ext4 /dev/nvme0n1p1 rw
54 34 259:1 /sub /srv/isadoraair-bind rw - ext4 /dev/nvme0n1p1 rw
60 34 8:2 / /boot rw - ext4 /dev/sda2 rw
61 60 8:1 / /boot/efi rw - vfat /dev/sda1 rw
70 34 7:1 / /snap/core/1 ro - squashfs /dev/loop1 ro
80 34 8:17 / /mnt/readonly ro,relatime - ext4 /dev/sdb1 ro
81 34 0:60 / /mnt/nas rw - nfs4 server:/export\040air rw
82 34 8:33 / /mnt/archive\040disk rw - xfs /dev/sdc1 rw
90 34 0:70 / /var/lib/containers/overlay rw - overlay overlay rw
91 34 8:49 / /mnt/ramdisk rw - tmpfs /dev/fake rw
"""
LINKS = {"by-uuid": {"uuid-root": (252, 0), "uuid-media": (259, 1), "uuid-boot": (8, 2)},
         "by-partuuid": {"part-media": (259, 1), "part-archive": (8, 33)}}


def fixture_table(**overrides):
    directory = tempfile.mkdtemp(prefix="mounts-")
    table = Path(directory) / "mountinfo"
    table.write_text(MOUNTINFO)
    devices = {}
    for kind, links in LINKS.items():
        (Path(directory) / kind).mkdir()
        for name, device in links.items():
            path = Path(directory) / kind / name
            path.touch()
            devices[str(path)] = os.makedev(*device)
    options = dict(mountinfo=str(table), disk_root=directory,
                   statvfs=lambda point: SimpleNamespace(f_bavail=100 * 2**18, f_frsize=4096),
                   link_stat=lambda path: SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=devices[path]))
    options.update(overrides)
    return mounts.discover(**options)


class DiscoveryTests(SimpleTestCase):
    def test_lists_only_eligible_persistent_filesystems_with_preferred_identities(self):
        table = fixture_table()
        self.assertEqual({item.mount_point: (item.identity, item.fstype) for item in table.filesystems}, {
            "/": ("UUID=uuid-root", "ext4"),
            "/srv/isadoraair": ("UUID=uuid-media", "ext4"),
            "/mnt/nas": ("server:/export air", "nfs4"),
            "/mnt/archive disk": ("PARTUUID=part-archive", "xfs"),
        })
        media = table.matching("/dev/nvme0n1p1")
        self.assertEqual(media.mount_point, "/srv/isadoraair")
        self.assertEqual(media.aliases, {"UUID=uuid-media", "PARTUUID=part-media", "/dev/nvme0n1p1"})
        self.assertEqual(mounts.label(media), "/srv/isadoraair · ext4 · 100.0 GiB free")

    def test_every_stored_source_alias_satisfies_the_recorder_mount_check(self):
        # The recorder compares a non-UUID identity with the mount source as it decodes it.
        nas = fixture_table().matching("server:/export air")
        self.assertTrue(storage.mount_agrees(nas.identity, "server:/export air", 0))

    def test_holding_uses_the_longest_mount_and_never_looks_past_an_excluded_one(self):
        table = fixture_table()
        holds = lambda path: getattr(table.holding(path), "mount_point", None)
        self.assertEqual(holds("/srv/isadoraair/aircheck/not-yet-created"), "/srv/isadoraair")
        self.assertEqual(holds("/srv/other"), "/")
        for excluded in ("/tmp/aircheck", "/run/x", "/boot/efi/x", "/mnt/readonly/x", "relative", ""):
            with self.subTest(excluded):
                self.assertIsNone(holds(excluded))

    def test_a_bind_mount_of_a_listed_filesystem_still_holds_its_directories(self):
        table = fixture_table()
        media = table.matching("UUID=uuid-media")
        self.assertEqual([item.mount_point for item in table.filesystems if item.identity == media.identity],
                         ["/srv/isadoraair"], "one entry per filesystem")
        for directory in ("/srv/isadoraair-bind/staging", "/srv/isadoraair-bind", "/srv/isadoraair/staging"):
            with self.subTest(directory):
                self.assertEqual(table.holding(directory), media)
        self.assertEqual(table.holding("/srv/other"), table.matching("UUID=uuid-root"))

    def test_unreadable_evidence_is_reported_not_guessed(self):
        def failing(point):
            raise PermissionError("denied")

        table = fixture_table(statvfs=failing)
        self.assertIn("free space unavailable", mounts.label(table.filesystems[0]))
        missing = mounts.discover(mountinfo="/nonexistent/mountinfo")
        self.assertEqual(missing.filesystems, ())
        self.assertIn("could not be listed", missing.problem)
        self.assertEqual(mounts.free_text(3 * 1024 * storage.GiB), "3.0 TiB free")


@override_settings(SECURE_SSL_REDIRECT=False)
class MountFormTests(TestCase):
    def setUp(self):
        self.table = fixture_table()
        patcher = patch.object(mounts, "discover", side_effect=lambda: self.table)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.admin = User.objects.create_superuser("mount_admin", "admin@example.invalid", "fixture")
        self.client.force_login(self.admin)

    def post_data(self, **changes):
        data = {"enabled": "on", "preset": "flac", "pre_roll": 5, "post_roll": 5, "max_duration_minutes": 240,
                "staging_directory": "/srv/isadoraair/stage", "staging_mount": "UUID=uuid-media",
                "destination": "/srv/isadoraair/airchecks", "destination_mount": "", "_save": "Save"}
        data.update(changes)
        return {key: value for key, value in data.items() if value is not None}

    def change_url(self):
        return reverse("admin:aircheck_manualaircheckconfig_change", args=[1])

    def selected(self, form, name):
        return form[name].value()

    def labels(self, form, name):
        return dict(form.fields[name].choices)

    def test_new_configuration_suggests_the_staging_filesystem_and_inherits_destination(self):
        response = self.client.get(reverse("admin:aircheck_manualaircheckconfig_add"))
        form = response.context["adminform"].form
        self.assertEqual(self.selected(form, "staging_mount"), "UUID=uuid-media")
        self.assertIn("holds the staging directory", self.labels(form, "staging_mount")["UUID=uuid-media"])
        self.assertEqual(self.selected(form, "destination_mount"), "")
        self.assertEqual(list(form.fields["destination_mount"].choices)[0], ("", "Same filesystem as staging"))
        self.assertContains(response, '<select name="staging_mount"')
        self.assertContains(response, '<select name="destination_mount"')
        self.assertContains(response, "/mnt/nas · nfs4 · 100.0 GiB free")
        self.assertNotContains(response, "/boot")
        self.assertFalse(ManualAircheckConfig.objects.exists(), "viewing the suggestion stores nothing")

    def test_selections_persist_and_a_blank_destination_keeps_its_meaning(self):
        response = self.client.post(reverse("admin:aircheck_manualaircheckconfig_add"), self.post_data())
        self.assertEqual(response.status_code, 302, getattr(response, "context", None))
        row = ManualAircheckConfig.objects.get()
        self.assertEqual((row.staging_mount, row.destination_mount), ("UUID=uuid-media", ""))
        self.assertEqual(storage_settings(row)[3], "UUID=uuid-media")
        response = self.client.post(self.change_url(), self.post_data(
            destination="/mnt/archive disk/airchecks", destination_mount="PARTUUID=part-archive"))
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertEqual((row.destination_mount, storage_settings(row)[3]),
                         ("PARTUUID=part-archive", "PARTUUID=part-archive"))

    def test_a_directory_under_a_bind_mount_marks_its_filesystem(self):
        ManualAircheckConfig.objects.create(staging_directory="/srv/isadoraair-bind/staging",
                                            destination="/srv/isadoraair-bind/out")
        form = self.client.get(self.change_url()).context["adminform"].form
        for name, role in (("staging_mount", "staging"), ("destination_mount", "destination")):
            self.assertIn(f"holds the {role} directory", self.labels(form, name)["UUID=uuid-media"])
        self.assertEqual(self.selected(form, "staging_mount"), "UUID=uuid-media")

    def test_destination_on_another_filesystem_is_pointed_out_not_selected(self):
        ManualAircheckConfig.objects.create(staging_directory="/srv/isadoraair/stage",
                                            staging_mount="UUID=uuid-media", destination="/mnt/nas/airchecks")
        form = self.client.get(self.change_url()).context["adminform"].form
        self.assertEqual(self.selected(form, "destination_mount"), "")
        self.assertIn("select it rather than", form.fields["destination_mount"].help_text)
        self.assertIn("holds the destination directory",
                      self.labels(form, "destination_mount")["server:/export air"])

    def test_unavailable_configured_mounts_survive_viewing_and_saving(self):
        ManualAircheckConfig.objects.create(enabled=True, staging_directory="/srv/isadoraair/stage",
                                            staging_mount="UUID=detached-disk", destination="/srv/isadoraair/out",
                                            destination_mount="oldserver:/export")
        form = self.client.get(self.change_url()).context["adminform"].form
        for name, value in (("staging_mount", "UUID=detached-disk"), ("destination_mount", "oldserver:/export")):
            self.assertEqual(self.selected(form, name), value)
            self.assertEqual(self.labels(form, name)[value], f"{value} · configured, not currently available")
        # Disabling must stay possible while the configured storage is absent.
        response = self.client.post(self.change_url(), self.post_data(
            enabled=None, staging_mount="UUID=detached-disk", destination_mount="oldserver:/export"))
        self.assertEqual(response.status_code, 302)
        row = ManualAircheckConfig.objects.get()
        self.assertEqual((row.enabled, row.staging_mount, row.destination_mount),
                         (False, "UUID=detached-disk", "oldserver:/export"))

    def test_a_stored_alias_is_kept_exactly_and_not_rewritten_to_the_preferred_identity(self):
        ManualAircheckConfig.objects.create(enabled=True, staging_directory="/srv/isadoraair/stage",
                                            staging_mount="/dev/nvme0n1p1")
        form = self.client.get(self.change_url()).context["adminform"].form
        self.assertEqual(self.selected(form, "staging_mount"), "/dev/nvme0n1p1")
        self.assertEqual(self.labels(form, "staging_mount")["/dev/nvme0n1p1"],
                         "/srv/isadoraair · ext4 · 100.0 GiB free · saved as /dev/nvme0n1p1")
        response = self.client.post(self.change_url(), self.post_data(staging_mount="/dev/nvme0n1p1"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ManualAircheckConfig.objects.get().staging_mount, "/dev/nvme0n1p1")

    def test_a_deliberately_blank_staging_mount_is_not_refilled_on_resubmission(self):
        ManualAircheckConfig.objects.create(staging_directory="/srv/isadoraair/stage")
        form = ManualAircheckConfigForm(data=self.post_data(enabled=None, staging_mount=""),
                                        instance=ManualAircheckConfig.objects.get())
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["staging_mount"], "")

    def test_existing_validation_and_forged_values_still_apply(self):
        url = reverse("admin:aircheck_manualaircheckconfig_add")
        for changes, field in (({"staging_mount": ""}, "staging_mount"),
                               ({"staging_mount": "UUID=never-offered"}, "staging_mount"),
                               ({"destination_mount": "/dev/sda1"}, "destination_mount"),
                               ({"staging_directory": "/tmp/stage"}, "staging_directory"),
                               ({"destination": "relative"}, "destination")):
            with self.subTest(changes):
                response = self.client.post(url, self.post_data(**changes))
                self.assertEqual(response.status_code, 200)
                self.assertIn(field, response.context["adminform"].form.errors)
        self.assertFalse(ManualAircheckConfig.objects.exists())

    def test_a_filesystem_that_disappears_before_saving_is_not_replaced(self):
        url = reverse("admin:aircheck_manualaircheckconfig_add")
        self.table = mounts.Table((), ("/",))
        response = self.client.post(url, self.post_data())
        self.assertIn("staging_mount", response.context["adminform"].form.errors)
        self.assertFalse(ManualAircheckConfig.objects.exists())

    def test_view_only_operator_sees_stored_values(self):
        ManualAircheckConfig.objects.create(staging_mount="UUID=detached-disk")
        viewer = User.objects.create_user("mount_viewer", password="fixture", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_manualaircheckconfig"))
        self.client.force_login(viewer)
        response = self.client.get(self.change_url())
        self.assertContains(response, "UUID=detached-disk")
