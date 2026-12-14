"""Roadmap 3.11: the persistent whole-file Track hash and the legacy duplicate workflow are retired."""
import json

from django.contrib import admin
from django.core.management import call_command, get_commands
from django.core.management.base import CommandError
from django.urls import reverse

from library.models import DuplicateCandidate, Track
from library.tests.test_library_reconciliation_b import _Recon

RETIRED_COMMANDS = ("find_duplicate_tracks", "apply_duplicate_resolutions")


class RetiredDuplicateManagementTests(_Recon):
    def pair(self):
        a = self.track("ROCK/a.flac", data=b"same bytes" * 100, title="Same Song")
        b = self.track("POP/b.flac", data=b"same bytes" * 100, title="Same Song", category=self.pop)
        return a, b

    def test_the_retired_commands_do_not_exist_and_change_nothing(self):
        a, b = self.pair()
        DuplicateCandidate.objects.create(track_a=a, track_b=b, confidence="exact", resolution="keep_a")
        for name in RETIRED_COMMANDS:
            self.assertNotIn(name, get_commands())
            for args in ((), ("--apply",)):
                with self.assertRaisesMessage(CommandError, "Unknown command"):
                    call_command(name, *args)
        self.assertEqual(set(Track.objects.values_list("pk", flat=True)), {a.pk, b.pk})
        self.assertEqual(DuplicateCandidate.objects.get().resolution, "keep_a")

    def test_duplicate_candidates_have_no_admin_page(self):
        self.assertNotIn(DuplicateCandidate, admin.site._registry)
        for path in ("/admin/library/duplicatecandidate/", "/admin/library/duplicatecandidate/add/"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_scan_and_findings_carry_no_persistent_hash(self):
        a, b = self.pair()
        self.assertNotIn("file_hash", [f.name for f in Track._meta.get_fields()])
        report = self.scan()
        duplicates = self.of(report, "duplicate")
        self.assertIn(("exact", [a.pk, b.pk]), [(g["confidence"], g["members"]) for g in duplicates])
        self.assertNotIn('"file_hash"', json.dumps(report))
        response = self.client.get(reverse("library:api-reconciliation-findings"), {"type": "duplicate"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("file_hash", response.content.decode())

    def test_track_detail_metadata_edit_still_saves(self):
        track = self.track("ROCK/edit.flac")
        url = reverse("library:api-track-detail", args=[track.pk])
        response = self.client.patch(url, json.dumps({"title": "Edited", "year": 1999, "comments": "note"}),
                                     content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        track.refresh_from_db()
        self.assertEqual((track.title, track.year, track.comments), ("Edited", 1999, "note"))
        self.assertEqual(self.client.get(url).json()["title"], "Edited")
