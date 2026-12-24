"""Regression coverage for spoken dedication intros -- see the approved
plan (Design sections 1-7) for the full narrative. Five rounds of design
review found real bugs in: a self-defeating reinsertion loop, a rollover
race that was only narrowed rather than closed, a cursor bug that
returned the wrong item from the splice, missing forced-item visibility
in the crossfade lookahead and the queue preview (which the web-request
reconciliation command also reads), an incomplete restart-recovery story
that let an intro air without its song in a real if narrow case, a
synthesis winner-selection query whose per-cycle dedup didn't survive
the winning request's own row dropping out of the query once
synthesized, missing bounded-lock discipline on the engine's single
GLib thread, and whole-function fail-open gaps that could have let a
bug in this feature stop a requested song from playing at all. This
suite has one or more tests per confirmed concern.

TransactionTestCase throughout -- several tests spawn real threads that
hold row locks, same reasoning as test_request_scheduling_lifecycle.py."""
import inspect
import json
import os
import tempfile
import threading
import time
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.contrib import admin
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import close_old_connections, connection, transaction
from django.db.utils import OperationalError
from django.forms import modelform_factory
from django.test import TransactionTestCase
from django.utils import timezone

import library.services.engine as eng_module
from isadoraair.announcements import renderer as announcement_renderer_module
from isadoraair.tts.models import StationTTSVoice
from library.models import (
    Artist, Category, CategoryKind, LogItem, PlayEvent, PlaylistLog, Track, VoiceTrack, VoiceTrackConfig,
)
from library.tests.schedule_profile_helpers import ensure_schedule_profile_state
from library.tests.cue_marker_support import set_markers
from webrequests.admin import SongRequestAdmin
from webrequests.management.commands.generate_dedication_intros import DEDICATION_LOCK_KEY
from webrequests.management.commands.refresh_song_request_statuses import Command as RefreshCommand
from webrequests.models import SongRequest, WebRequestConfig
from webrequests.services import (
    DedicationSynthesisOutcome,
    build_dedication_intro_text,
    synthesize_dedication_intro,
)
import webrequests.services as services_module

from webrequests.tests.test_request_scheduling_lifecycle import WebRequestFixtureMixin


def make_engine_stand_in():
    """A bare PlaybackEngine instance, bypassing __init__ -- same
    technique as test_request_scheduling_lifecycle.make_engine_stand_in,
    extended with the dedication-feature's own instance attributes."""
    obj = object.__new__(eng_module.PlaybackEngine)
    obj.running = True
    obj.decks = {"A": None, "B": None}
    obj.manual_mode = False
    obj._lock = threading.RLock()
    obj._next_triggered = False
    obj._deck_bin_map = {}
    obj._forced_next_items = []
    obj._urgent_retry_counts = {}
    obj.current_log = None
    obj.log_items = []
    obj._queue_cursor = 0
    obj._next_hour_peek = None
    obj._next_hour_peek_at = 0.0
    return obj


class DedicationFixtureMixin(WebRequestFixtureMixin):
    def setUp(self):
        super().setUp()
        spot_kind, _ = CategoryKind.objects.get_or_create(code="spot", defaults={"name": "Spot"})
        self.dedication_category, _ = Category.objects.get_or_create(
            code="Dedications", defaults={"name": "Dedications", "kind": spot_kind},
        )

    def make_dedication_track(self, title="Dedication Intro", duration=6.0):
        self._track_counter += 1
        real_path = Path(self._tmpdir.name) / f"dedi-{self._track_counter}.flac"
        real_path.touch()
        return Track.objects.create(
            title=title, artist=self.artist, category=self.dedication_category,
            ready2air=True, filepath=str(real_path),
            duration_seconds=duration, next_start_seconds=duration, cue_in_seconds=0,
        )

    def make_dedication_item(self, log, position, track, scheduled_time=None, played_at=None):
        """Unlike WebRequestFixtureMixin.make_item, hardcoded to
        self.category, this sets the LogItem's own category to
        Dedications -- required for realism wherever
        _maybe_insert_dedication_intro_inner's "kind.code == music" gate
        or category-based checks elsewhere matter."""
        return LogItem.objects.create(
            playlist_log=log, position=position,
            scheduled_time=scheduled_time or timezone.now(),
            track=track, category=self.dedication_category, played_at=played_at,
        )

    def make_engine_stand_in(self, current_log=None, log_items=None):
        stand_in = make_engine_stand_in()
        stand_in.current_log = current_log
        stand_in.log_items = log_items if log_items is not None else []
        return stand_in


# ---------------------------------------------------------------------
# 1. Text template
# ---------------------------------------------------------------------
class DedicationTextTemplateTests(WebRequestFixtureMixin, TransactionTestCase):
    def test_full_dedication_with_name_and_message(self):
        track = self.make_track(title="Free Fallin'")
        text = build_dedication_intro_text(track, "Justin", "for my late night drive")
        self.assertEqual(
            text,
            "Now here's Free Fallin' by Test Artist, for my late night drive. "
            "Thanks Justin for your dedication.",
        )

    def test_request_with_name_no_message(self):
        track = self.make_track(title="Free Fallin'")
        text = build_dedication_intro_text(track, "Justin", "")
        self.assertEqual(text, "Now here's Free Fallin' by Test Artist. Thanks Justin for your request.")

    def test_whitespace_and_newlines_collapsed(self):
        track = self.make_track()
        text = build_dedication_intro_text(track, "Justin", "  hello \n  world  ")
        self.assertIn(", hello world.", text)

    def test_existing_terminal_punctuation_not_doubled(self):
        track = self.make_track()
        text = build_dedication_intro_text(track, "Justin", "rock on!")
        self.assertIn("rock on!", text)
        self.assertNotIn("rock on!.", text)

    def test_name_stripped_of_surrounding_whitespace(self):
        track = self.make_track()
        text = build_dedication_intro_text(track, "  Justin  ", "")
        self.assertTrue(text.endswith("Thanks Justin for your request."))

    def test_blank_name_drops_closing_sentence(self):
        track = self.make_track()
        text = build_dedication_intro_text(track, "", "hi")
        self.assertEqual(text, "Now here's Test Song by Test Artist, hi.")

    def test_message_of_only_whitespace_treated_as_no_message(self):
        track = self.make_track()
        text = build_dedication_intro_text(track, "Justin", "   ")
        self.assertEqual(text, "Now here's Test Song by Test Artist. Thanks Justin for your request.")

    def test_feat_in_title_normalized_to_featuring(self):
        track = self.make_track(title="Free Fallin' (feat. Stevie Nicks)")
        text = build_dedication_intro_text(track, "Justin", "")
        self.assertIn("Free Fallin' (featuring Stevie Nicks)", text)
        self.assertNotIn("feat.", text)

    def test_feat_in_artist_normalized_to_featuring(self):
        artist = Artist.objects.create(name="Tom Petty feat. Stevie Nicks")
        track = Track.objects.create(
            title="Free Fallin'", artist=artist, category=self.category,
            ready2air=True, filepath=str(Path(self._tmpdir.name) / "feat-artist.mp3"),
            duration_seconds=180.0,
        )
        Path(track.filepath).touch()
        text = build_dedication_intro_text(track, "Justin", "")
        self.assertIn("by Tom Petty featuring Stevie Nicks", text)

    def test_feat_normalization_is_case_insensitive_and_no_period_variant_untouched(self):
        track = self.make_track(title="Song (Feat. Someone)")
        text = build_dedication_intro_text(track, "Justin", "")
        self.assertIn("(featuring Someone)", text)

        track2 = self.make_track(title="Incredible Feat")
        text2 = build_dedication_intro_text(track2, "Justin", "")
        self.assertIn("Incredible Feat", text2, "bare word \"Feat\" (no period) must not be touched")

    def test_already_spelled_out_featuring_not_doubled(self):
        track = self.make_track(title="Song featuring Someone")
        text = build_dedication_intro_text(track, "Justin", "")
        self.assertIn("Song featuring Someone", text)
        self.assertNotIn("featuringing", text)


