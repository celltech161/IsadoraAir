"""2.1-B Release D (D5): Recording History per file -- preview, Library add, Open in Library, Delete.

Every recording here is disposable: a temporary Library root and waveform
folder, FLAC fixtures written by ffmpeg, and rows created by the test. The
deletion authority's after-commit cleanup has to really run, so these are
TransactionTestCases (run only through the guarded test runner).
"""
import hashlib
import json
import subprocess
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import DatabaseError
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from aircheck.manual.finalize import stat_key
from aircheck.models import (ManualAircheckConfig, ManualRecording, ManualRecordingLeg, RecordingCoverage,
                             RecordingOccurrence)
from aircheck.scheduling.resolve import occurrence_id
from authz.models import Capability, GroupRole, Role, RoleCapability
from library.models import Category, CategoryKind, GroupAccess, Rotation, RotationSlot, Track

User = get_user_model()
PREFIXES = "/recording/\n/api/recording/\n/api/aircheck/\n/track/"
CAPABILITIES = ("aircheck.control", "library.manage_tracks", "schedule.edit")


def flac(path, seconds=1, frequency=440):
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=frequency={frequency}:duration={seconds}", "-ac", "1", "-ar", "8000", str(path)], check=True)


@override_settings(SECURE_SSL_REDIRECT=False)
class FileFixture(TransactionTestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="rec-files-")))
        self.library_root, waves = base / "music", base / "waves"
        self.folder = self.library_root / "AIR"
        self.elsewhere = base / "elsewhere"
        for directory in (self.folder, waves, self.elsewhere):
            directory.mkdir(parents=True)
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.library_root), WAVEFORMS_DIR=str(waves)))
        # The Library's 60 s freshness grace would keep a just-written fixture; tests that need it restore it.
        self.enterContext(patch("library.services.track_deletion.SOURCE_FRESHNESS_GRACE_SECONDS", 0))
        # Deleting a Track needs a fresh observation of the playout engine (corrections D5.1): an idle one here.
        self.engine_path = base / "engine_state.json"
        self.enterContext(patch("webrequests.services.ENGINE_STATE_PATH", self.engine_path))
        self.engine_state()
        kind = CategoryKind.objects.create(code="ARCHIVE", name="Archive")
        self.category = Category.objects.create(code="AIR", name="Aircheck", kind=kind)
        for slug in CAPABILITIES:
            Capability.objects.get_or_create(slug=slug, defaults={"label": slug})
        ManualAircheckConfig.objects.bulk_create([ManualAircheckConfig(pk=1, enabled=True)])
        self.operator = self.member("rf_operator", "aircheck.control", "library.manage_tracks")
        self.aircheck_only = self.member("rf_aircheck", "aircheck.control")
        self.library_only = self.member("rf_library", "library.manage_tracks")
        self.unreachable = self.member("rf_unreachable", "aircheck.control", "library.manage_tracks",
                                       prefixes="/recording/\n/track/")
        self.nobody = self.member("rf_nobody")

    def engine_state(self, **fields):
        state = {"timestamp": time.time(), "decks": {"A": None, "B": None}, "queue": [], "log_id": None}
        state.update(fields)
        self.engine_path.write_text(json.dumps(state))

    def member(self, name, *capabilities, prefixes=PREFIXES):
        user = User.objects.create_user(name)
        group = Group.objects.create(name=f"{name} group")
        GroupAccess.objects.create(group=group, allowed_prefixes=prefixes, allowed_exact="/")
        role = Role.objects.create(name=f"{name} role")
        for slug in capabilities:
            RoleCapability.objects.create(role=role, capability=Capability.objects.get(slug=slug))
        GroupRole.objects.create(group=group, role=role)
        user.groups.add(group)
        return user

    # ------------------------------------------------------------ fixtures
    def occurrence(self, label="Morning Show", minutes_ago=90):
        start = timezone.now() - timedelta(minutes=minutes_ago)
        key = f"run|rotation:1|{start.isoformat()}|{uuid4().hex[:6]}"
        return RecordingOccurrence.objects.create(
            id=occurrence_id(key), key=key, mode="program", content_kind="rotation", content_id=1, label=label,
            nominal_start=start, nominal_end=start + timedelta(minutes=60), state="completed",
            actual_start=start, actual_end=start + timedelta(minutes=60),
            outcome={"captured": {"covered_seconds": 3600, "wanted_seconds": 3600, "gaps": []}})

    def recording(self, *occurrences, folder=None, open_=False):
        root = ManualRecording.objects.create(
            id=uuid4(), open=open_, state="active" if open_ else "completed", requested_at=timezone.now(),
            applied={"destination": {"path": str(folder or self.folder)}, "library_category_id": self.category.pk},
            authority="scheduler:x", name="rec", current_leg_id=uuid4(), owner=uuid4())
        for index, occurrence in enumerate(occurrences):
            RecordingCoverage.objects.create(occurrence=occurrence, recording=root,
                                             role="opened" if index == 0 else "joined",
                                             begun_at=timezone.now() + timedelta(seconds=index))
        return root

    def leg(self, root, name, *, ordinal=0, recovered=False, library_state="disabled", folder=None, seconds=1):
        path = Path(folder or self.folder) / name
        flac(path, seconds)
        info = path.stat()
        return ManualRecordingLeg.objects.create(
            id=uuid4(), recording=root, ordinal=ordinal, started_at=timezone.now() + timedelta(seconds=ordinal),
            owner=root.owner, manifest={}, state="published", recovered=recovered, library_state=library_state,
            publication={"name": name, "inode": info.st_ino, "bytes": info.st_size, "duration_seconds": seconds,
                         "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "cleanup_complete": True,
                         "file_witness": list(stat_key(info))})

    def register(self, leg):
        from library.management.commands.sync_track_file import sync_track_file

        track, _ = sync_track_file(str(self.folder / leg.publication["name"]), ready2air=False, immutable_path=True,
                                   metadata={"artist": "Morning Show", "title": "Morning Show - 2027-01-11"})
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(library_state="registered", library_track=track)
        leg.refresh_from_db()
        return track

    def single(self, **leg_fields):
        occurrence = self.occurrence()
        root = self.recording(occurrence)
        return occurrence, root, self.leg(root, "Morning-Show-20270111-0600-a.flac", **leg_fields)

    # ------------------------------------------------------------- requests
    def overview(self, user=None):
        self.client.force_login(user or self.operator)
        response = self.client.get(reverse("aircheck:recording-overview"))
        self.assertEqual(response.status_code, 200)
        return response.json()

    def files(self, user=None):
        found = {}
        for item in self.overview(user)["history"]:
            for file in item["files"]:
                found.setdefault(file["id"], []).append((item["label"], file))
        return found

    def add(self, leg, user=None, **body):
        self.client.force_login(user or self.operator)
        body.setdefault("name", leg.publication["name"])
        return self.client.post(reverse("aircheck:recording-file-library", args=[leg.pk]), body,
                                content_type="application/json")

    def delete(self, leg, user=None, **body):
        self.client.force_login(user or self.operator)
        body.setdefault("name", leg.publication["name"])
        body.setdefault("confirm", "delete")
        body.setdefault("library_track", leg.library_track_id if leg.library_state == "registered" else None)
        return self.client.post(reverse("aircheck:recording-file-delete", args=[leg.pk]), body,
                                content_type="application/json")

    def history_snapshot(self):
        """Everything Recording History says happened: never rewritten by a file action."""
        return ([(o.pk, o.state, o.outcome, o.actual_start, o.actual_end, o.label)
                 for o in RecordingOccurrence.objects.order_by("pk")],
                list(RecordingCoverage.objects.order_by("pk").values_list("occurrence_id", "recording_id", "role")))


