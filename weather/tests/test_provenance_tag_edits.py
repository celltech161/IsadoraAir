"""D3: an operator's Track Detail edit of a published Weather recording must not look like a replaced file,
while a real replacement of the audio still does."""
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import override_settings

from library import views as library_views
from library.models import Track
from weather import provenance as provenance_mod
from weather.diagnostics import DiagnosticFact, _apply_provenance_overlay
from weather.publication import publish_weather_asset

from .test_publication import PublicationTestCase

CATEGORY, NAME = "WxTemp", "current_temp.flac"


@override_settings(SECURE_SSL_REDIRECT=False)
class TagEditProvenanceTests(PublicationTestCase):
    def setUp(self):
        super().setUp()
        # Who may edit a Track is the authorization layer's own business (tested there); here it always allows.
        allow = patch.object(library_views, "authorize", return_value=True)
        allow.start()
        self.addCleanup(allow.stop)
        self.user = User.objects.create_superuser("wx-track-editor", "e@example.invalid", "pw")
        self.client.force_login(self.user)
        # As the producers make it: ffmpeg-encoded FLAC carrying its title and artist.
        plain = self.make_candidate("plain.flac")
        tagged = self.root / "first.flac"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(plain), "-c", "copy", "-metadata",
                        "ARTIST=Oak Grove Radio", "-metadata", "TITLE=Current Temp (Max)", str(tagged)], check=True)
        self.result = publish_weather_asset(tagged, CATEGORY, NAME, producer="current_temp")
        self.track = Track.objects.get(pk=self.result.track_id)
        self.path = Path(self.track.filepath)

    # ---- helpers
    def state(self):
        fact = _apply_provenance_overlay(DiagnosticFact(key="x", state="ready", summary="ok"),
                                         self.data_dir, CATEGORY, self.path)
        return fact.state, (fact.evidence or {}).get("provenance_state")

    def sidecar(self):
        return json.loads(provenance_mod.provenance_path(self.data_dir, CATEGORY).read_text())

    def metadata(self, **changes):
        track = Track.objects.select_related("artist").get(pk=self.track.pk)
        body = {"title": track.title, "artist": track.artist.name}
        return {**body, **changes}

    def write_metadata(self, **changes):
        return self.client.post(f"/api/tracks/{self.track.pk}/write-metadata/", json.dumps(self.metadata(**changes)),
                                content_type="application/json")

    def cue_save(self, value):
        """What Track Detail's Save does: the PATCH, then always the file-tag write."""
        track = Track.objects.get(pk=self.track.pk)
        patched = self.client.patch(f"/api/tracks/{self.track.pk}/", json.dumps({
            "cue_in_seconds": value, "cue_marker_revision": track.cue_marker_revision, "confirm_override": [
                "cue_in_seconds"]}), content_type="application/json")
        self.assertEqual(patched.status_code, 200, patched.content)
        written = self.write_metadata()
        self.assertEqual(written.status_code, 200, written.content)

    def replace_audio(self):
        other = self.make_candidate("other.flac", tone=880)
        self.path.write_bytes(other.read_bytes())

    # ---- the acceptance table
    def test_a_normal_publication_matches_its_provenance(self):
        self.assertEqual(self.state(), ("ready", "ok"))

    def test_the_exact_incident_a_cue_point_adjustment_does_not_alter_the_file(self):
        before = self.path.read_bytes()
        self.cue_save(0.4)
        self.assertEqual(Track.objects.get(pk=self.track.pk).cue_in_seconds, 0.4)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.state(), ("ready", "ok"))
        self.assertNotIn("metadata_edits", self.sidecar())

    def test_the_first_tags_written_into_an_untagged_recording_are_an_authorized_edit_too(self):
        bare = self.root / "bare.flac"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(self.make_candidate("src.flac")), "-c", "copy",
                        "-map_metadata", "-1", str(bare)], check=True)
        publish_weather_asset(bare, CATEGORY, NAME, producer="current_temp")
        before = self.path.read_bytes()
        self.cue_save(0.2)                                                                # adds the tags from the row
        self.assertNotEqual(self.path.read_bytes(), before)
        self.assertEqual(self.state(), ("ready", "ok"))
        self.assertEqual(len(self.sidecar()["metadata_edits"]), 1)
        again = self.path.read_bytes()
        self.cue_save(0.3)                                                                # nothing differs now
        self.assertEqual(self.path.read_bytes(), again)
        self.assertEqual(len(self.sidecar()["metadata_edits"]), 1)

    def test_an_authorized_metadata_edit_is_recorded_not_reported_as_a_replacement(self):
        before_hash, generated = self.sidecar()["sha256"], self.sidecar()["generated_at"]
        self.assertEqual(self.write_metadata(title="Current Temperature (edited)").status_code, 200)
        self.assertNotEqual(provenance_mod.sha256_of(self.path), before_hash)           # the file really changed
        self.assertEqual(self.state(), ("ready", "ok"))
        sidecar = self.sidecar()
        self.assertEqual(sidecar["generated_at"], generated)                              # not a regeneration
        self.assertEqual(sidecar["sha256"], provenance_mod.sha256_of(self.path))
        [edit] = sidecar["metadata_edits"]
        self.assertEqual((edit["by"], edit["previous_sha256"]), ("wx-track-editor", before_hash))
        self.assertIn("at", edit)

    def test_an_unauthorized_replacement_of_the_audio_is_still_detected(self):
        self.replace_audio()
        self.assertEqual(self.state(), ("needs_attention", "mismatch"))

    def test_a_replacement_before_a_metadata_edit_is_not_accepted_by_the_edit(self):
        self.replace_audio()
        recorded = self.sidecar()["sha256"]
        self.assertEqual(self.write_metadata(title="Edited after a replacement").status_code, 200)
        self.assertEqual(self.state(), ("needs_attention", "mismatch"))
        self.assertEqual(self.sidecar()["sha256"], recorded)
        self.assertNotIn("metadata_edits", self.sidecar())

    def test_a_failed_edit_keeps_the_evidence_and_never_updates_the_record(self):
        def damage_then_fail(path, values):
            with open(path, "ab") as handle:
                handle.write(b"partial")
            raise OSError("disk full")
        with patch.object(library_views, "_write_file_tags", side_effect=damage_then_fail):
            self.assertEqual(self.write_metadata(title="Never written").status_code, 400)
        self.assertEqual(self.state(), ("needs_attention", "mismatch"))
        self.assertNotIn("metadata_edits", self.sidecar())
        with patch.object(library_views, "_write_file_tags", side_effect=OSError("refused before writing")):
            self.assertEqual(self.write_metadata(title="Never written").status_code, 400)
        self.assertEqual(self.state(), ("needs_attention", "mismatch"))                   # still the earlier damage

    def test_a_failed_edit_that_changed_nothing_leaves_the_provenance_as_it_was(self):
        with patch.object(library_views, "_write_file_tags", side_effect=OSError("refused before writing")):
            self.assertEqual(self.write_metadata(title="Never written").status_code, 400)
        self.assertEqual(self.state(), ("ready", "ok"))

    def test_regeneration_after_any_of_these_is_clean(self):
        self.replace_audio()
        self.write_metadata(title="x")
        self.assertEqual(self.state()[0], "needs_attention")
        publish_weather_asset(self.make_candidate("again.flac", tone=550), CATEGORY, NAME, producer="current_temp")
        self.assertEqual(self.state(), ("ready", "ok"))
        self.write_metadata(title="Edited again")
        self.assertEqual(self.state(), ("ready", "ok"))
        self.assertEqual(len(self.sidecar()["metadata_edits"]), 1)                        # a new publication starts clean

    def test_an_r0168_sidecar_without_the_new_field_is_read_and_updated(self):
        sidecar = self.sidecar()
        self.assertNotIn("metadata_edits", sidecar)
        self.assertEqual(sidecar["schema_version"], 1)
        self.write_metadata(title="Edited")
        self.assertEqual(self.sidecar()["schema_version"], 1)
        self.assertEqual(self.state(), ("ready", "ok"))

    def test_the_edit_is_never_blocked_by_a_record_that_cannot_be_updated(self):
        with patch.object(provenance_mod, "_write_payload", side_effect=OSError("read-only")):
            self.assertEqual(self.write_metadata(title="Edited anyway").status_code, 200)
        self.assertEqual(Track.objects.get(pk=self.track.pk).title, "Edited anyway")
        self.assertEqual(self.state(), ("needs_attention", "mismatch"))                   # honest: the record is stale

    def test_an_ordinary_library_track_is_untouched_by_all_of_this(self):
        shutil_dir = self.library_root / "Other"
        shutil_dir.mkdir()
        loose = self.make_candidate("loose.flac")
        target = shutil_dir / "loose.flac"
        target.write_bytes(loose.read_bytes())
        before_sidecars = sorted(p.name for p in (self.data_dir / "provenance").iterdir())
        with patch.object(provenance_mod, "sha256_of", wraps=provenance_mod.sha256_of) as hashed:
            hashed.reset_mock()
            with provenance_mod.authorized_tag_edit(self.data_dir, target, "u"):
                target.write_bytes(target.read_bytes() + b"\0")
            hashed.assert_not_called()                                                     # nothing to verify, nothing hashed
        self.assertEqual(sorted(p.name for p in (self.data_dir / "provenance").iterdir()), before_sidecars)