# ---------------------------------------------------------------------
# 2, 3, 4, 20. Synthesis: winner-selection, advisory lock, CAS cleanup,
# already-played exclusion
# ---------------------------------------------------------------------
class DedicationSynthesisTests(DedicationFixtureMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self._dedi_tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dedi_tmpdir.cleanup)
        root_patcher = patch.object(services_module, "DEDICATION_ROOT", Path(self._dedi_tmpdir.name))
        root_patcher.start()
        self.addCleanup(root_patcher.stop)

        # A selected Dedication TTS Voice -- required since r0029
        # retired the direct-Kokoro fallback this fixture used to rely
        # on when dedication_tts_voice was left blank (see
        # DedicationSharedTTSRoutingTests below for the "still blank"
        # failure-mode coverage). Winner-selection/advisory-lock/CAS-
        # cleanup/already-played-exclusion below are about the request
        # pipeline, not voice routing, so a plain always-succeeding
        # fake is enough here.
        self.dedication_voice = StationTTSVoice.objects.create(
            name="Dedication_Dave", enabled=True, engine=StationTTSVoice.Engine.KOKORO,
            provider_voice="am_fenrir", language="en-us", speed=1.0,
        )
        self.cfg.dedication_tts_voice = self.dedication_voice
        self.cfg.save(update_fields=["dedication_tts_voice"])

        def fake_station_synth(text, *, voice, output_path, speed=None, language=None,
                                timeout_seconds=None, service=None):
            Path(output_path).write_bytes(b"WAV")
            return Path(output_path)

        station_patcher = patch.object(announcement_renderer_module, "synthesize_station_voice", side_effect=fake_station_synth)
        station_patcher.start()
        self.addCleanup(station_patcher.stop)

        def fake_run(cmd, **kwargs):
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"FLAC")
            return MagicMock(returncode=0)

        run_patcher = patch.object(announcement_renderer_module.subprocess, "run", side_effect=fake_run)
        run_patcher.start()
        self.addCleanup(run_patcher.stop)

        duration_patcher = patch.object(announcement_renderer_module, "_probe_duration", return_value=6.5)
        duration_patcher.start()
        self.addCleanup(duration_patcher.stop)

        # Default no-op for the waveform-generation step -- fake_run
        # above also intercepts analyze_tracks.py's OWN ffmpeg decode
        # calls (same "ffmpeg" argv[0]), which would otherwise choke on
        # garbage mock PCM data and litter the cwd with a stray file
        # named "-" (argv[-1] for a decode-to-stdout command) every run.
        # The two tests specifically about this step override this with
        # their own `with patch(...)` block, which correctly shadows it.
        analyze_patcher = patch("library.management.commands.analyze_tracks.analyze_one_track", return_value=True)
        analyze_patcher.start()
        self.addCleanup(analyze_patcher.stop)

    def test_synthesis_attaches_intro_track_with_song_metadata(self):
        track = self.make_track(title="Free Fallin'")
        log = self.make_log(date(2027, 5, 1), 5)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item, requester_name="Justin")

        synthesize_dedication_intro(req)

        req.refresh_from_db()
        self.assertIsNotNone(req.intro_track_id)
        self.assertEqual(req.intro_track.title, track.title)
        self.assertEqual(req.intro_track.artist_id, track.artist_id)
        self.assertEqual(req.intro_track.category_id, self.dedication_category.id)
        self.assertEqual(req.intro_track.next_start_seconds, req.intro_track.duration_seconds)

    def test_dedication_conversion_carries_the_peak_limiter_and_no_gain(self):
        """Dedication intros are converted with the 0.84 true-peak limiter (and nothing else): no gain, no
        resample, no remix -- the intro keeps its native mono sample rate."""
        track = self.make_track(title="Free Fallin'")
        log = self.make_log(date(2027, 5, 1), 5)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item)

        synthesize_dedication_intro(req)

        conversions = [c.args[0] for c in announcement_renderer_module.subprocess.run.call_args_list
                       if c.args and c.args[0][0] == "ffmpeg" and str(c.args[0][-1]).endswith(".flac")]
        self.assertEqual(len(conversions), 1)
        argv = conversions[0]
        self.assertEqual(argv[argv.index("-af") + 1], "alimiter=limit=0.84:level=false:latency=1")
        self.assertEqual(services_module.DEDICATION_PEAK_CEILING, 0.84)
        for forbidden in ("volume", "-ar", "-ac", "loudnorm"):
            self.assertFalse(any(forbidden in str(part) for part in argv), forbidden)

    def test_synthesis_generates_waveform_and_reasserts_cue_points(self):
        """next_start_seconds is pre-set specifically to opt this Track
        OUT of isadoraair-analyze.timer's periodic sweep (that sweep's
        envelope-threshold detection is wrong for a few seconds of
        speech) -- but that also means the sweep would never generate a
        waveform for it either. synthesize_dedication_intro calls
        analyze_one_track directly instead, then re-asserts the
        deliberate cue points regardless of whatever it guessed."""
        track = self.make_track(title="Free Fallin'")
        log = self.make_log(date(2027, 5, 1), 12)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item)

        def fake_analyze_one_track(row, cfg_values, wave_dir, force, **kwargs):
            track_id = row[0]
            # Simulate what the real envelope detector would wrongly
            # guess for speech -- something short of the full duration.
            Track.objects.filter(id=track_id).update(
                waveform_path=f"/srv/isadoraair/waveforms/{track_id}.json",
            )
            set_markers(track_id, next_start_seconds=1.0, cue_in_seconds=0.5)
            return True

        with patch(
            "library.management.commands.analyze_tracks.analyze_one_track",
            side_effect=fake_analyze_one_track,
        ) as mock_analyze:
            synthesize_dedication_intro(req)

        mock_analyze.assert_called_once()
        called_row = mock_analyze.call_args[0][0]
        req.refresh_from_db()
        self.assertEqual(called_row[0], req.intro_track_id)

        req.intro_track.refresh_from_db()
        self.assertTrue(req.intro_track.waveform_path, "waveform_path should now be set")
        self.assertEqual(req.intro_track.next_start_seconds, req.intro_track.duration_seconds,
                          "must be re-asserted to the full clip length, not the envelope detector's guess")
        self.assertEqual(req.intro_track.cue_in_seconds, 0,
                          "must be re-asserted to 0, not the envelope detector's guess")

    def test_waveform_generation_failure_does_not_fail_synthesis(self):
        track = self.make_track(title="Free Fallin'")
        log = self.make_log(date(2027, 5, 1), 13)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item)

        with (
            patch(
                "library.management.commands.analyze_tracks.analyze_one_track",
                side_effect=RuntimeError("ffmpeg exploded"),
            ),
            patch("builtins.print") as mock_print,
        ):
            result = synthesize_dedication_intro(req)

        self.assertEqual(result, DedicationSynthesisOutcome.SYNTHESIZED, "the intro attachment succeeded -- a cosmetic waveform failure must not undo that")
        req.refresh_from_db()
        self.assertIsNotNone(req.intro_track_id)
        self.assertEqual(req.intro_track.next_start_seconds, req.intro_track.duration_seconds)
        self.assertTrue(
            any(
                "Dedication waveform generation failed" in str(call)
                and "ffmpeg exploded" in str(call)
                for call in mock_print.call_args_list
            )
        )

    def test_winner_selection_survives_across_two_command_runs(self):
        """Round 4's bug: filtering intro_track__isnull=True FIRST let
        the winner's own row drop out of the query the moment it was
        synthesized, making a collapsed duplicate look like "the first
        row" on the very next cycle and get a redundant intro."""
        track = self.make_track(title="Shared Song")
        log = self.make_log(date(2027, 5, 1), 6)
        item = self.make_item(log, 0, track=track)
        req1 = self.make_request(track, status="scheduled", log_item=item,
                                  submitted_at=timezone.now() - timedelta(minutes=2))
        req2 = self.make_request(track, status="scheduled", log_item=item,
                                  submitted_at=timezone.now() - timedelta(minutes=1))

        call_command("generate_dedication_intros", stdout=StringIO())
        call_command("generate_dedication_intros", stdout=StringIO())

        self.assertEqual(Track.objects.filter(category=self.dedication_category).count(), 1)
        req1.refresh_from_db()
        req2.refresh_from_db()
        self.assertIsNotNone(req1.intro_track_id, "earliest-submitted collapsed request should win")
        self.assertIsNone(req2.intro_track_id)

    def test_already_played_log_item_excluded_from_synthesis(self):
        track = self.make_track()
        log = self.make_log(date(2027, 5, 1), 7)
        item = self.make_item(log, 0, track=track, played_at=timezone.now())
        req = self.make_request(track, status="scheduled", log_item=item)

        call_command("generate_dedication_intros", stdout=StringIO())

        req.refresh_from_db()
        self.assertIsNone(req.intro_track_id)

    def test_claimed_not_yet_played_log_item_excluded_from_synthesis(self):
        track = self.make_track()
        log = self.make_log(date(2027, 5, 1), 14)
        item = self.make_item(log, 0, track=track)
        item.playback_claimed_at = timezone.now()
        item.save(update_fields=["playback_claimed_at"])
        req = self.make_request(track, status="scheduled", log_item=item)

        call_command("generate_dedication_intros", stdout=StringIO())

        req.refresh_from_db()
        self.assertIsNone(req.intro_track_id)

    def test_claim_winning_during_render_blocks_final_attachment_cas(self):
        track = self.make_track()
        log = self.make_log(date(2027, 5, 1), 15)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item)
        real_render = services_module.render_announcement

        def render_then_claim(*args, **kwargs):
            rendered = real_render(*args, **kwargs)
            LogItem.objects.filter(id=item.id).update(playback_claimed_at=timezone.now())
            return rendered

        with patch.object(services_module, "render_announcement", side_effect=render_then_claim):
            result = synthesize_dedication_intro(req)

        req.refresh_from_db()
        self.assertEqual(result, DedicationSynthesisOutcome.FAILED)
        self.assertIsNone(req.intro_track_id)

    def test_advisory_lock_blocks_overlapping_invocation(self):
        track = self.make_track()
        log = self.make_log(date(2027, 5, 1), 8)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item)

        holder_ready = threading.Event()
        release_event = threading.Event()

        def hold_lock():
            close_old_connections()
            with connection.cursor() as cur:
                cur.execute("SELECT pg_advisory_lock(%s, %s)", DEDICATION_LOCK_KEY)
            holder_ready.set()
            release_event.wait(timeout=5)
            with connection.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s, %s)", DEDICATION_LOCK_KEY)
            close_old_connections()

        holder = threading.Thread(target=hold_lock)
        holder.start()
        holder_ready.wait(timeout=5)
        try:
            out = StringIO()
            call_command("generate_dedication_intros", stdout=out)
            self.assertIn("Another instance", out.getvalue())
        finally:
            release_event.set()
            holder.join(timeout=10)

        req.refresh_from_db()
        self.assertIsNone(req.intro_track_id)

    def test_cas_no_reference_deletes_orphaned_track(self):
        track = self.make_track()
        req = self.make_request(track, status="pending")  # not "scheduled" -- the CAS filter can't match
        rendered_path = Path(self._dedi_tmpdir.name) / f"request-{req.id}.flac"

        synthesize_dedication_intro(req)

        req.refresh_from_db()
        self.assertIsNone(req.intro_track_id)
        self.assertEqual(Track.objects.filter(category=self.dedication_category).count(), 0)
        self.assertFalse(rendered_path.exists(), "lost CAS cleanup must remove the orphaned rendered audio")

    def test_cas_log_item_reference_preserves_track(self):
        track = self.make_track()
        log = self.make_log(date(2027, 5, 1), 9)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item)

        synthesize_dedication_intro(req)
        req.refresh_from_db()
        intro_track_id = req.intro_track_id
        self.assertIsNotNone(intro_track_id)

        # Simulate the intro having already been spliced live (its own
        # LogItem), then re-run synthesis for the SAME request --
        # deterministic path means update_or_create resolves to the
        # SAME Track row, but the CAS update itself can't match
        # (intro_track is already set, so intro_track__isnull=True
        # excludes it) -- updated == 0. The Track must be preserved
        # anyway: a LogItem still references it.
        self.make_dedication_item(log, 1, req.intro_track)
        synthesize_dedication_intro(req)

        self.assertTrue(Track.objects.filter(id=intro_track_id).exists())


# ---------------------------------------------------------------------
# Dedication TTS cutover -- synthesis-routing decision only.
# WebRequestConfig.dedication_tts_voice is null by fixture default
# (WebRequestFixtureMixin.setUp); as of r0029 that's an invalid
# configuration state (the direct-Kokoro fallback this used to run
# was retired -- see test_dedication_voice_blank_raises_configuration_
# error_not_legacy_dispatch below). DedicationSynthesisTests above
# selects a Dedication TTS Voice in its own fixture and proves the
# request pipeline (winner-selection, locking, cleanup) works through
# shared TTS. This class covers the shared-TTS routing decision itself:
# no provider-id leakage, configured timeout, non-fatal failure, the
# blank-voice failure mode, and that a successful shared synthesis
# still flows through the existing FLAC/Track pipeline.
# ---------------------------------------------------------------------
class DedicationSharedTTSRoutingTests(DedicationFixtureMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self._dedi_tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dedi_tmpdir.cleanup)
        root_patcher = patch.object(services_module, "DEDICATION_ROOT", Path(self._dedi_tmpdir.name))
        root_patcher.start()
        self.addCleanup(root_patcher.stop)

        def fake_run(cmd, **kwargs):
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"FLAC")
            return MagicMock(returncode=0)

        run_patcher = patch.object(announcement_renderer_module.subprocess, "run", side_effect=fake_run)
        run_patcher.start()
        self.addCleanup(run_patcher.stop)

        duration_patcher = patch.object(announcement_renderer_module, "_probe_duration", return_value=6.5)
        duration_patcher.start()
        self.addCleanup(duration_patcher.stop)

        analyze_patcher = patch("library.management.commands.analyze_tracks.analyze_one_track", return_value=True)
        analyze_patcher.start()
        self.addCleanup(analyze_patcher.stop)

    def _make_voice(self, name="Dedication_Dave", provider_voice="am_fenrir"):
        return StationTTSVoice.objects.create(
            name=name, enabled=True, engine=StationTTSVoice.Engine.KOKORO,
            provider_voice=provider_voice, language="en-us", speed=1.0,
        )

    def _select_voice(self, voice, **overrides):
        self.cfg.dedication_tts_voice = voice
        for field, value in overrides.items():
            setattr(self.cfg, field, value)
        self.cfg.save(update_fields=["dedication_tts_voice", *overrides])

    @staticmethod
    def _fake_station_synth(text, *, voice, output_path, speed=None, language=None,
                             timeout_seconds=None, service=None):
        Path(output_path).write_bytes(b"WAV")
        return Path(output_path)

    def test_dedication_voice_blank_raises_configuration_error_not_legacy_dispatch(self):
        """dedication_tts_voice is null (this fixture's/field's
        default) is an invalid configuration state as of r0029 -- the
        direct-Kokoro fallback this used to run no longer exists.
        synthesize_dedication_intro() must reject it before invoking shared
        TTS or ffmpeg and absorb that failure non-fatally, using the same
        contract as any other synthesis failure (see test_shared_tts_failure_is_non_
        fatal_and_emits_warning_event below)."""
        self.assertIsNone(self.cfg.dedication_tts_voice_id, "fixture default must stay blank")
        track = self.make_track(title="Free Fallin'")
        log = self.make_log(date(2027, 6, 1), 5)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item, requester_name="Justin")

        with patch.object(announcement_renderer_module, "synthesize_station_voice") as mock_station, \
             patch.object(services_module, "emit_event") as mock_emit:
            result = synthesize_dedication_intro(req)

        self.assertEqual(result, DedicationSynthesisOutcome.FAILED, "best-effort: a blank dedication voice must not raise or crash the caller")
        mock_station.assert_not_called()
        announcement_renderer_module.subprocess.run.assert_not_called()
        req.refresh_from_db()
        self.assertIsNone(req.intro_track_id, "no partial Track should be attached")
        mock_emit.assert_called_once()
        self.assertEqual(mock_emit.call_args.kwargs["category"], "webrequests")
        self.assertEqual(mock_emit.call_args.kwargs["level"], "warning")

    def test_shared_tts_path_uses_logical_voice_and_never_leaks_provider_voice_id(self):
        voice = self._make_voice(name="Dedication_Dave", provider_voice="am_fenrir")
        self._select_voice(voice)
        track = self.make_track(title="Free Fallin'")
        log = self.make_log(date(2027, 6, 1), 6)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item, requester_name="Justin")

        with patch.object(announcement_renderer_module, "synthesize_station_voice",
                           side_effect=self._fake_station_synth) as mock_station:
            result = synthesize_dedication_intro(req)

        self.assertEqual(result, DedicationSynthesisOutcome.SYNTHESIZED)
        mock_station.assert_called_once()
        args, kwargs = mock_station.call_args
        self.assertEqual(kwargs["voice"], "Dedication_Dave", "caller must pass the logical name, not a provider id")
        self.assertNotIn("am_fenrir", (args, kwargs), "the Kokoro provider voice id must never reach the caller")

    def test_configured_timeout_passed_through_to_station_service(self):
        voice = self._make_voice()
        self._select_voice(voice, dedication_tts_timeout_seconds=17)
        track = self.make_track(title="Free Fallin'")
        log = self.make_log(date(2027, 6, 1), 7)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item)

        with patch.object(announcement_renderer_module, "synthesize_station_voice",
                           side_effect=self._fake_station_synth) as mock_station:
            synthesize_dedication_intro(req)

        self.assertEqual(mock_station.call_args.kwargs["timeout_seconds"], 17)

    def test_shared_tts_failure_is_non_fatal_and_emits_warning_event(self):
        voice = self._make_voice()
        self._select_voice(voice)
        track = self.make_track(title="Free Fallin'")
        log = self.make_log(date(2027, 6, 1), 8)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item)

        with patch.object(announcement_renderer_module, "synthesize_station_voice",
                           side_effect=RuntimeError("provider unavailable")), \
             patch.object(services_module, "emit_event") as mock_emit:
            result = synthesize_dedication_intro(req)

        self.assertEqual(result, DedicationSynthesisOutcome.FAILED, "best-effort: a shared-TTS failure must not raise or crash the caller")
        req.refresh_from_db()
        self.assertIsNone(req.intro_track_id, "no partial Track should be attached on failure")
        mock_emit.assert_called_once()
        self.assertEqual(mock_emit.call_args.kwargs["category"], "webrequests")
        self.assertEqual(mock_emit.call_args.kwargs["level"], "warning")
        self.assertEqual(mock_emit.call_args.kwargs["title"], "Dedication intro synthesis failed")
        self.assertEqual(
            list(Path(self._dedi_tmpdir.name).glob(".request-*")), [],
            "temp files must still be cleaned up on a shared-TTS failure",
        )

    def test_successful_shared_tts_synthesis_still_attaches_track_via_existing_pipeline(self):
        voice = self._make_voice()
        self._select_voice(voice)
        track = self.make_track(title="Free Fallin'")
        log = self.make_log(date(2027, 6, 1), 9)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item, requester_name="Justin")

        with patch.object(announcement_renderer_module, "synthesize_station_voice", side_effect=self._fake_station_synth):
            result = synthesize_dedication_intro(req)

        self.assertEqual(result, DedicationSynthesisOutcome.SYNTHESIZED)
        req.refresh_from_db()
        self.assertIsNotNone(req.intro_track_id)
        self.assertEqual(req.intro_track.title, track.title)
        self.assertEqual(req.intro_track.artist_id, track.artist_id)
        self.assertEqual(req.intro_track.category_id, self.dedication_category.id)
        self.assertEqual(req.intro_track.duration_seconds, 6.5)
        self.assertTrue(
            Path(req.intro_track.filepath).exists(),
            "ffmpeg WAV->FLAC conversion must still run for the shared-TTS path",
        )