class FileListingTests(FileFixture):
    def test_each_published_leg_is_its_own_entry_with_status_and_actions(self):
        occurrence = self.occurrence()
        root = self.recording(occurrence)
        first = self.leg(root, "Morning-Show-a.flac", seconds=2)
        second = self.leg(root, "Morning-Show-b.flac", ordinal=1, recovered=True, library_state="review")
        page = self.client
        page.force_login(self.operator)
        self.assertContains(page.get(reverse("aircheck:recording")), 'data-files-url="/api/recording/file/"')
        files = self.files()
        self.assertEqual(len(files), 2)
        one, two = files[str(first.pk)][0][1], files[str(second.pk)][0][1]
        self.assertEqual((one["continuation"], one["recovered"], one["availability"], one["library"], one["duration_seconds"]),
                         (False, False, "available", "disabled", 2))
        self.assertEqual(one["url"], f"/recording/file/{first.pk}/")
        self.assertEqual(one["actions"], {"add_to_library": True, "delete": True, "review_required": False})
        self.assertEqual((two["continuation"], two["recovered"], two["library"]), (True, True, "review"))
        self.assertEqual(two["actions"], {"add_to_library": True, "delete": True, "review_required": True})
        self.assertIsNone(one["track_url"])

    def test_a_combined_file_is_listed_under_every_program_it_holds(self):
        a, b = self.occurrence("Morning Show"), self.occurrence("Talk Hour", minutes_ago=30)
        leg = self.leg(self.recording(a, b), "Morning-Show.flac")
        entries = self.files()[str(leg.pk)]
        self.assertEqual(sorted(label for label, _ in entries), ["Morning Show", "Talk Hour"])
        self.assertEqual(entries[0][1]["covers"], ["Morning Show", "Talk Hour"])

    def test_registered_file_opens_in_the_library_and_stale_links_are_never_offered(self):
        _, _, leg = self.single()
        track = self.register(leg)
        file = self.files()[str(leg.pk)][0][1]
        self.assertEqual((file["library"], file["library_track"], file["track_url"]),
                         ("registered", track.pk, f"/track/{track.pk}/"))
        self.assertFalse(file["actions"]["add_to_library"])
        Track.objects.filter(pk=track.pk).update(filepath=str(self.folder / "someone-else.flac"))
        file = self.files()[str(leg.pk)][0][1]
        self.assertEqual((file["library"], file["track_url"], file["actions"]["delete"]), ("stale", None, False))
        Track.objects.filter(pk=track.pk).delete()
        file = self.files()[str(leg.pk)][0][1]
        self.assertEqual((file["library"], file["track_url"]), ("removed", None))

    def test_missing_and_replaced_files_are_reported_and_offer_no_actions(self):
        _, _, leg = self.single()
        path = self.folder / leg.publication["name"]
        path.unlink()
        flac(path, 2, 880)                                         # a different file under the same name
        file = self.files()[str(leg.pk)][0][1]
        self.assertEqual((file["availability"], file["url"]), ("replaced", None))
        self.assertEqual(file["actions"], {"add_to_library": False, "delete": False, "review_required": False})
        path.unlink()
        file = self.files()[str(leg.pk)][0][1]
        self.assertEqual((file["availability"], file["url"]), ("missing", None))

    def test_actions_are_not_offered_without_library_permission_or_while_the_recorder_works(self):
        _, root, leg = self.single()
        file = self.files(self.aircheck_only)[str(leg.pk)][0][1]
        self.assertEqual(file["actions"], {"add_to_library": False, "delete": False, "review_required": False})
        self.assertIsNotNone(file["url"])                         # preview and download stay
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(claim=uuid4())
        self.assertFalse(self.files()[str(leg.pk)][0][1]["actions"]["delete"])
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(claim=None)
        ManualRecording.objects.filter(pk=root.pk).update(open=True)
        self.assertFalse(self.files()[str(leg.pk)][0][1]["actions"]["delete"])

    def test_preview_and_download_serve_the_published_file(self):
        _, _, leg = self.single()
        self.client.force_login(self.operator)
        response = self.client.get(reverse("aircheck:recording-file", args=[leg.pk]), {"download": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(b"".join(response.streaming_content), (self.folder / leg.publication["name"]).read_bytes())
        response.close()


class AddToLibraryTests(FileFixture):
    def test_add_queues_registration_through_the_recorders_worker_once(self):
        _, _, leg = self.single()
        before = self.history_snapshot()
        response = self.add(leg)
        self.assertEqual(response.status_code, 200, response.content)
        leg.refresh_from_db()
        self.assertEqual((leg.library_state, leg.attempts, leg.claim), ("pending", 0, None))
        self.assertLessEqual(leg.due, timezone.now())             # the worker claims it on its next tick
        again = self.add(leg)                                     # duplicate / concurrent second request
        self.assertEqual(again.status_code, 409)                  # queued for the worker: refused, unchanged
        self.assertEqual(ManualRecordingLeg.objects.get(pk=leg.pk).due, leg.due)
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(due=None)   # even with no work queued
        self.assertIn("already in progress", self.add(leg).json()["error"])
        self.assertEqual(self.history_snapshot(), before)
        self.assertFalse(Track.objects.exists())                  # never a second registration path

    def test_a_registered_file_is_not_added_again(self):
        _, _, leg = self.single()
        self.register(leg)
        response = self.add(leg)
        self.assertEqual(response.status_code, 409)
        self.assertIn("already in the Library", response.json()["error"])
        self.assertEqual(Track.objects.count(), 1)

    def test_recovered_file_needs_explicit_review(self):
        _, _, leg = self.single(recovered=True, library_state="review")
        response = self.add(leg)
        self.assertEqual(response.status_code, 409)
        self.assertTrue(response.json()["review_required"])
        self.assertEqual(ManualRecordingLeg.objects.get(pk=leg.pk).library_state, "review")
        self.assertEqual(self.add(leg, reviewed="yes").status_code, 409)     # only a literal true counts
        self.assertEqual(self.add(leg, reviewed=True).status_code, 200)
        self.assertEqual(ManualRecordingLeg.objects.get(pk=leg.pk).library_state, "pending")

    def test_failed_registration_can_be_retried(self):
        _, _, leg = self.single(library_state="failed")
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(problem="sync failed", attempts=3)
        self.assertEqual(self.add(leg).status_code, 200)
        leg.refresh_from_db()
        self.assertEqual((leg.library_state, leg.attempts, leg.problem), ("pending", 0, ""))

    def test_files_outside_a_library_category_folder_are_refused(self):
        occurrence = self.occurrence()
        leg = self.leg(self.recording(occurrence, folder=self.elsewhere), "Morning.flac", folder=self.elsewhere)
        self.assertFalse(self.files()[str(leg.pk)][0][1]["actions"]["add_to_library"])
        response = self.add(leg)
        self.assertEqual(response.status_code, 409)
        self.assertIn("not in a Library category folder", response.json()["error"])
        self.assertEqual(ManualRecordingLeg.objects.get(pk=leg.pk).library_state, "disabled")

    def test_stale_page_busy_recorder_and_missing_file_are_refused(self):
        _, root, leg = self.single()
        self.assertEqual(self.add(leg, name="Other.flac").status_code, 409)
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(claim=uuid4())
        self.assertIn("still working", self.add(leg).json()["error"])
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(claim=None)
        (self.folder / leg.publication["name"]).unlink()
        self.assertIn("no longer available", self.add(leg).json()["error"])
        self.assertEqual(ManualRecordingLeg.objects.get(pk=leg.pk).library_state, "disabled")


class DeleteTests(FileFixture):
    def test_unregistered_file_is_deleted_and_history_stays(self):
        occurrence, _, leg = self.single()
        path = self.folder / leg.publication["name"]
        before = self.history_snapshot()
        response = self.delete(leg)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()["file"], response.json()["library_track_deleted"]), ("removed", None))
        self.assertFalse(path.exists())
        self.assertEqual(self.history_snapshot(), before)          # never missed, failed or re-covered
        leg.refresh_from_db()
        self.assertEqual((leg.state, leg.publication["deletion"]["file"], leg.publication["deletion"]["by"]),
                         ("published", "removed", "rf_operator"))
        item = next(i for i in self.overview()["history"] if i["id"] == str(occurrence.pk))
        self.assertEqual(item["display"], "completed")
        file = item["files"][0]
        self.assertEqual((file["availability"], file["url"], file["deleted"]["by"]), ("deleted", None, "rf_operator"))
        self.assertEqual(file["actions"], {"add_to_library": False, "delete": False, "review_required": False})
        again = self.delete(leg)
        self.assertEqual(again.status_code, 409)
        self.assertIn("already deleted", again.json()["error"])
        self.assertEqual(self.add(leg).status_code, 409)

    def test_registered_file_is_deleted_with_its_library_entry(self):
        _, _, leg = self.single()
        track = self.register(leg)
        path = Path(track.filepath)
        response = self.delete(leg)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["library_track_deleted"], track.pk)
        self.assertIn("Library entry deleted", response.json()["message"])
        self.assertFalse(Track.objects.filter(pk=track.pk).exists())
        self.assertFalse(path.exists())
        file = self.files()[str(leg.pk)][0][1]
        self.assertEqual((file["library"], file["availability"], file["track_url"]),
                         ("deleted_with_file", "deleted", None))

    def test_referenced_library_entry_protects_the_file(self):
        _, _, leg = self.single()
        track = self.register(leg)
        RotationSlot.objects.create(rotation=Rotation.objects.create(name="Archive Hour"), track=track)
        response = self.delete(leg)
        self.assertEqual(response.status_code, 409)
        self.assertIn("rotation 'Archive Hour'", response.json()["error"])
        self.assertTrue(Track.objects.filter(pk=track.pk).exists())
        self.assertTrue(Path(track.filepath).exists())
        self.assertNotIn("deletion", ManualRecordingLeg.objects.get(pk=leg.pk).publication)

    def test_confirmation_is_required(self):
        _, _, leg = self.single()
        for confirm in ("", "yes", None):
            with self.subTest(confirm=confirm):
                response = self.delete(leg, confirm=confirm)
                self.assertEqual(response.status_code, 400)
        self.assertTrue((self.folder / leg.publication["name"]).exists())

    def test_stale_library_link_is_refused(self):
        _, _, leg = self.single()
        track = self.register(leg)
        response = self.delete(leg, library_track=None)            # the page did not know about the entry
        self.assertEqual(response.status_code, 409)
        Track.objects.filter(pk=track.pk).update(filepath=str(self.folder / "elsewhere.flac"))
        response = self.delete(leg)
        self.assertEqual(response.status_code, 409)
        self.assertTrue(Track.objects.filter(pk=track.pk).exists())
        self.assertTrue((self.folder / leg.publication["name"]).exists())

    def test_replaced_missing_busy_and_unfinished_files_are_never_deleted(self):
        _, root, leg = self.single()
        path = self.folder / leg.publication["name"]
        path.unlink()
        flac(path, 2, 880)
        replacement = path.read_bytes()
        self.assertIn("different file", self.delete(leg).json()["error"])
        self.assertEqual(path.read_bytes(), replacement)
        path.unlink()
        self.assertEqual(self.delete(leg).status_code, 409)
        _, root, leg = self.single()
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(publication=dict(leg.publication, cleanup_complete=False))
        self.assertIn("finalizing", self.delete(leg).json()["error"])
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(publication=leg.publication, library_state="pending")
        self.assertIn("in progress", self.delete(leg).json()["error"])
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(library_state="disabled", due=timezone.now())
        self.assertIn("still working", self.delete(leg).json()["error"])
        self.assertTrue((self.folder / leg.publication["name"]).exists())

    def test_recently_changed_file_is_kept_by_the_library_safeguard(self):
        with patch("library.services.track_deletion.SOURCE_FRESHNESS_GRACE_SECONDS", 60):
            _, _, leg = self.single()
            response = self.delete(leg)
        self.assertEqual(response.status_code, 409)
        self.assertEqual((response.json()["file"], response.json()["cleanup"]), ("retained", "retained_recent"))
        self.assertIn("within the last minute", response.json()["message"])
        self.assertTrue((self.folder / leg.publication["name"]).exists())
        leg.refresh_from_db()
        self.assertNotIn("deletion", leg.publication)              # still published and available
        self.assertEqual(self.files()[str(leg.pk)][0][1]["availability"], "available")
        self.assertEqual(self.delete(leg).status_code, 200)        # once the grace passes (patched to 0)

    def test_a_file_that_gains_a_library_entry_is_kept(self):
        _, _, leg = self.single()
        path = self.folder / leg.publication["name"]
        # A Track for the path registered by someone else (an import): the page does not know it.
        Track.objects.create(filepath=str(path), filename=path.name, title="Imported",
                             artist=Track._meta.get_field("artist").related_model.objects.create(name="Someone"),
                             category=self.category)
        response = self.delete(leg)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["cleanup"], "retained_live_owner")
        self.assertTrue(path.exists())

    def test_database_failure_changes_nothing(self):
        _, _, leg = self.single()
        with patch("aircheck.scheduling.views._locked_leg", side_effect=DatabaseError("lock timeout")):
            response = self.delete(leg)
        self.assertEqual(response.status_code, 503)
        self.assertTrue(response.json()["uncertain"])
        self.assertTrue((self.folder / leg.publication["name"]).exists())
        self.assertNotIn("deletion", ManualRecordingLeg.objects.get(pk=leg.pk).publication)