# ---------------------------------------------------------------------
# r0056 (Pass F). Station template Admin-time validation.
# ---------------------------------------------------------------------
class DedicationTemplateAdminValidationTests(WebRequestFixtureMixin, TransactionTestCase):
    def test_invalid_template_rejected_by_full_clean(self):
        """Admin's ModelForm always calls instance.full_clean(), which
        runs field validators -- proving rejection here proves Admin
        rejects it before save, without needing to wire a fake request
        through the real ModelAdmin."""
        self.cfg.dedication_named_request_template = "Now here's {track.title} by {artist}."
        with self.assertRaises(ValidationError):
            self.cfg.full_clean()

    def test_valid_custom_template_passes_full_clean(self):
        self.cfg.dedication_anonymous_request_template = "Coming up: {title} by {artist}."
        self.cfg.full_clean()  # must not raise

    def test_modelform_rejects_invalid_template(self):
        """Same validator, exercised the way a bound Django form (which
        is what Admin actually renders/validates) would."""
        Form = modelform_factory(WebRequestConfig, fields=["dedication_named_request_template"])
        form = Form(data={"dedication_named_request_template": "Now here's {track.title} by {artist}."})
        self.assertFalse(form.is_valid())
        self.assertIn("dedication_named_request_template", form.errors)

    def test_modelform_accepts_valid_custom_template(self):
        Form = modelform_factory(WebRequestConfig, fields=["dedication_anonymous_request_template"])
        form = Form(data={"dedication_anonymous_request_template": "Coming up: {title} by {artist}."})
        self.assertTrue(form.is_valid(), form.errors)


# ---------------------------------------------------------------------
# r0056 (Pass F). A deterministic text-policy violation (invalid
# station template or over-length listener message) must never touch
# the requested song's own lifecycle, and must never reach shared TTS.
# ---------------------------------------------------------------------
class DedicationTextPolicyLifecycleTests(DedicationFixtureMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        voice = StationTTSVoice.objects.create(
            name="Dedication_Dave", enabled=True, engine=StationTTSVoice.Engine.KOKORO,
            provider_voice="am_fenrir", language="en-us", speed=1.0,
        )
        self.cfg.dedication_tts_voice = voice
        self.cfg.save(update_fields=["dedication_tts_voice"])

    def test_invalid_stored_template_suppresses_intro_without_touching_song(self):
        self.cfg.dedication_named_request_template = "Now here's {track.title} by {artist}."
        self.cfg.save(update_fields=["dedication_named_request_template"])

        track = self.make_track(title="Free Fallin'")
        log = self.make_log(date(2027, 7, 1), 5)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item, requester_name="Justin")

        with patch.object(announcement_renderer_module, "synthesize_station_voice") as mock_station, \
             patch.object(services_module, "emit_event") as mock_emit:
            result = synthesize_dedication_intro(req)

        self.assertEqual(result, DedicationSynthesisOutcome.POLICY_SUPPRESSED)
        mock_station.assert_not_called()
        req.refresh_from_db()
        self.assertIsNone(req.intro_track_id, "no partial Track should be attached")
        self.assertEqual(req.status, "scheduled", "the requested song's schedulability must be unaffected")
        self.assertEqual(req.log_item_id, item.id)
        mock_emit.assert_called_once()
        self.assertEqual(mock_emit.call_args.kwargs["category"], "webrequests")
        self.assertEqual(mock_emit.call_args.kwargs["level"], "warning")
        self.assertEqual(mock_emit.call_args.kwargs["title"], "Dedication intro suppressed by text policy")

    def test_over_limit_dedication_message_suppresses_intro_without_touching_song(self):
        track = self.make_track(title="Free Fallin'")
        log = self.make_log(date(2027, 7, 2), 5)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(
            track, status="scheduled", log_item=item, requester_name="Justin",
            dedication_message="x" * 400,
        )

        with patch.object(announcement_renderer_module, "synthesize_station_voice") as mock_station, \
             patch.object(services_module, "emit_event") as mock_emit:
            result = synthesize_dedication_intro(req)

        self.assertEqual(result, DedicationSynthesisOutcome.POLICY_SUPPRESSED)
        mock_station.assert_not_called()
        req.refresh_from_db()
        self.assertIsNone(req.intro_track_id)
        self.assertEqual(req.status, "scheduled")
        mock_emit.assert_called_once()
        self.assertEqual(mock_emit.call_args.kwargs["title"], "Dedication intro suppressed by text policy")

    def test_diagnostic_throttle_failure_does_not_escape_synthesis(self):
        """A failure inside the SystemEvent throttle lookup itself
        (e.g. a monitoring-layer DB hiccup) must never escape
        synthesize_dedication_intro -- the underlying dedication
        condition is intentionally non-fatal, and a bug in the
        diagnostics-only throttle must not turn it into a real one
        that aborts the management-command run."""
        track = self.make_track(title="Free Fallin'")
        log = self.make_log(date(2027, 7, 4), 5)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(
            track, status="scheduled", log_item=item, requester_name="Justin",
            dedication_message="x" * 400,
        )

        with patch.object(
            announcement_renderer_module, "synthesize_station_voice"
        ) as mock_station, patch.object(
            services_module.SystemEvent.objects, "filter",
            side_effect=RuntimeError("monitoring unavailable"),
        ):
            result = synthesize_dedication_intro(req)

        self.assertEqual(result, DedicationSynthesisOutcome.POLICY_SUPPRESSED)
        mock_station.assert_not_called()
        req.refresh_from_db()
        self.assertIsNone(req.intro_track_id)
        self.assertEqual(req.status, "scheduled")
        self.assertEqual(req.log_item_id, item.id)

    def test_generate_dedication_intros_command_completes_normally_after_policy_violation(self):
        """End-to-end through the real management command: a
        permanently-doomed request (invalid template) never prevents
        the command from completing, and never cancels or reschedules
        the request -- it simply stays exactly where any request with
        no intro yet normally sits, exactly like a missing-voice or
        shared-TTS failure would leave it. A policy suppression must
        NOT be counted as an 'attempted' (expensive) synthesis slot --
        see DedicationSynthesisAttemptAccountingTests below for the
        full starvation regression this exists to prevent."""
        self.cfg.dedication_named_request_template = "Now here's {track.title} by {artist}."
        self.cfg.save(update_fields=["dedication_named_request_template"])

        track = self.make_track(title="Free Fallin'")
        log = self.make_log(date(2027, 7, 3), 5)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item, requester_name="Justin")

        out = StringIO()
        with patch.object(announcement_renderer_module, "synthesize_station_voice") as mock_station:
            call_command("generate_dedication_intros", stdout=out)

        mock_station.assert_not_called()
        req.refresh_from_db()
        self.assertIsNone(req.intro_track_id)
        self.assertEqual(req.status, "scheduled")
        output = out.getvalue()
        self.assertIn("attempted 0", output, "a policy suppression must not consume an attempt slot")
        self.assertIn("suppressed 1", output)


# ---------------------------------------------------------------------
# r0056 correction. The five-per-run expensive-attempt cap must count
# only real (or lost-CAS) synthesis attempts -- never a deterministic
# text-policy suppression, which never touches shared TTS at all.
# ---------------------------------------------------------------------
class DedicationSynthesisAttemptAccountingTests(DedicationFixtureMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self._dedi_tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dedi_tmpdir.cleanup)
        root_patcher = patch.object(services_module, "DEDICATION_ROOT", Path(self._dedi_tmpdir.name))
        root_patcher.start()
        self.addCleanup(root_patcher.stop)

        self.dedication_voice = StationTTSVoice.objects.create(
            name="Dedication_Dave", enabled=True, engine=StationTTSVoice.Engine.KOKORO,
            provider_voice="am_fenrir", language="en-us", speed=1.0,
        )
        self.cfg.dedication_tts_voice = self.dedication_voice
        self.cfg.save(update_fields=["dedication_tts_voice"])

        def fake_station_synth(text, *, voice, output_path, speed=None, language=None,
                                timeout_seconds=None, service=None):
            Path(output_path).write_bytes(b"WAV")
            return Path(output_path)

        station_patcher = patch.object(
            announcement_renderer_module, "synthesize_station_voice", side_effect=fake_station_synth
        )
        self.mock_station = station_patcher.start()
        self.addCleanup(station_patcher.stop)

        def fake_run(cmd, **kwargs):
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"FLAC")
            return MagicMock(returncode=0)

        run_patcher = patch.object(announcement_renderer_module.subprocess, "run", side_effect=fake_run)
        run_patcher.start()
        self.addCleanup(run_patcher.stop)

        duration_patcher = patch.object(announcement_renderer_module, "_probe_duration", return_value=6.5)
        duration_patcher.start()
        self.addCleanup(duration_patcher.stop)

        analyze_patcher = patch(
            "library.management.commands.analyze_tracks.analyze_one_track", return_value=True
        )
        analyze_patcher.start()
        self.addCleanup(analyze_patcher.stop)

    def test_five_suppressed_winners_do_not_starve_a_valid_sixth(self):
        """The exact starvation shape the correction exists to fix:
        five permanently policy-suppressed scheduled winners ordered
        ahead of one valid winner must not consume all five
        expensive-attempt slots -- the valid one must still be reached
        and synthesized in the SAME command run."""
        log = self.make_log(date(2027, 9, 1), 5)
        base_time = timezone.now()

        suppressed_reqs = []
        suppressed_item_ids = []
        for i in range(5):
            track = self.make_track(title=f"Suppressed Song {i}")
            item = self.make_item(log, i, track=track, scheduled_time=base_time + timedelta(minutes=i))
            req = self.make_request(
                track, status="scheduled", log_item=item, requester_name="Justin",
                dedication_message="x" * 400,  # deterministically over the 300-char spoken limit
            )
            suppressed_reqs.append(req)
            suppressed_item_ids.append(item.id)

        valid_track = self.make_track(title="Valid Song")
        valid_item = self.make_item(log, 5, track=valid_track, scheduled_time=base_time + timedelta(minutes=5))
        valid_req = self.make_request(
            valid_track, status="scheduled", log_item=valid_item, requester_name="Justin",
            dedication_message="a short dedication",
        )

        out = StringIO()
        call_command("generate_dedication_intros", stdout=out)

        self.assertEqual(
            self.mock_station.call_count, 1,
            "shared TTS must be invoked exactly once -- for the valid request only; "
            "the five suppressed requests ahead of it must never reach it",
        )

        for req, item_id in zip(suppressed_reqs, suppressed_item_ids):
            req.refresh_from_db()
            self.assertIsNone(req.intro_track_id, "a suppressed request must never receive an intro")
            self.assertEqual(req.status, "scheduled", "scheduling/status must be unaffected by suppression")
            self.assertEqual(req.log_item_id, item_id, "the request's own assignment must be unaffected")

        valid_req.refresh_from_db()
        self.assertIsNotNone(
            valid_req.intro_track_id,
            "the valid request behind five suppressed ones must still be synthesized in this same run",
        )

        output = out.getvalue()
        self.assertIn("attempted 1", output, "only the one real synthesis attempt should count")
        self.assertIn("synthesized 1", output)
        self.assertIn("suppressed 5", output, "all five deterministic suppressions should be reported, uncapped")

    def test_diagnostic_throttle_failure_on_suppressed_request_does_not_block_later_valid_request(self):
        """A monitoring-layer hiccup while reporting one suppressed
        request must not abort the whole command run -- a later, valid
        winner in the same run must still be reached and synthesized."""
        log = self.make_log(date(2027, 9, 2), 5)
        base_time = timezone.now()

        suppressed_track = self.make_track(title="Suppressed Song")
        suppressed_item = self.make_item(log, 0, track=suppressed_track, scheduled_time=base_time)
        suppressed_req = self.make_request(
            suppressed_track, status="scheduled", log_item=suppressed_item, requester_name="Justin",
            dedication_message="x" * 400,
        )

        valid_track = self.make_track(title="Valid Song")
        valid_item = self.make_item(log, 1, track=valid_track, scheduled_time=base_time + timedelta(minutes=1))
        valid_req = self.make_request(
            valid_track, status="scheduled", log_item=valid_item, requester_name="Justin",
            dedication_message="a short dedication",
        )

        out = StringIO()
        with patch.object(
            services_module.SystemEvent.objects, "filter",
            side_effect=RuntimeError("monitoring unavailable"),
        ):
            call_command("generate_dedication_intros", stdout=out)

        self.assertEqual(self.mock_station.call_count, 1, "only the valid request should reach shared TTS")

        suppressed_req.refresh_from_db()
        self.assertIsNone(suppressed_req.intro_track_id)
        self.assertEqual(suppressed_req.status, "scheduled")

        valid_req.refresh_from_db()
        self.assertIsNotNone(
            valid_req.intro_track_id,
            "a diagnostics failure on an earlier suppressed request must not block a later valid one",
        )

        output = out.getvalue()
        self.assertIn("attempted 1", output)
        self.assertIn("synthesized 1", output)
        self.assertIn("suppressed 1", output)


# ---------------------------------------------------------------------
# r0056 (Pass F). Dedication evidence semantics -- formalizes the
# distinction between "generated", "placed", "occurred", and the
# requested song's own independent "fulfilled" evidence, using only
# existing fields (see SongRequest's computed properties in models.py).
# ---------------------------------------------------------------------
class DedicationEvidenceStatusTests(DedicationFixtureMixin, TransactionTestCase):
    def test_no_evidence_at_all(self):
        track = self.make_track()
        req = self.make_request(track, status="pending")
        self.assertEqual(req.intro_artifact_status, "Not generated")
        self.assertEqual(req.intro_queue_status, "Not spliced")
        self.assertEqual(req.intro_play_status, "Not spliced")
        self.assertEqual(req.requested_song_status, "Not scheduled")

    def test_scheduled_song_with_no_intro_yet(self):
        track = self.make_track()
        log = self.make_log(date(2027, 8, 1), 5)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(track, status="scheduled", log_item=item)
        self.assertEqual(req.requested_song_status, "Scheduled / not yet fulfilled")

    def test_intro_track_alone_does_not_mean_aired(self):
        track = self.make_track()
        intro_track = self.make_dedication_track()
        req = self.make_request(track, status="scheduled", intro_track=intro_track)
        self.assertEqual(req.intro_artifact_status, "Generated")
        self.assertEqual(req.intro_queue_status, "Not spliced")
        self.assertEqual(req.intro_play_status, "Not spliced")

    def test_intro_log_item_with_played_at_none_does_not_mean_aired(self):
        track = self.make_track()
        intro_track = self.make_dedication_track()
        log = self.make_log(date(2027, 8, 2), 5)
        intro_item = self.make_dedication_item(log, 0, intro_track)
        req = self.make_request(
            track, status="scheduled", intro_track=intro_track, intro_log_item=intro_item,
        )
        self.assertEqual(req.intro_queue_status, "Spliced")
        self.assertEqual(req.intro_play_status, "Spliced / not yet played")

    def test_intro_log_item_played_at_is_the_existing_air_evidence(self):
        track = self.make_track()
        intro_track = self.make_dedication_track()
        log = self.make_log(date(2027, 8, 3), 5)
        intro_item = self.make_dedication_item(log, 0, intro_track, played_at=timezone.now())
        req = self.make_request(
            track, status="fulfilled", intro_track=intro_track, intro_log_item=intro_item,
        )
        self.assertIn("Aired at", req.intro_play_status)

    def test_fulfilled_at_is_independent_requested_song_evidence(self):
        track = self.make_track()
        log = self.make_log(date(2027, 8, 4), 5)
        item = self.make_item(log, 0, track=track)
        req = self.make_request(
            track, status="fulfilled", log_item=item, fulfilled_at=timezone.now(),
        )
        self.assertIn("Fulfilled at", req.requested_song_status)
        # Independent of dedication evidence -- no intro involved at all.
        self.assertEqual(req.intro_artifact_status, "Not generated")


# ---------------------------------------------------------------------
# 5, 6, 7. Splice mechanics -- returns intro not song, slot-wide
# guard/marker, no repeated intro
# ---------------------------------------------------------------------
class DedicationSpliceTests(DedicationFixtureMixin, TransactionTestCase):
    def test_returns_intro_item_not_song(self):
        """Round 2's bug: a self-defeating cursor sequence made this
        return the SONG instead of the just-spliced INTRO."""
        track = self.make_track()
        log = self.make_log(date(2027, 5, 2), 5)
        song_item = self.make_item(log, 0, track=track)
        intro_track = self.make_dedication_track()
        req = self.make_request(track, status="scheduled", log_item=song_item)
        req.intro_track = intro_track
        req.save(update_fields=["intro_track"])

        stand_in = self.make_engine_stand_in(current_log=log, log_items=[song_item])
        stand_in._queue_cursor = 1  # normal walk already advanced past song_item

        result = stand_in._maybe_insert_dedication_intro(song_item)

        self.assertNotEqual(result.id, song_item.id)
        self.assertEqual(result.track_id, intro_track.id)
        self.assertEqual([i.id for i in stand_in._forced_next_items], [song_item.id])
        self.assertEqual(stand_in._queue_cursor, 1)
        self.assertEqual([i.id for i in stand_in.log_items], [result.id, song_item.id])

    def test_claimed_song_cannot_receive_a_late_intro_splice(self):
        track = self.make_track()
        log = self.make_log(date(2027, 5, 2), 15)
        song_item = self.make_item(log, 0, track=track)
        song_item.playback_claimed_at = timezone.now()
        song_item.save(update_fields=["playback_claimed_at"])
        intro_track = self.make_dedication_track()
        req = self.make_request(track, status="scheduled", log_item=song_item)
        req.intro_track = intro_track
        req.save(update_fields=["intro_track"])
        stand_in = self.make_engine_stand_in(current_log=log, log_items=[song_item])
        stand_in._queue_cursor = 1

        result = stand_in._maybe_insert_dedication_intro(song_item)

        self.assertEqual(result.id, song_item.id)
        self.assertEqual(LogItem.objects.filter(playlist_log=log).count(), 1)
        req.refresh_from_db()
        self.assertIsNone(req.intro_log_item_id)

    def test_slot_wide_marker_covers_all_collapsed_requests(self):
        track = self.make_track()
        log = self.make_log(date(2027, 5, 2), 6)
        song_item = self.make_item(log, 0, track=track)
        intro_track = self.make_dedication_track()
        req1 = self.make_request(track, status="scheduled", log_item=song_item,
                                  submitted_at=timezone.now() - timedelta(minutes=2))
        req1.intro_track = intro_track
        req1.save(update_fields=["intro_track"])
        req2 = self.make_request(track, status="scheduled", log_item=song_item,
                                  submitted_at=timezone.now() - timedelta(minutes=1))

        stand_in = self.make_engine_stand_in(current_log=log, log_items=[song_item])
        stand_in._queue_cursor = 1

        stand_in._maybe_insert_dedication_intro(song_item)

        req1.refresh_from_db()
        req2.refresh_from_db()
        self.assertIsNotNone(req1.intro_log_item_id)
        self.assertEqual(req1.intro_log_item_id, req2.intro_log_item_id,
                          "the marker must cover EVERY collapsed request sharing this log_item, not just the winner")

    def test_no_second_intro_after_song_returns_via_forced_list(self):
        track = self.make_track()
        log = self.make_log(date(2027, 5, 2), 7)
        song_item = self.make_item(log, 0, track=track)
        intro_track = self.make_dedication_track()
        req = self.make_request(track, status="scheduled", log_item=song_item)
        req.intro_track = intro_track
        req.save(update_fields=["intro_track"])

        stand_in = self.make_engine_stand_in(current_log=log, log_items=[song_item])
        stand_in._queue_cursor = 1
        first = stand_in._maybe_insert_dedication_intro(song_item)
        self.assertNotEqual(first.id, song_item.id)

        second = stand_in._maybe_insert_dedication_intro(song_item)
        self.assertEqual(second.id, song_item.id,
                          "already_spliced guard must return the song plainly, not splice a second intro")


# ---------------------------------------------------------------------
# 10, 24. Splice transactionality -- a forced zero-row claim rolls back
# the position shift AND the intro LogItem together
# ---------------------------------------------------------------------
class DedicationTransactionalityTests(DedicationFixtureMixin, TransactionTestCase):
    def test_zero_row_claim_rolls_back_cleanly(self):
        track = self.make_track()
        log = self.make_log(date(2027, 5, 4), 10)
        song_item = self.make_item(log, 0, track=track)
        intro_track = self.make_dedication_track()
        req = self.make_request(track, status="scheduled", log_item=song_item)
        req.intro_track = intro_track
        req.save(update_fields=["intro_track"])

        stand_in = self.make_engine_stand_in(current_log=log, log_items=[song_item])
        stand_in._queue_cursor = 1

        class _ZeroUpdateQuerySet:
            def update(self, **kwargs):
                return 0

        real_manager_filter = SongRequest.objects.filter

        def fake_manager_filter(*args, **kwargs):
            # Only the slot-wide claim query is called directly on the
            # Manager with exactly this kwarg shape -- the earlier
            # select_for_update() lookup chains .filter() off the
            # QuerySet select_for_update() returns, a different call
            # site entirely, left untouched.
            if set(kwargs) == {
                "status", "log_item_id",
                "log_item__playback_claimed_at__isnull", "track_id",
            }:
                return _ZeroUpdateQuerySet()
            return real_manager_filter(*args, **kwargs)

        with patch.object(SongRequest.objects, "filter", side_effect=fake_manager_filter):
            with self.assertRaises(RuntimeError):
                stand_in._maybe_insert_dedication_intro_inner(song_item)

        self.assertEqual(LogItem.objects.filter(playlist_log=log).count(), 1,
                          "the just-created intro LogItem must be rolled back, not committed")
        self.assertEqual([i.id for i in stand_in.log_items], [song_item.id],
                          "in-memory state must be untouched -- the post-transaction apply step never ran")
        req.refresh_from_db()
        self.assertIsNone(req.intro_log_item_id)

    def test_fail_open_wrapper_recovers_from_the_same_failure(self):
        """The raw _inner failure above is real -- but the outer
        _maybe_insert_dedication_intro wrapper (what production actually
        calls) must turn it into a plain-song fallback, never a
        propagated exception."""
        track = self.make_track()
        log = self.make_log(date(2027, 5, 4), 11)
        song_item = self.make_item(log, 0, track=track)
        intro_track = self.make_dedication_track()
        req = self.make_request(track, status="scheduled", log_item=song_item)
        req.intro_track = intro_track
        req.save(update_fields=["intro_track"])

        stand_in = self.make_engine_stand_in(current_log=log, log_items=[song_item])
        stand_in._queue_cursor = 1

        with patch.object(eng_module.PlaybackEngine, "_maybe_insert_dedication_intro_inner",
                           side_effect=RuntimeError("no claim")):
            result = stand_in._maybe_insert_dedication_intro(song_item)

        self.assertIs(result, song_item)