class FileAuthorityTests(FileFixture):
    def test_both_capabilities_and_path_access_are_enforced_server_side(self):
        _, _, leg = self.single()
        path = self.folder / leg.publication["name"]
        self.client.logout()
        for action in ("aircheck:recording-file-library", "aircheck:recording-file-delete"):
            url = reverse(action, args=[leg.pk])
            with self.subTest(user="anonymous", action=action):
                response = self.client.post(url, {"name": leg.publication["name"], "confirm": "delete"},
                                            content_type="application/json")
                self.assertIn(response.status_code, (302, 401, 403))
        for user in (self.nobody, self.aircheck_only, self.library_only, self.unreachable):
            with self.subTest(user=user.username):
                self.assertIn(self.add(leg, user).status_code, (302, 403))
                self.assertIn(self.delete(leg, user).status_code, (302, 403))
        leg.refresh_from_db()
        self.assertEqual((leg.library_state, leg.publication.get("deletion")), ("disabled", None))
        self.assertTrue(path.exists())

    def test_get_and_unknown_files_are_refused(self):
        _, _, leg = self.single()
        self.client.force_login(self.operator)
        self.assertEqual(self.client.get(reverse("aircheck:recording-file-delete", args=[leg.pk])).status_code, 405)
        unknown = uuid4()
        self.client.force_login(self.operator)
        response = self.client.post(reverse("aircheck:recording-file-delete", args=[unknown]),
                                    {"name": "x", "confirm": "delete"}, content_type="application/json")
        self.assertEqual(response.status_code, 404)

    def test_csrf_is_enforced(self):
        from django.test import Client

        _, _, leg = self.single()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.operator)
        response = client.post(reverse("aircheck:recording-file-delete", args=[leg.pk]),
                               {"name": leg.publication["name"], "confirm": "delete"}, content_type="application/json")
        self.assertEqual(response.status_code, 403)
        self.assertTrue((self.folder / leg.publication["name"]).exists())