# ---------------------------------------------------------------------
# 8. Rollover during intro -- preview/peek/reconciliation all agree the
# request is still "scheduled"
# ---------------------------------------------------------------------
class DedicationRolloverTests(DedicationFixtureMixin, TransactionTestCase):
    """The old hour's intro was on air when rollover emptied the active
    queue; its scheduled song survives only as the forced follow-up. Peek,
    the preview and the engine's own engine_state.json queue export must all
    show that exact song, and the reconciler must leave the request
    "scheduled" -- never fulfilled -- until the song itself airs.

    With the active queue empty, the preview consults _peek_next_hour, which
    resolves the schedule authority. A TransactionTestCase flush removes the
    migration-seeded ScheduleProfileState singleton, and production code
    deliberately refuses to recreate it, so the fixture restores exactly what
    the migration provides (same as library's restart/resume fixtures).
    Without it the test depended on running before any other
    TransactionTestCase."""

    def setUp(self):
        super().setUp()
        ensure_schedule_profile_state()
        self.old_log = self.make_log(date(2027, 5, 3), 5)
        self.song_track = self.make_track()
        self.song_item = self.make_item(self.old_log, 1, track=self.song_track,
                                        scheduled_time=timezone.now() + timedelta(seconds=5))
        self.intro_track = self.make_dedication_track()
        self.intro_item = self.make_dedication_item(self.old_log, 0, self.intro_track,
                                                    scheduled_time=timezone.now(),
                                                    played_at=timezone.now() - timedelta(seconds=3))
        self.req = self.make_request(self.song_track, status="scheduled", log_item=self.song_item,
                                     scheduled_at=timezone.now(), intro_track=self.intro_track,
                                     intro_log_item=self.intro_item)

    def rolled_over_engine(self, forced):
        stand_in = make_engine_stand_in()
        stand_in.current_log = None  # rollover already emptied the old hour
        stand_in.log_items = []
        stand_in._queue_cursor = 0
        stand_in._forced_next_items = list(forced)
        stand_in._leading_deck_eta_seconds = lambda snapshot=None: 0.0
        return stand_in

    def export_and_reconcile(self, stand_in, **state):
        """Write the engine's OWN queue export (what _write_state publishes),
        then run the reconciler against it."""
        queue = eng_module.PlaybackEngine._compute_queue_eta_state(stand_in, None)
        self.write_state(decks={"A": None, "B": None}, queue=queue, date_str="2027-05-03", hour=6, **state)
        out = StringIO()
        RefreshCommand(stdout=out).handle()
        self.req.refresh_from_db()
        return queue, json.loads(out.getvalue())

    def assert_no_false_air(self):
        self.song_item.refresh_from_db()
        self.assertIsNone(self.song_item.played_at)
        self.assertFalse(PlayEvent.objects.exists())
        self.assertNotEqual(self.req.status, "fulfilled")
        self.assertIsNone(self.req.fulfilled_at)

    def test_rollover_preview_peek_and_reconciliation_agree_still_scheduled(self):
        stand_in = self.rolled_over_engine([self.song_item])

        peeked = eng_module.PlaybackEngine._peek_playable_at_cursor(stand_in)
        self.assertEqual(peeked.id, self.song_item.id)
        preview = eng_module.PlaybackEngine._get_upcoming_preview(stand_in)
        self.assertEqual([it.id for it in preview], [self.song_item.id])  # once, first
        self.assertEqual(stand_in._forced_next_items, [self.song_item])     # read-only views

        queue, summary = self.export_and_reconcile(stand_in)

        self.assertEqual([entry["item_id"] for entry in queue], [self.song_item.id])
        self.assertEqual(self.req.status, "scheduled")
        self.assertEqual(self.req.log_item_id, self.song_item.id)
        self.assertEqual(self.req.intro_log_item_id, self.intro_item.id)
        self.assertEqual((summary["requeued_stranded"], summary["aired"]), (0, 0))
        self.assert_no_false_air()

    def test_the_forced_follow_up_is_handed_out_once_without_a_second_dedication(self):
        stand_in = self.rolled_over_engine([self.song_item])
        stand_in._roll_over_to_next_hour = lambda: False  # no next hour in this fixture

        self.assertEqual(eng_module.PlaybackEngine._next_queue_item(stand_in), (self.song_item, True))
        self.assertEqual(eng_module.PlaybackEngine._next_queue_item(stand_in), (None, False))
        self.assertEqual(stand_in._forced_next_items, [])
        # is_forced=True is what makes _start_next_track skip request
        # scheduling and dedication splicing (DedicationStartNextTrackTests).

    def test_without_the_forced_follow_up_the_request_is_requeued_not_fulfilled(self):
        stand_in = self.rolled_over_engine([])

        self.assertIsNone(eng_module.PlaybackEngine._peek_playable_at_cursor(stand_in))
        self.assertEqual(eng_module.PlaybackEngine._get_upcoming_preview(stand_in), [])
        queue, summary = self.export_and_reconcile(stand_in)

        self.assertEqual(queue, [])
        self.assertEqual(summary["requeued_stranded"], 1)
        self.assertIn(self.req.status, SongRequest.WAITING_STATUSES)   # back to waiting, not stranded
        self.assertIsNone(self.req.log_item_id)
        self.assertIsNone(self.req.intro_log_item_id)
        self.assertEqual(self.req.intro_track_id, self.intro_track.id)
        self.assert_no_false_air()

    def test_a_poison_guarded_follow_up_is_never_shown_or_kept_as_next(self):
        stand_in = self.rolled_over_engine([self.song_item])
        stand_in._poison_skip_identities = {(self.old_log.id, self.song_item.id)}

        self.assertIsNone(eng_module.PlaybackEngine._peek_playable_at_cursor(stand_in))
        self.assertEqual(eng_module.PlaybackEngine._get_upcoming_preview(stand_in), [])
        queue, _summary = self.export_and_reconcile(stand_in)

        self.assertEqual(queue, [])
        self.assertIn(self.req.status, SongRequest.WAITING_STATUSES)
        self.assertIsNone(self.req.log_item_id)
        self.assert_no_false_air()

    def test_an_unplayable_follow_up_is_never_shown_and_the_request_resolves_unavailable(self):
        Path(self.song_track.filepath).unlink()
        stand_in = self.rolled_over_engine([self.song_item])

        self.assertIsNone(eng_module.PlaybackEngine._peek_playable_at_cursor(stand_in))
        self.assertEqual(eng_module.PlaybackEngine._get_upcoming_preview(stand_in), [])
        self.export_and_reconcile(stand_in)

        self.assertEqual(self.req.status, "unavailable")
        self.assertIsNone(self.req.log_item_id)
        self.assert_no_false_air()

    def test_a_retracked_follow_up_is_not_credited_to_the_request(self):
        other = self.make_track(title="Something Else")
        LogItem.objects.filter(id=self.song_item.id).update(track=other)
        self.song_item.refresh_from_db()
        stand_in = self.rolled_over_engine([self.song_item])

        _queue, summary = self.export_and_reconcile(stand_in)

        self.assertEqual(summary["requeued_stranded"], 1)
        self.assertIn(self.req.status, SongRequest.WAITING_STATUSES)
        self.assertIsNone(self.req.log_item_id)
        self.assert_no_false_air()

    def test_stale_engine_state_changes_nothing(self):
        stand_in = self.rolled_over_engine([])
        stale = time.time() - 3600

        _queue, summary = self.export_and_reconcile(stand_in, timestamp=stale)

        self.assertEqual(summary["requeued_stranded"], 0)
        self.assertEqual(self.req.status, "scheduled")
        self.assertEqual(self.req.log_item_id, self.song_item.id)
        self.assert_no_false_air()

    def test_only_the_songs_own_air_start_fulfills_the_request(self):
        aired_at = timezone.now() - timedelta(seconds=1)
        LogItem.objects.filter(id=self.song_item.id).update(played_at=aired_at)
        stand_in = self.rolled_over_engine([])

        _queue, summary = self.export_and_reconcile(stand_in)

        self.assertEqual(summary["aired"], 1)
        self.assertEqual(self.req.status, "fulfilled")
        self.assertEqual(self.req.fulfilled_at, aired_at)
        self.assertEqual(self.req.log_item_id, self.song_item.id)


# ---------------------------------------------------------------------
# 9, 19, 21. _start_next_track call site -- forced items bypass both
# hooks, fail-open containment, best-effort last-second scheduling
# ---------------------------------------------------------------------
class DedicationStartNextTrackTests(DedicationFixtureMixin, TransactionTestCase):
    def test_forced_item_bypasses_scheduling_and_dedication_hooks(self):
        stand_in = make_engine_stand_in()
        forced_item = MagicMock(id=1, category_id=5)
        forced_item.category.code = "Music"
        stand_in._next_queue_item = MagicMock(return_value=(forced_item, True))
        stand_in._create_deck = MagicMock(return_value=MagicMock())
        stand_in._restore_followup_for_intro = MagicMock()

        with patch.object(eng_module, "maybe_schedule_song_request") as mock_sched, \
             patch.object(eng_module.PlaybackEngine, "_maybe_insert_dedication_intro") as mock_dedi:
            eng_module.PlaybackEngine._start_next_track(stand_in, slot="A")

        mock_sched.assert_not_called()
        mock_dedi.assert_not_called()
        stand_in._restore_followup_for_intro.assert_not_called()
        stand_in._create_deck.assert_called_once_with("A", forced_item)

    def test_scheduling_contended_never_invoked_for_forced_items(self):
        stand_in = make_engine_stand_in()
        forced_song = MagicMock(id=2, category_id=5)
        forced_song.category.code = "Music"
        stand_in._next_queue_item = MagicMock(return_value=(forced_song, True))
        stand_in._create_deck = MagicMock(return_value=MagicMock())

        with patch.object(eng_module, "maybe_schedule_song_request",
                           return_value=eng_module.SCHEDULING_CONTENDED) as mock_sched:
            eng_module.PlaybackEngine._start_next_track(stand_in, slot="A")

        mock_sched.assert_not_called()
        stand_in._create_deck.assert_called_once_with("A", forced_song)

    def test_unexpected_dedication_exception_falls_back_to_plain_song(self):
        stand_in = make_engine_stand_in()
        song_item = MagicMock(id=11, category_id=1)
        song_item.category.code = "Music"
        stand_in._next_queue_item = MagicMock(return_value=(song_item, False))
        stand_in._create_deck = MagicMock(return_value=MagicMock())

        with patch.object(eng_module, "maybe_schedule_song_request", side_effect=lambda li: li), \
             patch.object(eng_module.PlaybackEngine, "_maybe_insert_dedication_intro_inner",
                           side_effect=ValueError("boom")):
            eng_module.PlaybackEngine._start_next_track(stand_in, slot="A")

        stand_in._create_deck.assert_called_once_with("A", song_item)

    def test_last_second_scheduled_request_with_no_intro_yet_plays_plainly(self):
        """Real, unmocked maybe_schedule_song_request + real,
        unmocked _maybe_insert_dedication_intro -- proves the
        best-effort policy end to end: a request scheduled by the
        engine's own last-second safety net, zero lead time, no
        intro_track yet, plays with no intro and no error."""
        log = self.make_log(date(2027, 5, 9), 6)
        rotation_track = self.make_track(title="Rotation")
        song_item = self.make_item(log, 0, track=rotation_track)
        requested_track = self.make_track(title="Just Requested")
        self.make_request(requested_track, status="pending", submitted_at=timezone.now() - timedelta(hours=1))

        stand_in = self.make_engine_stand_in(current_log=log, log_items=[song_item])
        stand_in._queue_cursor = 1
        stand_in._next_queue_item = MagicMock(return_value=(song_item, False))
        stand_in._create_deck = MagicMock(return_value=MagicMock())

        eng_module.PlaybackEngine._start_next_track(stand_in, slot="A")

        stand_in._create_deck.assert_called_once()
        called_item = stand_in._create_deck.call_args[0][1]
        self.assertEqual(called_item.track_id, requested_track.id, "last-second scheduling swapped the track in")


# ---------------------------------------------------------------------
# 11. PlayEvent exclusion for Dedications plays. The Phase B engine module
# also has a real-DB behavioral test; this keeps the local source contract
# explicit beside the rest of the dedication suite.
# ---------------------------------------------------------------------
class DedicationPlayEventTests(TransactionTestCase):
    def test_create_deck_excludes_playevent_for_dedications_category(self):
        src = inspect.getsource(eng_module.PlaybackEngine._record_occurrence_air_start)
        self.assertIn('locked_item.category.code == "Dedications"', src)
        self.assertIn("is_dedication_play", src)
        self.assertIn("if not is_dedication_play:", src)
        self.assertIn("PlayEvent.objects.create(", src)


# ---------------------------------------------------------------------
# 12. Lifecycle: abandonment clears intro_log_item; fulfilled retains
# it; intro_track is never cleared
# ---------------------------------------------------------------------
class DedicationLifecycleTests(DedicationFixtureMixin, TransactionTestCase):
    def test_refresh_clears_intro_log_item_on_stranded_requeue(self):
        old_log = self.make_log(date(2027, 5, 5), 5)
        track = self.make_track()
        item = self.make_item(old_log, 0, scheduled_time=timezone.now() + timedelta(seconds=5), track=track)
        intro_track = self.make_dedication_track()
        req = self.make_request(track, status="scheduled", log_item=item, scheduled_at=timezone.now(),
                                 intro_track=intro_track, intro_log_item=item)
        self.write_state(date_str="2027-05-05", hour=6)  # active hour moved past hour 5

        RefreshCommand().handle()

        req.refresh_from_db()
        self.assertIn(req.status, SongRequest.WAITING_STATUSES)
        self.assertIsNone(req.intro_log_item_id)
        self.assertIsNotNone(req.intro_track_id, "intro_track must survive -- reusable if rescheduled")

    def test_refresh_clears_intro_log_item_on_unavailable(self):
        track = self.make_track(ready2air=False)
        log = self.make_log(date(2027, 5, 5), 7)
        item = self.make_item(log, 0, track=track)
        intro_track = self.make_dedication_track()
        req = self.make_request(track, status="scheduled", log_item=item, scheduled_at=timezone.now(),
                                 intro_track=intro_track, intro_log_item=item)

        RefreshCommand().handle()

        req.refresh_from_db()
        self.assertEqual(req.status, "unavailable")
        self.assertIsNone(req.intro_log_item_id)
        self.assertIsNotNone(req.intro_track_id)

    def test_self_heal_promotion_to_fulfilled_retains_intro_log_item(self):
        track = self.make_track()
        log = self.make_log(date(2027, 5, 5), 8)
        item = self.make_item(log, 0, track=track, played_at=timezone.now())
        intro_track = self.make_dedication_track()
        req = self.make_request(track, status="scheduled", log_item=item, scheduled_at=timezone.now(),
                                 intro_track=intro_track, intro_log_item=item)

        RefreshCommand().handle()

        req.refresh_from_db()
        self.assertEqual(req.status, "fulfilled")
        self.assertEqual(req.intro_log_item_id, item.id, "fulfilled retains the marker as historical evidence")
        self.assertIsNotNone(req.intro_track_id)

    def test_admin_save_model_clears_intro_log_item_on_regression_to_pending(self):
        track = self.make_track()
        log = self.make_log(date(2027, 5, 5), 9)
        item = self.make_item(log, 0, track=track)
        intro_track = self.make_dedication_track()
        req = self.make_request(track, status="scheduled", log_item=item, scheduled_at=timezone.now(),
                                 intro_track=intro_track, intro_log_item=item)

        admin_instance = SongRequestAdmin(SongRequest, admin.site)
        req.status = "pending"
        admin_instance.save_model(request=None, obj=req, form=None, change=True)

        req.refresh_from_db()
        self.assertIsNone(req.intro_log_item_id)
        self.assertIsNotNone(req.intro_track_id)

    def test_admin_save_model_retains_intro_log_item_on_fulfilled(self):
        track = self.make_track()
        log = self.make_log(date(2027, 5, 5), 10)
        item = self.make_item(log, 0, track=track, played_at=timezone.now())
        intro_track = self.make_dedication_track()
        req = self.make_request(track, status="scheduled", log_item=item,
                                 intro_track=intro_track, intro_log_item=item)

        admin_instance = SongRequestAdmin(SongRequest, admin.site)
        req.status = "fulfilled"
        req.fulfilled_at = timezone.now()
        req.resolved_at = timezone.now()
        admin_instance.save_model(request=None, obj=req, form=None, change=True)

        req.refresh_from_db()
        self.assertEqual(req.intro_log_item_id, item.id)