from aircheck.tests.test_scheduled_recording_coordinator import Harness  # noqa: E402


@override_settings(SECURE_SSL_REDIRECT=False)
class EndToEndTests(Harness):
    """A real Follow Program recording, published by the recorder, added and then deleted from Recording History."""

    def test_add_registers_through_the_worker_with_identity_and_delete_removes_both(self):
        for slug in CAPABILITIES:
            Capability.objects.get_or_create(slug=slug, defaults={"label": slug})
        kind = CategoryKind.objects.create(code="ARCHIVE", name="Archive")
        Category.objects.create(code=self.destination_path.name, name="Aircheck", kind=kind)
        a = self.log(6, self.morning)
        self.rule("rotation", rotation=self.morning, library="off")
        self.start_recorder(register=False)
        self.airs(a[0], self.at(30), 30)
        self.until(self.concluded(self.morning))
        self.settle()
        for _ in range(6):
            self.worker.tick()
        leg = ManualRecordingLeg.objects.get()
        self.assertEqual((leg.state, leg.library_state), ("published", "disabled"))
        occurrence = RecordingOccurrence.objects.get(label__startswith="Morning Show")
        history = (occurrence.state, occurrence.outcome, list(RecordingCoverage.objects.values_list("role", flat=True)))
        admin = User.objects.create_superuser("rf_admin", "rf@example.invalid", "x")
        self.client.force_login(admin)
        # Deleting the Track needs a fresh engine observation (corrections D5.1): an idle engine.
        engine = self.destination_path.parent / "engine_state.json"
        engine.write_text(json.dumps({"timestamp": time.time(), "decks": {"A": None, "B": None}, "queue": [],
                                      "log_id": None}))
        with override_settings(LIBRARY_ROOT=str(self.destination_path.parent)), \
                patch("library.services.track_deletion.SOURCE_FRESHNESS_GRACE_SECONDS", 0), \
                patch("webrequests.services.ENGINE_STATE_PATH", engine):
            response = self.client.post(reverse("aircheck:recording-file-library", args=[leg.pk]),
                                        {"name": leg.publication["name"]}, content_type="application/json")
            self.assertEqual(response.status_code, 200, response.content)
            for _ in range(6):
                self.worker.tick()
            leg.refresh_from_db()
            self.assertEqual(leg.library_state, "registered", leg.problem)
            track = Track.objects.get(pk=leg.library_track_id)
            self.assertEqual((track.artist.name, track.title), ("Morning Show", "Morning Show - 2027-01-11"))
            path = Path(track.filepath)
            self.assertTrue(path.exists())
            response = self.client.post(reverse("aircheck:recording-file-delete", args=[leg.pk]),
                                        {"name": leg.publication["name"], "confirm": "delete",
                                         "library_track": track.pk}, content_type="application/json")
            self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(path.exists())
        self.assertFalse(Track.objects.exists())
        occurrence.refresh_from_db()
        self.assertEqual((occurrence.state, occurrence.outcome,
                          list(RecordingCoverage.objects.values_list("role", flat=True))), history)