# ---------------------------------------------------------------------
# 13, 17, 23. _insert_urgent_next -- unchanged behavior, forced-aware
# priority, shared bounded lock, lookup-failure retry
# ---------------------------------------------------------------------
class DedicationUrgentInsertTests(DedicationFixtureMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        spot_kind, _ = CategoryKind.objects.get_or_create(code="spot", defaults={"name": "Spot"})
        self.alert_category = Category.objects.create(code="TESTALERT", name="Test Alert", kind=spot_kind)

    def _make_alert_track(self):
        track = self.make_track(title="Weather Alert")
        track.category = self.alert_category
        track.save(update_fields=["category"])
        return track

    def test_insert_urgent_next_unchanged_behavior_without_forced_items(self):
        log = self.make_log(date(2027, 5, 6), 5)
        song_item = self.make_item(log, 0, track=self.make_track(title="Rotation"))
        alert_track = self._make_alert_track()

        stand_in = self.make_engine_stand_in(current_log=log, log_items=[song_item])
        stand_in._queue_cursor = 0

        stand_in._insert_urgent_next_inner("TESTALERT")

        self.assertEqual(len(stand_in.log_items), 2)
        self.assertEqual(stand_in.log_items[0].track_id, alert_track.id)
        self.assertEqual(stand_in._forced_next_items, [], "no forced items pending -- plain insert-at-cursor, unchanged")
        self.assertEqual(stand_in._urgent_retry_counts.get("TESTALERT"), 0)

    def test_insert_urgent_next_prepends_ahead_of_pending_dedication_when_forced_active(self):
        log = self.make_log(date(2027, 5, 6), 6)
        song_item = self.make_item(log, 0, track=self.make_track(title="Rotation"))
        dedication_followup = self.make_item(log, 1, track=self.make_track(title="Dedicated Song"))
        alert_track = self._make_alert_track()

        stand_in = self.make_engine_stand_in(current_log=log, log_items=[song_item, dedication_followup])
        stand_in._queue_cursor = 1
        stand_in._forced_next_items = [dedication_followup]

        stand_in._insert_urgent_next_inner("TESTALERT")

        self.assertEqual(stand_in._forced_next_items[0].track_id, alert_track.id,
                          "urgent alert jumps ahead of a pending dedication follow-up -- safety first")
        self.assertEqual(stand_in._forced_next_items[1].id, dedication_followup.id)

    def test_urgent_and_dedication_paths_share_the_same_bounded_lock(self):
        src_urgent = inspect.getsource(eng_module.PlaybackEngine._insert_urgent_next_inner)
        src_dedi = inspect.getsource(eng_module.PlaybackEngine._maybe_insert_dedication_intro_inner)
        self.assertIn("_locked_playlist_log", src_urgent)
        self.assertIn("_locked_playlist_log", src_dedi)

    def test_lock_contention_retries_without_raising_or_blocking(self):
        log = self.make_log(date(2027, 5, 6), 7)
        self._make_alert_track()
        stand_in = self.make_engine_stand_in(current_log=log, log_items=[self.make_item(log, 0, track=self.make_track())])

        holder_ready = threading.Event()
        release_event = threading.Event()

        def hold_lock():
            close_old_connections()
            with transaction.atomic():
                PlaylistLog.objects.select_for_update().get(pk=log.pk)
                holder_ready.set()
                release_event.wait(timeout=5)
            close_old_connections()

        holder = threading.Thread(target=hold_lock)
        holder.start()
        holder_ready.wait(timeout=5)
        try:
            with patch.object(eng_module.GLib, "timeout_add_seconds") as mock_timeout:
                stand_in._insert_urgent_next("TESTALERT")
        finally:
            release_event.set()
            holder.join(timeout=10)

        mock_timeout.assert_called_once()
        self.assertEqual(stand_in._urgent_retry_counts.get("TESTALERT"), 1)

    def test_urgent_lookup_failure_schedules_retry_not_lost(self):
        stand_in = self.make_engine_stand_in(current_log=MagicMock(), log_items=[MagicMock()])
        with patch.object(eng_module.Category.objects, "get", side_effect=RuntimeError("db down")):
            with patch.object(eng_module.GLib, "timeout_add_seconds") as mock_timeout:
                stand_in._insert_urgent_next("TESTALERT")
        mock_timeout.assert_called_once()
        self.assertEqual(stand_in._urgent_retry_counts.get("TESTALERT"), 1)

    def test_repeated_contention_emits_high_severity_event_and_resets(self):
        stand_in = self.make_engine_stand_in(current_log=MagicMock(), log_items=[MagicMock()])
        stand_in._urgent_retry_counts["TESTALERT"] = 5
        with patch.object(eng_module.Category.objects, "get", side_effect=RuntimeError("db down")):
            with patch.object(eng_module, "emit_event") as mock_emit, \
                 patch.object(eng_module.GLib, "timeout_add_seconds") as mock_timeout:
                stand_in._insert_urgent_next("TESTALERT")
        mock_emit.assert_called_once()
        mock_timeout.assert_not_called()
        self.assertEqual(stand_in._urgent_retry_counts.get("TESTALERT"), 0)


# ---------------------------------------------------------------------
# 17 (dedication half). Dedication-side lock contention plays plainly
# ---------------------------------------------------------------------
class DedicationLockContentionTests(DedicationFixtureMixin, TransactionTestCase):
    def test_dedication_lock_contention_plays_song_plainly_no_exception(self):
        track = self.make_track()
        log = self.make_log(date(2027, 5, 9), 5)
        song_item = self.make_item(log, 0, track=track)
        intro_track = self.make_dedication_track()
        self.make_request(track, status="scheduled", log_item=song_item, intro_track=intro_track)

        stand_in = self.make_engine_stand_in(current_log=log, log_items=[song_item])
        stand_in._queue_cursor = 1

        class _FakeCause(Exception):
            pgcode = "55P03"

        contended = OperationalError("lock timeout")
        contended.__cause__ = _FakeCause()

        with patch.object(eng_module.PlaybackEngine, "_locked_playlist_log", side_effect=contended):
            result = stand_in._maybe_insert_dedication_intro(song_item)

        self.assertIs(result, song_item)


# ---------------------------------------------------------------------
# 14. Resume-hint selection for a dedication intro
# ---------------------------------------------------------------------
class DedicationResumeHintTests(DedicationFixtureMixin, TransactionTestCase):
    """A dedication intro under the accepted r0099 resume contract (41cbbeb,
    pinned by library/tests/test_engine_restart_resume.py). An interrupted
    occurrence is resumable only when the database proves it: approved
    PlaylistLog, matching LogItem/Track, LogItem.played_at and playable
    media. Among genuinely aired decks the NEWEST air start wins. There is no
    position floor and no Dedications-first exception, and a deck's
    "category" string never makes an occurrence eligible or preferred.

    These tests previously wrote invented track/log-item ids against the
    pre-r0099 rules (a 5 s floor that Dedications bypassed, Dedications
    sorted first); database validation rejects such ids, so the two positive
    cases could not pass and the 5 s exclusion passed without testing
    anything. The r0098 legacy deck format is what they exercised and stays
    the main subject here; the current "resume" record is covered too."""

    def setUp(self):
        super().setUp()
        self.engine_state_path = Path(self._tmpdir.name) / "engine_resume_state.json"
        patcher = patch.object(eng_module, "STATE_PATH", self.engine_state_path)
        patcher.start()
        self.addCleanup(patcher.stop)

        now = timezone.now()
        self.log = self.make_log(date(2027, 5, 3), 5)
        self.music_item = self.make_item(self.log, 0, track=self.make_track(title="Older Music"),
                                         played_at=now - timedelta(seconds=180))
        self.intro_track = self.make_dedication_track(duration=6.0)
        self.intro_item = self.make_dedication_item(self.log, 1, self.intro_track,
                                                    played_at=now - timedelta(seconds=2))
        self.song_track = self.make_track(title="Requested Song")
        self.song_item = self.make_item(self.log, 2, track=self.song_track)
        self.req = self.make_request(self.song_track, status="scheduled", log_item=self.song_item,
                                     scheduled_at=now, intro_track=self.intro_track,
                                     intro_log_item=self.intro_item)

    @staticmethod
    def deck(item, position, category, **extra):
        return {"track_id": item.track_id, "log_item_id": item.id, "position": position,
                "category": category, "paused": False, **extra}

    def write_legacy_state(self, decks, *, age=1.0, session_id="previous-engine-session"):
        """r0098 deck fields, no "resume" record -- the format these tests
        always exercised."""
        self.engine_state_path.write_text(json.dumps({
            "transport": "STOPPED", "timestamp": time.time() - age,
            "engine_session_id": session_id, "log_id": self.log.id, "decks": decks,
        }), encoding="utf-8")

    def write_resume_record(self, item, saved_position, *, actually_playing=True, playlist_log_id=None):
        self.engine_state_path.write_text(json.dumps({
            "transport": "PLAYING", "timestamp": time.time() - 0.5,
            "engine_session_id": "previous-engine-session", "log_id": self.log.id,
            "queue_resume_cursor": item.position + 1, "queue_resume_next_log_item_id": self.song_item.id,
            "decks": {},
            "resume": {
                "version": eng_module.RESUME_STATE_VERSION, "session_id": "previous-engine-session",
                "actually_playing": actually_playing,
                "playlist_log_id": playlist_log_id if playlist_log_id is not None else item.playlist_log_id,
                "log_item_id": item.id, "log_position": item.position, "track_id": item.track_id,
                "slot": "B", "deck_generation": 3, "saved_position": saved_position,
            },
        }), encoding="utf-8")

    def read_hint(self):
        stand_in = make_engine_stand_in()
        stand_in._engine_session_id = "new-engine-session"
        eng_module.PlaybackEngine._read_resume_hint(stand_in)
        return stand_in

    def test_dedication_deck_below_five_seconds_still_considered(self):
        self.write_legacy_state({"A": None, "B": self.deck(self.intro_item, 1.2, "Dedications")})

        hint = self.read_hint()._resume_hint

        self.assertIsNotNone(hint)
        self.assertEqual((hint["log_item_id"], hint["track_id"], hint["playlist_log_id"]),
                         (self.intro_item.id, self.intro_track.id, self.log.id))
        self.assertEqual((hint["saved_position"], hint["position"]), (1.2, 0.95))  # 0.25 s replay overlap
        self.assertEqual(hint["slot"], "B")
        self.assertEqual((hint["queue"]["playlist_log_id"], hint["queue"]["source"]),
                         (self.log.id, "legacy_r0098"))

    def test_dedication_deck_wins_over_older_longer_music_deck(self):
        self.write_legacy_state({
            "A": self.deck(self.music_item, 180.0, "Music"),
            "B": self.deck(self.intro_item, 2.0, "Dedications"),
        })

        hint = self.read_hint()._resume_hint

        self.assertIsNotNone(hint)
        self.assertEqual((hint["log_item_id"], hint["track_id"]), (self.intro_item.id, self.intro_track.id))
        self.assertEqual(hint["position"], 1.75)

    def test_the_category_label_never_promotes_an_older_dedication_deck(self):
        # The intro handed off to its song: the newer song wins, as pinned by
        # test_a_dedication_intro_outgoing_does_not_beat_its_incoming_song.
        LogItem.objects.filter(id=self.song_item.id).update(played_at=timezone.now() - timedelta(seconds=1))
        self.write_legacy_state({
            "A": self.deck(self.intro_item, 5.5, "Dedications"),
            "B": self.deck(self.song_item, 1.0, "Music"),
        })

        self.assertEqual(self.read_hint()._resume_hint["log_item_id"], self.song_item.id)

    def test_an_unaired_dedication_deck_never_wins_on_its_category_label(self):
        LogItem.objects.filter(id=self.intro_item.id).update(played_at=None)
        self.write_legacy_state({
            "A": self.deck(self.music_item, 180.0, "Music"),
            "B": self.deck(self.intro_item, 1.0, "Dedications"),
        })

        self.assertEqual(self.read_hint()._resume_hint["log_item_id"], self.music_item.id)

    def test_a_music_deck_below_five_seconds_is_resumed_on_the_same_evidence(self):
        # Replaces the pre-r0099 "non-dedication under 5 s is excluded" rule:
        # no floor exists for any category (see
        # test_r0098_legacy_under_five_second_snapshot_bootstraps_upgrade).
        LogItem.objects.filter(id=self.music_item.id).update(played_at=timezone.now() - timedelta(seconds=3))
        LogItem.objects.filter(id=self.intro_item.id).update(played_at=None)
        self.write_legacy_state({"A": self.deck(self.music_item, 3.0, "Music"), "B": None})

        hint = self.read_hint()._resume_hint

        self.assertEqual(hint["log_item_id"], self.music_item.id)
        self.assertEqual(hint["position"], 2.75)

    def test_a_music_deck_below_five_seconds_without_air_evidence_is_refused(self):
        LogItem.objects.filter(id=self.music_item.id).update(played_at=None)
        LogItem.objects.filter(id=self.intro_item.id).update(played_at=None)
        self.write_legacy_state({"A": self.deck(self.music_item, 3.0, "Music"), "B": None})

        self.assertIsNone(self.read_hint()._resume_hint)

    def test_the_former_invented_ids_are_refused(self):
        # The exact snapshot these tests used to write: nothing in the
        # database backs it, so it can never authorize a resume.
        self.write_legacy_state({
            "A": None, "B": {"track_id": 303, "log_item_id": 6000, "position": 1.2, "category": "Dedications"},
        })

        self.assertIsNone(self.read_hint()._resume_hint)

    def test_a_dedication_intro_without_database_proof_is_refused(self):
        intro_deck = self.deck(self.intro_item, 1.2, "Dedications")
        intro_path = Path(self.intro_track.filepath)
        cases = [
            ("no played_at", lambda: LogItem.objects.filter(id=self.intro_item.id).update(played_at=None),
             lambda: LogItem.objects.filter(id=self.intro_item.id).update(played_at=self.intro_item.played_at),
             {}),
            ("log not approved", lambda: PlaylistLog.objects.filter(id=self.log.id).update(status="draft"),
             lambda: PlaylistLog.objects.filter(id=self.log.id).update(status="approved"), {}),
            ("media missing", intro_path.unlink, intro_path.touch, {}),
            ("track mismatch", None, None, {"deck": {**intro_deck, "track_id": self.song_track.id}}),
            ("paused deck", None, None, {"deck": {**intro_deck, "paused": True}}),
            ("stale snapshot", None, None, {"age": eng_module.RESUME_STATE_MAX_AGE_SECONDS + 5}),
            ("future snapshot", None, None, {"age": -10.0}),
            ("same session", None, None, {"session_id": "new-engine-session"}),
        ]
        for label, break_it, restore, options in cases:
            with self.subTest(label):
                if break_it:
                    break_it()
                try:
                    self.write_legacy_state({"A": None, "B": options.get("deck", intro_deck)},
                                            age=options.get("age", 1.0),
                                            session_id=options.get("session_id", "previous-engine-session"))
                    self.assertIsNone(self.read_hint()._resume_hint)
                finally:
                    if restore:
                        restore()
        # Control: the restored fixture is accepted again.
        self.write_legacy_state({"A": None, "B": intro_deck})
        self.assertEqual(self.read_hint()._resume_hint["log_item_id"], self.intro_item.id)

    def test_the_current_resume_record_gets_the_same_validation(self):
        self.write_resume_record(self.intro_item, 1.2)
        hint = self.read_hint()._resume_hint
        self.assertEqual((hint["log_item_id"], hint["position"]), (self.intro_item.id, 0.95))
        self.assertEqual(hint["queue"]["source"], "snapshot")

        self.write_resume_record(self.intro_item, 1.2, actually_playing=False)
        self.assertIsNone(self.read_hint()._resume_hint)
        self.write_resume_record(self.intro_item, 1.2, playlist_log_id=self.log.id + 1000)
        self.assertIsNone(self.read_hint()._resume_hint)
        LogItem.objects.filter(id=self.intro_item.id).update(played_at=None)
        self.write_resume_record(self.intro_item, 1.2)
        self.assertIsNone(self.read_hint()._resume_hint)

    def resumed_engine(self):
        """The real startup order after the hint: install the occurrence,
        then restore the dedication pairing (PlaybackEngine.start)."""
        self.write_legacy_state({"A": None, "B": self.deck(self.intro_item, 1.2, "Dedications")})
        stand_in = self.read_hint()
        stand_in.current_log = self.log
        stand_in.log_items = list(LogItem.objects.filter(playlist_log=self.log).order_by("position"))
        stand_in._queue_cursor = 2  # the loader's first-unplayed cursor: the song
        stand_in._roll_over_to_next_hour = lambda: False
        eng_module.PlaybackEngine._install_resume_occurrence(stand_in)
        eng_module.PlaybackEngine._restore_dedication_sequence_from_resume_hint(stand_in)
        return stand_in

    def handed_out(self, stand_in, count=3):
        return [eng_module.PlaybackEngine._next_queue_item(stand_in) for _ in range(count)]

    def test_the_resumed_intro_and_its_song_each_air_exactly_once(self):
        stand_in = self.resumed_engine()
        self.assertEqual(stand_in._resume_item.id, self.intro_item.id)
        self.assertEqual([i.id for i in stand_in._forced_next_items], [self.intro_item.id, self.song_item.id])

        handed = self.handed_out(stand_in)

        self.assertEqual([(item.id if item else None, forced) for item, forced in handed],
                         [(self.intro_item.id, True), (self.song_item.id, True), (None, False)])
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, "scheduled")  # air start, not hand-out, fulfills
        self.assertFalse(PlayEvent.objects.exists())

    def test_a_poison_guarded_resumed_intro_is_dropped_and_its_song_still_plays_once(self):
        stand_in = self.resumed_engine()
        stand_in._poison_skip_identities = {(self.log.id, self.intro_item.id)}

        handed = self.handed_out(stand_in)

        self.assertEqual([(item.id if item else None, forced) for item, forced in handed],
                         [(self.song_item.id, True), (None, False), (None, False)])


# ---------------------------------------------------------------------
# 15. Forced-only startup gate (static check -- start() drives real
# GStreamer pipeline construction, not practical to run live here)
# ---------------------------------------------------------------------
class DedicationStartupGateTests(TransactionTestCase):
    def test_start_gate_considers_forced_items(self):
        src = inspect.getsource(eng_module.PlaybackEngine.start)
        self.assertIn("_restore_dedication_sequence_from_resume_hint", src)
        self.assertIn("if not self.log_items and not self._forced_next_items:", src)


# ---------------------------------------------------------------------
# 16. VoiceTrack precedence -- dedication supersedes incoming intro VT;
# outgoing outro VT still fires first
# ---------------------------------------------------------------------
class DedicationVoiceTrackTests(DedicationFixtureMixin, TransactionTestCase):
    """Roadmap 2.25 B3-B6: the r0144 entry is deleted; the
    same two guarantees are now made by the claim-time decision (D14) and the
    independent outgoing side."""

    def _wav(self, name):
        # VoiceTrack.save() reads the duration from the file (an empty
        # placeholder has none and is, correctly, never eligible).
        import wave
        path = Path(self._tmpdir.name) / name
        with wave.open(str(path), "wb") as out:
            out.setnchannels(2)
            out.setsampwidth(2)
            out.setframerate(44100)
            out.writeframes(b"\x00\x00\x00\x00" * 44100)
        return path

    def test_incoming_vt_suppressed_when_dedication_pending(self):
        from library.services import vt_transition as vtt
        log = self.make_log(date(2027, 5, 7), 5)
        song_track = self.make_track(title="Song")
        song_item = self.make_item(log, 0, track=song_track)
        intro_track = self.make_dedication_track()
        self.make_request(song_track, status="scheduled", log_item=song_item, intro_track=intro_track)
        intro_item = self.make_dedication_item(log, 1, intro_track)

        vt_path = self._wav("intro-vt.wav")
        VoiceTrack.objects.create(track=song_track, position="intro", filepath=str(vt_path), gain_db=0.0)

        stand_in = make_engine_stand_in()
        stand_in._vtt_lookup_inline = True      # 2.25 B6: the lookup served synchronously here
        live = vtt.LiveContext()
        automatic = vtt.StartKind.AUTOMATIC
        # The spliced dedication intro and its forced follow-up (the song) are protected speech paths.
        self.assertEqual(stand_in._vtt_item_role(intro_item), vtt.ItemRole.DEDICATION_INTRO)
        followup_role = stand_in._vtt_item_role(song_item, is_forced=True)
        self.assertEqual(followup_role, vtt.ItemRole.DEDICATION_FOLLOWUP)
        side, _media = stand_in._vtt_intro_decision(song_item, followup_role, False, live, automatic)
        self.assertFalse(side.eligible)
        self.assertEqual(side.reason, vtt.Reason.PROTECTED_DEDICATION)
        # Control: the same song as an ordinary automatic occurrence keeps its intro VT.
        side, _media = stand_in._vtt_intro_decision(song_item, vtt.ItemRole.ORDINARY, False, live, automatic)
        self.assertTrue(side.eligible, side.reason)

    def test_outgoing_vt_still_fires_first_despite_pending_dedication(self):
        from library.services import vt_transition as vtt
        log = self.make_log(date(2027, 5, 7), 6)
        song_track = self.make_track(title="Song2")
        song_item = self.make_item(log, 0, track=song_track)
        intro_track = self.make_dedication_track()
        self.make_request(song_track, status="scheduled", log_item=song_item, intro_track=intro_track)

        outgoing_track = self.make_track(title="Outgoing2")
        outgoing_vt_path = self._wav("outro-vt.wav")
        VoiceTrack.objects.create(track=outgoing_track, position="outro", filepath=str(outgoing_vt_path),
                                  gain_db=0.0)

        stand_in = make_engine_stand_in()
        recording, path, _gain = stand_in._vtt_lookup_voicetrack(outgoing_track, "outro")
        self.assertEqual(path, str(outgoing_vt_path))
        markers = vtt.Markers(duration=200.0, next_start=190.0, outro_starts=180.0)
        side = vtt.outro_eligibility(vtt.OutroFacts(recording=recording, markers=markers), vtt.LiveContext())
        self.assertTrue(side.eligible, "the incoming's pending dedication has no bearing on the outgoing side")


# ---------------------------------------------------------------------
# 18, 22, 25. Restart recovery -- resume-hint reconstruction across an
# hour boundary, ordinary-cursor-walk restoration surviving a
# subsequent rollover, and fail-safe behavior when either lookup fails
# ---------------------------------------------------------------------
class DedicationRestartRecoveryTests(DedicationFixtureMixin, TransactionTestCase):
    def test_resume_hint_restores_both_intro_and_song_across_hour_boundary(self):
        old_log = self.make_log(date(2027, 5, 8), 5)  # wall clock has since moved to hour 6
        track = self.make_track()
        song_item = self.make_item(old_log, 1, track=track)
        intro_track = self.make_dedication_track()
        intro_item = self.make_dedication_item(old_log, 0, intro_track)
        self.make_request(track, status="scheduled", log_item=song_item,
                           intro_track=intro_track, intro_log_item=intro_item)

        stand_in = make_engine_stand_in()
        stand_in._resume_hint = {"track_id": intro_track.id, "position": 2.0, "log_item_id": intro_item.id}

        eng_module.PlaybackEngine._restore_dedication_sequence_from_resume_hint(stand_in)

        self.assertEqual([i.id for i in stand_in._forced_next_items], [intro_item.id, song_item.id])

    def test_resume_hint_restore_noop_when_no_hint(self):
        stand_in = make_engine_stand_in()
        stand_in._resume_hint = None
        eng_module.PlaybackEngine._restore_dedication_sequence_from_resume_hint(stand_in)
        self.assertEqual(stand_in._forced_next_items, [])

    def test_resume_hint_restore_noop_when_no_matching_request(self):
        stand_in = make_engine_stand_in()
        stand_in._resume_hint = {"track_id": 999, "position": 2.0, "log_item_id": 424242}
        eng_module.PlaybackEngine._restore_dedication_sequence_from_resume_hint(stand_in)
        self.assertEqual(stand_in._forced_next_items, [])

    def test_resume_hint_restore_never_raises_on_query_failure(self):
        stand_in = make_engine_stand_in()
        stand_in._resume_hint = {"track_id": 1, "position": 2.0, "log_item_id": 555}
        with patch.object(eng_module.SongRequest.objects, "filter", side_effect=RuntimeError("db down")):
            eng_module.PlaybackEngine._restore_dedication_sequence_from_resume_hint(stand_in)  # must not raise
        self.assertEqual(stand_in._forced_next_items, [])

    def test_an_intro_does_not_air_when_its_song_is_on_hold(self):
        from library.tests.test_media_holds import hold, release
        log = self.make_log(date(2027, 5, 9), 7)
        track = self.make_track()
        song_item = self.make_item(log, 1, track=track)
        intro_track = self.make_dedication_track()
        intro_item = self.make_dedication_item(log, 0, intro_track)
        self.make_request(track, status="scheduled", log_item=song_item, intro_track=intro_track, intro_log_item=intro_item)
        stand_in = self.make_engine_stand_in(current_log=log, log_items=[intro_item, song_item])
        stand_in._mark_holds = eng_module.PlaybackEngine._mark_holds.__get__(stand_in)
        hold(track)
        self.assertFalse(eng_module.PlaybackEngine._restore_followup_for_intro(stand_in, intro_item))
        release(track)
        self.assertTrue(eng_module.PlaybackEngine._restore_followup_for_intro(stand_in, intro_item))

    def test_ordinary_cursor_walk_restoration_survives_subsequent_rollover(self):
        """Covers the round-7 regression: a crash after the splice
        commits but before the intro's own deck is ever created has no
        relevant resume hint at all -- the intro is reached purely
        through the ordinary (non-forced) cursor walk on restart."""
        log = self.make_log(date(2027, 5, 8), 7)
        track = self.make_track()
        song_item = self.make_item(log, 1, track=track)
        intro_track = self.make_dedication_track()
        intro_item = self.make_dedication_item(log, 0, intro_track)
        self.make_request(track, status="scheduled", log_item=song_item,
                           intro_track=intro_track, intro_log_item=intro_item)

        stand_in = self.make_engine_stand_in(current_log=log, log_items=[intro_item, song_item])
        stand_in._queue_cursor = 0
        stand_in._resume_hint = None

        fetched_intro, is_forced = eng_module.PlaybackEngine._next_queue_item(stand_in)
        self.assertEqual(fetched_intro.id, intro_item.id)
        self.assertFalse(is_forced)

        restored = eng_module.PlaybackEngine._restore_followup_for_intro(stand_in, fetched_intro)
        self.assertTrue(restored)
        self.assertEqual([i.id for i in stand_in._forced_next_items], [song_item.id])

        # Rollover to an entirely new hour -- the forced song must
        # still come back next regardless.
        new_log = self.make_log(date(2027, 5, 8), 8)
        stand_in.current_log = new_log
        stand_in.log_items = []
        stand_in._queue_cursor = 0

        next_item, is_forced2 = eng_module.PlaybackEngine._next_queue_item(stand_in)
        self.assertEqual(next_item.id, song_item.id)
        self.assertTrue(is_forced2)

    def test_restore_followup_returns_false_on_query_exception(self):
        stand_in = make_engine_stand_in()
        fake_intro_item = MagicMock(id=999)

        with patch.object(eng_module.SongRequest.objects, "filter", side_effect=RuntimeError("db down")):
            result = eng_module.PlaybackEngine._restore_followup_for_intro(stand_in, fake_intro_item)

        self.assertFalse(result)
        self.assertEqual(stand_in._forced_next_items, [])

    def test_restore_followup_returns_false_when_no_matching_request(self):
        log = self.make_log(date(2027, 5, 8), 9)
        intro_track = self.make_dedication_track()
        intro_item = self.make_dedication_item(log, 0, intro_track)
        # No SongRequest references this intro_item at all.

        stand_in = make_engine_stand_in()
        result = eng_module.PlaybackEngine._restore_followup_for_intro(stand_in, intro_item)

        self.assertFalse(result)

    def test_restore_followup_returns_false_when_song_file_missing(self):
        """Regression: confirming the SongRequest row exists isn't
        enough -- the paired song must actually be playable, or an
        intro could air with no playable song behind it (the row
        exists, is correctly paired, but the Track's file is gone from
        disk)."""
        log = self.make_log(date(2027, 5, 8), 10)
        missing_path = str(Path(self._tmpdir.name) / "missing-song.mp3")
        track = self.make_track(filepath=missing_path)
        song_item = self.make_item(log, 1, track=track)
        intro_track = self.make_dedication_track()
        intro_item = self.make_dedication_item(log, 0, intro_track)
        self.make_request(track, status="scheduled", log_item=song_item,
                           intro_track=intro_track, intro_log_item=intro_item)

        stand_in = make_engine_stand_in()
        result = eng_module.PlaybackEngine._restore_followup_for_intro(stand_in, intro_item)

        self.assertFalse(result, "an unplayable paired song must not protect the intro")
        self.assertEqual(stand_in._forced_next_items, [])

    def test_missing_song_file_intro_skipped_never_reaches_create_deck(self):
        """Same scenario as above, exercised through the real
        _start_next_track call site (unmocked _restore_followup_for_intro)
        -- the intro must be skipped entirely, never handed to
        _create_deck, rather than airing with no playable song behind it."""
        log = self.make_log(date(2027, 5, 8), 11)
        missing_path = str(Path(self._tmpdir.name) / "missing-song-2.mp3")
        track = self.make_track(filepath=missing_path)
        song_item = self.make_item(log, 1, track=track)
        intro_track = self.make_dedication_track()
        intro_item = self.make_dedication_item(log, 0, intro_track)
        self.make_request(track, status="scheduled", log_item=song_item,
                           intro_track=intro_track, intro_log_item=intro_item)

        stand_in = make_engine_stand_in()
        stand_in._next_queue_item = MagicMock(side_effect=[(intro_item, False), (None, False)])
        stand_in._create_deck = MagicMock(return_value=MagicMock())
        stand_in._on_log_exhausted = MagicMock()

        with patch.object(eng_module, "maybe_schedule_song_request", side_effect=lambda li: li):
            eng_module.PlaybackEngine._start_next_track(stand_in, slot="A")

        stand_in._create_deck.assert_not_called()
        stand_in._on_log_exhausted.assert_called_once_with("A")

    def test_start_next_track_skips_unpaired_intro_via_synchronous_recursion(self):
        stand_in = make_engine_stand_in()
        dedication_category = Category.objects.get(code="Dedications")
        intro_item = MagicMock(id=1, category_id=dedication_category.id)
        intro_item.category = dedication_category
        next_song_item = MagicMock(id=2, category_id=None)

        stand_in._next_queue_item = MagicMock(side_effect=[(intro_item, False), (next_song_item, False)])
        stand_in._restore_followup_for_intro = MagicMock(return_value=False)
        stand_in._create_deck = MagicMock(return_value=MagicMock())
        stand_in._on_log_exhausted = MagicMock()

        with patch.object(eng_module, "maybe_schedule_song_request", side_effect=lambda li: li):
            eng_module.PlaybackEngine._start_next_track(stand_in, slot="A")

        stand_in._restore_followup_for_intro.assert_called_once_with(intro_item)
        stand_in._create_deck.assert_called_once_with("A", next_song_item)
