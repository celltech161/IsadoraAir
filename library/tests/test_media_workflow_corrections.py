"""The analyzer's lock, requests for a complete analysis, conversion in place and replaced audio (docs/media_workflows/README.md).

Generated audio in per-test folders, real decoding, a real journal and real kills. No station media, database, lock or service."""
import os
import shutil
import signal
import time
from collections import namedtuple
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.db import DatabaseError, connection, connections
from django.test import TransactionTestCase
from django.utils import timezone
from mutagen.flac import FLAC

from library.management.commands import analyze_tracks
from library.models import MediaPublicationReceipt, MediaReview, Track, TrackAnalysisJob, UploadItem
from library.services import (analysis_jobs, audio_identity, cue_markers, flac_conversion, library_duplicate_resolution, media_analysis,
                              media_publication, media_review, stereo_analysis, waveform_cache)
from library.tests import media_integrity_fixtures
from library.tests.test_analyzer_admission import _Lock
from library.tests.test_flac_conversion import _Conversions
from library.tests.test_import_analysis import _Import
from library.tests.test_library_registration import _Registration
from library.tests.test_upload_history import _History
from library.tests.test_waveform_integrity_package_b import _audio
from library.tests.test_waveform_refresh import _Refresh


def idle_engine():
    """The playout engine runs and has nothing loaded."""
    return patch.object(library_duplicate_resolution, "_engine_state", side_effect=lambda: (
        {"timestamp": time.time(), "decks": {"A": None, "B": None}, "queue": [], "log_id": None}, ""))


LOCKED = {"protection": "locked", "source": "operator"}


class Killed(BaseException):
    pass


# ------------------------------------------------------------------ B2: the analyzer's lock

class _Locked(_Lock, _Import):
    def setUp(self):
        super().setUp()
        self.updater()

    def approve(self, track, **values):
        return _Import.lock(self, track, **values)

    def command(self, *args):
        said = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("import_songs", str(self.media), *args, stdout=said, stderr=said)
        return said.getvalue()

    def during_analysis(self, act):
        """``act()`` while the first file is decoded."""
        real, done = stereo_analysis.analyze, []

        def analyze(*args, **kwargs):
            if not done:
                done.append(True)
                act()
            return real(*args, **kwargs)
        return patch.object(stereo_analysis, "analyze", side_effect=analyze)


class ImportAdmissionTests(_Locked):
    def test_an_update_sees_the_lock_while_a_file_is_analyzed_and_gets_in_between_two(self):
        self.put("a.flac")
        self.put("b.flac")
        seen = []

        def update_begins():
            seen.append(self.lock_is_free())
            self.hold.touch()
        with self.during_analysis(update_begins):
            said = self.command()
        self.assertEqual(seen, [False])
        self.assertTrue(self.lock_is_free())
        self.assertIn("An update holds the analyzer", said)
        self.assertEqual(sorted(t.next_start_seconds is not None for t in Track.objects.all()), [False, True])
        self.hold.unlink()
        self.run_worker()                                            # what waited is done afterwards
        self.assertFalse(Track.objects.filter(next_start_seconds=None).exists())

    def test_a_hold_placed_after_the_look_is_respected(self):
        from library.services import analyzer_admission
        self.put()
        with patch.object(analyzer_admission, "held", side_effect=[False] + [True] * 20):
            self.command()
        self.assertIsNone(Track.objects.get().next_start_seconds)
        self.assertFalse(list(self.waves.glob("*.json")))

    def test_another_analyzer_at_work(self):
        import fcntl
        self.put()
        damaged = self.put("damaged.flac")
        damaged.write_bytes(damaged.read_bytes()[:20000])
        with open(self.lock, "rb") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            self.command()
        self.assertEqual([t.filename for t in Track.objects.all()], ["song.flac"])        # validated all the same
        self.assertIsNone(Track.objects.get().next_start_seconds)
        self.run_worker()
        self.assertIsNotNone(Track.objects.get().next_start_seconds)

    def test_an_analyzer_refused_meanwhile_is_started_again(self):
        old = self.track("WAVETEST/old.flac")
        self.put()

        def asked_and_refused():
            self.post(old)
            self.run_worker()
            self.assertEqual(self.job(old).state, "pending")
        with self.during_analysis(asked_and_refused):
            self.command()
        self.assertTrue(self.wake.exists())

    def test_nothing_is_published_without_the_lock(self):
        track = self.imported("song.flac")
        with self.assertRaisesMessage(RuntimeError, "lock"):
            media_analysis.apply(track.pk, media_analysis.measure(track.filepath))


class ConversionAdmissionTests(_Lock, _Conversions):
    def setUp(self):
        super().setUp()
        self.updater()

    def test_held_or_busy(self):
        import fcntl
        track = self.wav()
        before = self.row(track)
        self.hold.touch()
        self.assertIn("An update holds the analyzer", self.run_command())
        self.hold.unlink()
        with open(self.lock, "rb") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            self.assertIn("not converted", self.run_command())
        self.nothing_happened(track, before)
        self.run_command()
        self.assertTrue(self.flac().ready2air)

    def test_the_lock_outlasts_a_lost_database_connection(self):
        self.wav()
        from library.services import analyzer_admission
        real, seen = flac_conversion.encode, []

        def encode(*args, **kwargs):
            seen.append(self.lock_is_free())
            connection.close()
            Track.objects.count()                                    # a new connection
            seen.append(self.lock_is_free())
            return real(*args, **kwargs)
        with patch.object(flac_conversion, "encode", side_effect=encode), analyzer_admission.admitted():
            flac_conversion.convert(Track.objects.select_related("artist", "album", "genre").get(), "Band", "Tune")
        self.assertEqual(seen, [False, False])
        self.assertEqual(Track.objects.filter(format="flac").count(), 1)
        self.assertTrue(self.lock_is_free())


# ------------------------------------------------------------------ B3: a complete analysis that somebody needs

class FullAnalysisTests(_Lock, _Refresh):
    def setUp(self):
        super().setUp()
        self.updater()

    def locked(self):
        return self.old()                                            # its Next Start is locked

    def asked(self, track):
        """Reanalyze Track, with the locked Next Start released."""
        response = self.post(track, override=["next_start_seconds"], confirm=True, cue_marker_revision=track.cue_marker_revision)
        self.assertEqual(response.status_code, 202, response.content)
        return self.job(track)

    def values(self, track):
        job = self.job(track)
        return job.refresh_only, job.override, job.override_revision, job.origin, job.requested_by_id

    def fail_for_good(self, track):
        with self.failing("unreadable"):
            self.run_worker()
            self.due_now(track)
            self.run_worker()
        self.assertEqual(self.job(track).state, "failed")

    def test_a_running_one_that_fails_is_tried_again_as_what_it_was(self):
        track = self.locked()
        self.asked(track)
        wanted, claimed = self.values(track), analysis_jobs.claim()
        self.ask_refresh(track)
        self.assertEqual((self.values(track), self.job(track).state, self.job(track).request_serial),
                         (wanted, "running", claimed.request_serial))
        analysis_jobs.finish_failure(claimed, "unreadable", "simulated", source=claimed.source, config=claimed.configuration)
        self.assertEqual((self.values(track), self.job(track).state), (wanted, "retry"))
        self.due_now(track)
        self.run_worker()
        self.assertIn("next_start_seconds", self.result(track)["cue_markers"]["overridden"])

    def test_one_interrupted_while_running(self):
        track = self.locked()
        self.asked(track)
        wanted = self.values(track)
        analysis_jobs.claim()                                        # the analyzer was killed here
        self.ask_refresh(track)
        self.run_worker()
        self.assertEqual((self.values(track), self.job(track).state), (wanted, "completed"))
        self.assertNotIn("refresh", self.result(track))

    def test_a_running_refresh_and_a_newer_complete_request(self):
        track = self.locked()
        self.ask_refresh(track)
        claimed = analysis_jobs.claim()
        self.asked(track)
        wanted = self.values(track)
        self.ask_refresh(track)
        self.assertEqual(self.values(track), wanted)
        analysis_jobs.finish_success(claimed, source=claimed.source, config=claimed.configuration, result={"refresh": "refreshed"})
        self.assertEqual((self.values(track), self.job(track).state), (wanted, "pending"))

    def test_waiting_and_retry(self):
        track = self.locked()
        self.asked(track)
        wanted = self.values(track)
        self.ask_refresh(track)
        self.assertEqual(self.values(track), wanted)
        with self.failing("unreadable"):
            self.run_worker()
        self.assertEqual(self.job(track).state, "retry")
        self.ask_refresh(track)
        self.assertEqual(self.values(track), wanted)

    def test_a_failed_one_is_there_again_after_the_refresh(self):
        track = self.locked()
        self.asked(track)
        self.fail_for_good(track)
        before, wanted = self.job(track), self.values(track)
        self.ask_refresh(track)
        self.assertTrue(self.job(track).refresh_only)
        self.run_worker()
        job = self.job(track)
        self.assertEqual(self.verdict(track).status, waveform_cache.TRUSTED)               # the refresh was made
        self.assertEqual((job.state, job.error_code, job.reason, self.values(track)), ("failed", before.error_code, before.reason, wanted))
        self.assertEqual(self.result(track)["refresh"], "refreshed")
        self.assertIsNone(job.outstanding)
        self.asked(track)                                            # a complete one ends it
        self.run_worker()
        self.assertEqual((self.job(track).state, self.job(track).refresh_only), ("completed", False))

    def test_a_refresh_that_fails_or_is_interrupted_after_it(self):
        track = self.locked()
        self.asked(track)
        self.fail_for_good(track)
        before, wanted = self.job(track), self.values(track)
        self.ask_refresh(track)
        analysis_jobs.claim()                                        # killed
        self.ask_refresh(track)                                      # and asked for once more
        whole = self.damage(track)
        self.run_worker()
        self.assertEqual((self.job(track).state, self.job(track).error_code, self.values(track)), ("failed", before.error_code, wanted))
        Path(track.filepath).write_bytes(whole)

    def test_a_new_complete_request_during_the_refresh_replaces_the_failed_one(self):
        track = self.locked()
        self.asked(track)
        self.fail_for_good(track)
        self.ask_refresh(track)
        self.post(track)
        self.assertFalse(self.job(track).refresh_only)
        self.assertFalse(self.job(track).outstanding)
        self.run_worker()
        self.assertEqual(self.job(track).state, "completed")

    def test_many_tracks_do_not_answer_a_failed_one_either(self):
        track = self.locked()
        self.asked(track)
        self.fail_for_good(track)
        wanted = self.values(track)
        self.post_census(action="start", kind="refresh", max_files=5, max_minutes=60, track_ids=[track.pk])
        self.run_worker()
        self.assertEqual(self.verdict(track).status, waveform_cache.TRUSTED)
        self.assertEqual((self.job(track).state, self.values(track)), ("failed", wanted))


class ImportAndRequestsTests(_Locked):
    def replaced(self):
        track = self.imported("song.flac")
        self.put(freq=880, seconds=5)
        return track

    def test_an_operators_request_waits_for_the_analyzer(self):
        track = self.lock_marker(self.replaced())
        self.post(track, override=["next_start_seconds"], confirm=True, cue_marker_revision=track.cue_marker_revision)
        before = self.job(track)
        self.command()
        job = self.job(track)
        self.assertEqual((job.state, job.override, job.origin, job.request_serial),
                         ("pending", ["next_start_seconds"], "operator", before.request_serial))
        self.run_worker()
        self.assertEqual(self.job(track).state, "completed")

    def lock_marker(self, track):
        return self.approve(track, next_start_seconds=2.2)

    def test_a_request_made_during_the_import(self):
        track = self.replaced()
        with self.during_analysis(lambda: self.post(track)):
            self.command()
        self.assertEqual((self.job(track).state, self.job(track).origin), ("pending", "operator"))

    def test_the_outer_transaction_decides_about_the_waveform(self):
        track = self.replaced()
        cache, row = self.cache(track).read_bytes(), self.full_row(track)
        real = media_analysis.apply

        def applied_then_killed(*args, **kwargs):
            real(*args, **kwargs)
            raise Killed
        with patch.object(media_analysis, "apply", side_effect=applied_then_killed), self.assertRaises(Killed):
            self.command()
        self.assertEqual((self.cache(track).read_bytes(), self.full_row(track)), (cache, row))
        self.assertEqual([p.name for p in self.waves.iterdir() if p.is_file()], [self.cache(track).name])
        self.command()                                               # and it can be done again
        self.assertEqual(self.verdict(track).status, waveform_cache.TRUSTED)
        self.assertEqual([p.name for p in self.waves.iterdir() if p.is_file()], [self.cache(track).name])


# ------------------------------------------------------------------ B4: admission, and files that were replaced

class StrictAdmissionTests(_Locked):
    def tagged(self, name="tagged.mp3"):
        path = self.put(name)
        path.write_bytes(path.read_bytes() + media_integrity_fixtures.lyrics3v2() + media_integrity_fixtures.id3v1())
        return path

    def test_a_verified_range_is_no_verified_file(self):
        self.tagged()
        said = self.command()
        self.assertIn("not decodable audio", said)
        self.assertFalse(Track.objects.exists())
        self.assertEqual(UploadItem.objects.get().result, "rejected")

    def test_the_answer_does_not_depend_on_who_has_the_lock(self):
        self.tagged()
        self.put("good.flac")
        self.hold.touch()
        self.assertIn("inserted: 1, updated: 0, skipped: 1", self.command())

    def test_an_analysis_that_fails_is_no_damaged_file(self):
        self.put()
        with patch.object(stereo_analysis, "analyze", side_effect=stereo_analysis.AnalysisFailed("simulated", "waveform_failed")):
            self.command()
        self.assertEqual(Track.objects.count(), 1)


class ReplacedAudioTests(_Locked):
    def ready(self, **markers):
        track = self.imported("song.flac")
        Track.objects.filter(pk=track.pk).update(ready2air=True)
        return self.approve(track, **(markers or {"intro_until_seconds": 1.0}))

    def standing(self, track):
        return media_review.describe(track.pk)

    def codes(self, track):
        return [f["code"] for f in self.standing(track)["findings"]]

    def accept(self, track, ready=None):
        seen = self.standing(track)
        media_review.decide(track.pk, "accept", user=self.user, token=seen["token"], reason="listened", ready=ready)

    def test_other_audio_is_not_on_air_until_somebody_has_listened(self):
        track = self.ready()
        self.put(freq=880, seconds=5)
        said = self.command()
        after = Track.objects.get(pk=track.pk)
        self.assertIn("no longer Ready to Air", said)
        self.assertFalse(after.ready2air)
        self.assertEqual(cue_markers.protection_of("intro_until_seconds", self.full_row(after)), "review")
        self.assertIn("other_audio", self.codes(track))
        self.assertIn(track.pk, media_review.matching().values_list("pk", flat=True))
        self.assertIn(track.pk, media_review.matching(finding="other_audio").values_list("pk", flat=True))
        self.accept(track, ready=True)
        self.assertNotIn(track.pk, media_review.matching().values_list("pk", flat=True))
        self.command()                                               # the same file: nothing new to say
        self.assertTrue(Track.objects.get(pk=track.pk).ready2air)

    def test_the_same_audio_keeps_everything(self):
        track = self.ready()
        audio = FLAC(track.filepath)
        audio["title"] = "Another"
        audio.save()
        self.command()
        after = Track.objects.get(pk=track.pk)
        self.assertEqual((after.ready2air, after.title, after.cue_marker_state), (True, "Another", track.cue_marker_state))
        self.assertNotIn(track.pk, media_review.matching().values_list("pk", flat=True))

    def test_other_audio_while_an_update_holds_the_analyzer(self):
        track = self.ready()
        self.put(freq=880, seconds=5)
        self.hold.touch()
        self.command()
        self.assertFalse(Track.objects.get(pk=track.pk).ready2air)
        self.assertIn("other_audio", self.codes(track))
        self.hold.unlink()
        self.run_worker()
        after = Track.objects.get(pk=track.pk)
        self.assertEqual(self.verdict(after).status, waveform_cache.TRUSTED)
        self.assertGreater(after.next_start_seconds, 2.4)
        self.assertEqual(cue_markers.protection_of("intro_until_seconds", self.full_row(after)), "review")   # as new audio
        self.assertFalse(self.job(track).outstanding["other_audio"]["analyze"])                              # once only
        self.assertIn("other_audio", self.codes(track))              # an analysis cannot say which recording was meant
        self.assertFalse(after.ready2air)

    def legacy(self, track):
        import json
        cache = self.cache(track)
        data = json.loads(cache.read_text())
        data.pop("audio_identity")
        cache.write_text(json.dumps(data))

    def test_no_record_of_the_earlier_audio(self):
        track = self.ready()
        self.legacy(track)
        self.command()
        self.assertTrue(Track.objects.get(pk=track.pk).ready2air)    # not known to be other audio
        self.assertIn("audio_unproven", self.codes(track))
        self.assertIn(track.pk, media_review.matching(finding="audio_unproven").values_list("pk", flat=True))

    def test_another_length_and_no_record(self):
        track = self.ready()
        self.legacy(track)
        self.put(seconds=9)
        kept = self.cache(track).read_bytes()
        self.command()
        after = Track.objects.get(pk=track.pk)
        self.assertEqual((after.ready2air, after.intro_until_seconds, self.cache(track).read_bytes()), (False, 1.0, kept))
        self.assertIn("other_audio", self.codes(track))
        self.accept(track, ready=True)
        self.command()                                               # still the file that was accepted
        self.assertTrue(Track.objects.get(pk=track.pk).ready2air)
        audio = FLAC(track.filepath)
        audio["title"] = "Another"
        audio.save()
        self.command()                                               # and with other tags the audio that was accepted
        self.assertTrue(Track.objects.get(pk=track.pk).ready2air)

    def test_a_dry_run_says_and_changes_nothing(self):
        track = self.ready()
        self.put(freq=880, seconds=5)
        self.command("--dry-run")
        self.assertTrue(Track.objects.get(pk=track.pk).ready2air)
        self.assertNotIn("other_audio", self.codes(track))


# ------------------------------------------------------------------ B1: WAV and AIFF in ordinary analysis

class _InPlace(_Lock, _Conversions):
    def setUp(self):
        super().setUp()
        self.updater()
        self.enterContext(idle_engine())

    def analyze(self):
        said = StringIO()
        call_command("analyze_tracks", stdout=said)
        return said.getvalue()

    def job(self, track):
        return TrackAnalysisJob.objects.get(track_id=track.pk)

    def waveform(self, track, text="an earlier waveform"):
        path = self.waves / f"{track.pk}.json"
        path.write_text(text)
        return path

    def nothing_happened(self, track, before):
        if (control := self.lib / media_publication.CONTROL_DIRNAME).exists():
            (control / "staging").mkdir(exist_ok=True)
        super().nothing_happened(track, {**before, "analysis_requested_at": None})


class InPlaceTests(_InPlace):
    def test_the_track_stays_and_gets_an_analyzed_flac(self):
        for number, (codec, bits, rate, channels, end) in enumerate((
                ("pcm_s16le", 16, 44100, 2, "wav"), ("pcm_s24le", 24, 96000, 1, "wav"), ("pcm_s24be", 24, 48000, 2, "aiff"))):
            track = self.wav(f"T{number}.{end}", codec, rate, channels)
            with cue_markers._authorized():
                Track.objects.filter(pk=track.pk).update(intro_until_seconds=1.0, cue_marker_revision=3,
                                                         cue_marker_state={"intro_until_seconds": LOCKED})
            before, audio = self.row(track), audio_identity.compute(track.filepath)
            self.analyze()
            after = self.row(track)
            new = Path(after["filepath"])
            self.assertEqual((new.name, after["format"], after["bit_depth"], after["sample_rate"], after["channels"]),
                             (f"T{number}.flac", "flac", bits, rate, channels))
            self.assertTrue(audio_identity.same_audio(audio, audio_identity.compute(new)))
            self.assertFalse(Path(track.filepath).exists())
            self.assertEqual(waveform_cache.validate(Track.objects.get(pk=track.pk)).status, waveform_cache.TRUSTED)
            for name in ("ready2air", "intro_until_seconds", "title", "artist_id", "category_id", "rotation_weight", "composer", "year"):
                self.assertEqual(after[name], before[name], name)
            self.assertEqual(cue_markers.protection_of("intro_until_seconds", after), "locked")
            self.assertEqual((self.job(track).state, self.job(track).source["path"]), ("completed", str(new)))
            self.assertEqual((FLAC(new)["composer"], FLAC(new)["description"]), (["Someone"], ["kept"]))
        self.settled()

    def test_the_original_outlives_a_failed_analysis(self):
        track = self.wav()
        before, cache = self.row(track), self.waveform(track)
        for where, error in ((waveform_cache, OSError("simulated")), (cue_markers, waveform_cache.PromotionRefused("x", "simulated"))):
            name = "promote" if where is waveform_cache else "apply_calculation"
            with self.subTest(name), patch.object(where, name, side_effect=error):
                self.analyze()
            self.nothing_happened(track, before)
            self.assertEqual(cache.read_text(), "an earlier waveform")
            self.assertEqual(self.job(track).state, "retry")
            TrackAnalysisJob.objects.all().delete()
        self.analyze()
        self.assertEqual(self.flac().pk, track.pk)

    def test_samples_that_a_flac_would_not_keep_are_refused(self):
        for codec in ("pcm_f32le", "pcm_s32le"):
            track = self.wav(codec=codec)
            before = self.row(track)
            self.analyze()
            self.nothing_happened(track, before)
            self.assertEqual((self.job(track).state, self.job(track).error_code), ("failed", "not_convertible"))
            self.assertIn("cannot be kept exactly", self.job(track).reason)
            track.delete()

    def test_refusals_leave_everything(self):
        track = self.wav()
        before, source = self.row(track), Path(track.filepath)
        whole = source.read_bytes()
        real_encode, real_authorize = flac_conversion.encode, media_publication._decode
        usage = namedtuple("usage", "total used free")(1, 1, 1)

        def changed(*args, **kwargs):
            answer = real_authorize(*args, **kwargs)
            source.write_bytes(whole)                                # the same bytes, another file as far as anybody knows
            return answer

        def edited(*args, **kwargs):
            answer = real_authorize(*args, **kwargs)
            Track.objects.filter(pk=track.pk).update(title="Edited meanwhile")
            return answer

        def full(source, target, **kwargs):
            raise flac_conversion.Refused("the conversion failed: No space left on device", "operational")
        cases = {
            "no space": (patch.object(shutil, "disk_usage", return_value=usage), "retry", "operational"),
            "disk full while converting": (patch.object(flac_conversion, "encode", side_effect=full), "retry", "operational"),
            "database": (patch.object(MediaPublicationReceipt.objects, "using", side_effect=DatabaseError("simulated")), "retry", "operational"),
            "other audio": (patch.object(flac_conversion, "encode", side_effect=lambda a, b: (
                lambda r: ({**r[0], "sha256": "0" * 64}, r[1]))(real_encode(a, b))), "retry", "operational"),
        }
        for name, (fault, state, code) in cases.items():
            with self.subTest(name), fault:
                self.analyze()
                self.assertEqual((self.job(track).state, self.job(track).error_code), (state, code), self.job(track).reason)
            self.nothing_happened(track, before)
            TrackAnalysisJob.objects.all().delete()
        with patch.object(media_publication, "_decode", side_effect=changed):
            self.analyze()
        self.assertTrue(source.exists())
        self.assertEqual(self.job(track).error_class, "changed")
        TrackAnalysisJob.objects.all().delete()
        with patch.object(media_publication, "_decode", side_effect=edited):
            self.analyze()
        self.assertEqual((self.job(track).state, FLAC(self.flac().filepath)["title"]), ("completed", ["Edited meanwhile"]))   # tried again

    def test_a_file_that_does_not_decode(self):
        track = self.wav()
        Path(track.filepath).write_bytes(b"RIFF" + bytes(4000))
        before = self.row(track)
        self.analyze()
        self.nothing_happened(track, before)
        self.assertEqual(self.job(track).error_code, "unreadable")

    def test_somebody_elses_flac(self):
        track = self.wav()
        target = Path(track.filepath).with_suffix(".flac")
        target.write_bytes(b"someone else's")
        self.analyze()
        self.assertEqual(self.job(track).error_code, "conversion_blocked")
        target.unlink()
        TrackAnalysisJob.objects.all().delete()
        real = media_publication._decode

        def appears(*args, **kwargs):
            answer = real(*args, **kwargs)
            target.write_bytes(b"someone else's")
            return answer
        with patch.object(media_publication, "_decode", side_effect=appears):
            self.analyze()
        self.assertEqual((target.read_bytes(), Path(track.filepath).exists()), (b"someone else's", True))
        self.assertEqual(self.job(track).state, "retry")

    def test_two_decodes_the_conversion_and_the_proof(self):
        self.wav()
        with patch.object(flac_conversion, "encode", wraps=flac_conversion.encode) as encode, \
                patch.object(stereo_analysis, "analyze", wraps=stereo_analysis.analyze) as analyze, \
                patch.object(audio_identity, "compute_fd", wraps=audio_identity.compute_fd) as compute:
            self.analyze()
        self.assertEqual((encode.call_count, analyze.call_count, compute.call_count), (1, 1, 0))

    def test_a_track_on_a_deck_waits(self):
        track = self.wav()                                           # Ready to Air
        path, before = Path(track.filepath), self.row(track)
        deck = {"track_id": track.pk}
        state = {"timestamp": time.time(), "decks": {"A": deck, "B": None}, "queue": [], "log_id": None}
        with patch.object(library_duplicate_resolution, "_engine_state", side_effect=lambda: (state, "")):
            self.analyze()
            self.assertEqual((self.job(track).state, self.job(track).error_code, path.exists()), ("retry", "on_air", True))
            self.nothing_happened(track, before)
            state["decks"]["A"] = None
            real = media_publication._decode

            def loaded_meanwhile(*args, **kwargs):
                state["decks"]["B"] = deck
                return real(*args, **kwargs)
            TrackAnalysisJob.objects.update(next_attempt_at=timezone.now())
            with patch.object(media_publication, "_decode", side_effect=loaded_meanwhile):
                self.analyze()
            self.assertEqual((self.job(track).error_code, path.exists()), ("on_air", True))
            state["decks"]["B"] = None
            TrackAnalysisJob.objects.update(next_attempt_at=timezone.now())
            self.analyze()
        self.assertEqual((self.job(track).state, path.exists(), self.flac().pk), ("completed", False, track.pk))

    def test_without_the_engines_state_only_new_tracks_are_converted(self):
        track = self.wav()                                           # Ready to Air
        unknown = patch.object(library_duplicate_resolution, "_engine_state", return_value=(None, "simulated"))
        with unknown:
            self.analyze()
            self.assertEqual((self.job(track).error_code, Path(track.filepath).exists()), ("on_air", True))
            TrackAnalysisJob.objects.all().delete()
            Track.objects.filter(pk=track.pk).update(ready2air=False)
            self.analyze()
        self.assertFalse(Path(track.filepath).exists())

    def test_holds_and_decisions_stay(self):
        from django.contrib.auth.models import User
        user = User.objects.create_superuser("op", "op@example.invalid", "pw")
        track = self.wav()
        seen = media_review.describe(track.pk)
        media_review.decide(track.pk, "hold", user=user, token=seen["token"], reason="wrong mix", need="replace")
        self.analyze()
        self.assertTrue(media_review.held_among([track.pk]))
        self.assertEqual(MediaReview.objects.get(current=True).track_id, track.pk)

    def test_sync_track_file_converts_or_leaves_it_to_the_analyzer(self):
        track = self.wav()
        path = Path(track.filepath)
        track.delete()
        self.hold.touch()
        try:
            call_command("sync_track_file", str(path), stdout=StringIO(), stderr=StringIO())
        except Exception:  # noqa: BLE001 -- it says that the analysis was not made
            pass
        self.assertTrue(path.exists())
        self.hold.unlink()
        self.analyze()
        self.assertFalse(path.exists())
        self.assertIsNotNone(self.flac().next_start_seconds)

    def test_a_request_made_during_the_conversion_is_not_used_up(self):
        track = self.wav()
        real, when = flac_conversion.encode, timezone.now()

        def asked(*args, **kwargs):
            Track.objects.filter(pk=track.pk).update(analysis_requested_at=when)
            return real(*args, **kwargs)
        row = (track.pk, track.filepath, track.filename, 4.0, track.title, track.artist.name, "")
        with patch.object(flac_conversion, "encode", side_effect=asked):
            self.assertTrue(analyze_tracks.analyze_one_track(row, (8000, 0.05, 800, -30.0, -30.0, 0.1), self.waves, True))
        self.assertEqual(self.row(track)["analysis_requested_at"], when)


class LegacyInPlaceTests(InPlaceTests):
    backend = "legacy"

    def test_two_decodes_the_conversion_and_the_proof(self):
        self.skipTest("legacy analysis has decodes of its own")


class UploadedWavTests(_Lock, _History):
    """Browser upload, and registration from Library Reconciliation: the analysis converts them like any other Track."""

    def convert(self, track):
        source = Path(track.filepath)
        whole = source.read_bytes()
        with patch.object(shutil, "disk_usage", return_value=namedtuple("usage", "total used free")(1, 1, 1)):
            self.run_worker()
        self.assertEqual((source.read_bytes(), Track.objects.get(pk=track.pk).filepath), (whole, str(source)))
        self.assertFalse(source.with_suffix(".flac").exists())
        self.due_now(track)
        self.run_worker()
        after = Track.objects.get(pk=track.pk)
        self.assertEqual((after.filepath, after.ready2air, source.exists()), (str(source.with_suffix(".flac")), False, False))
        self.assertEqual(self.verdict(after).status, waveform_cache.TRUSTED)

    def test_a_browser_upload(self):
        self.updater()
        self.convert(self.imported("Band - Song.wav"))
        self.assertEqual(UploadItem.objects.get().result, "imported")

    def test_a_command_import(self):
        self.updater()
        (self.library / "WAVETEST").mkdir()
        _audio(self.library / "WAVETEST" / "Band - Song.wav")
        call_command("import_songs", str(self.library), stdout=StringIO(), stderr=StringIO())
        self.convert(Track.objects.get())


class RegisteredWavTests(_Registration, TransactionTestCase):
    def test_an_unregistered_file(self):
        path = self.audio("ROCK/Band - Song.wav")
        audio = audio_identity.compute(path)
        self.scanned()
        self.register("ROCK/Band - Song.wav")
        track = Track.objects.get()
        with patch.object(waveform_cache, "promote", side_effect=OSError("simulated")):
            call_command("analyze_tracks", stdout=StringIO())
        self.assertTrue(path.exists())
        TrackAnalysisJob.objects.update(next_attempt_at=timezone.now())
        call_command("analyze_tracks", stdout=StringIO())
        after = Track.objects.get(pk=track.pk)
        self.assertEqual((after.filename, after.ready2air, path.exists()), ("Band - Song.flac", False, False))
        self.assertTrue(audio_identity.same_audio(audio, audio_identity.compute(after.filepath)))


class KilledInPlaceTests(_InPlace):
    def killed(self, module, attribute, skip=0, after=True):
        connections.close_all()
        pid = os.fork()
        if pid == 0:
            try:
                real, calls = getattr(module, attribute), [0]

                def wrapped(*args, **kwargs):
                    calls[0] += 1
                    now = calls[0] > skip
                    result = real(*args, **kwargs) if after or not now else None
                    if now:
                        os.kill(os.getpid(), signal.SIGKILL)
                    return result
                setattr(module, attribute, wrapped)
                call_command("analyze_tracks", stdout=StringIO())
            finally:
                os._exit(0)
        self.assertEqual(os.waitpid(pid, 0)[1] & 127, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                               "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%%'")
                if not cursor.fetchone()[0]:
                    break
            time.sleep(0.05)

    def test_killed_while_it_is_analyzed_the_original_is_there(self):
        track = self.wav()
        whole = Path(track.filepath).read_bytes()
        self.killed(stereo_analysis, "analyze")
        self.assertEqual(Path(track.filepath).read_bytes(), whole)
        self.assertEqual(self.row(track)["filepath"], track.filepath)

    def test_every_boundary(self):
        mp = media_publication
        for name, (module, attribute, skip, after, done) in {
                "converted": (flac_conversion, "encode", 0, True, False), "journal written": (mp, "_journal", 0, True, False),
                "the file has its name": (mp.os, "replace", 2, True, None),
                "the waveform is installed": (waveform_cache, "promote", 0, True, False),
                "committed": (mp, "_release", 0, False, True), "before the original goes": (mp, "_drop_converted", 0, False, True),
                "after the original went": (mp, "_drop_converted", 0, True, True)}.items():
            with self.subTest(name):
                track = self.wav()
                before, cache = self.row(track), self.waveform(track)
                self.killed(module, attribute, skip, after)
                mp.recover_all()
                shutil.rmtree(self.lib / mp.CONTROL_DIRNAME / "staging", ignore_errors=True)       # swept later by age
                (self.lib / mp.CONTROL_DIRNAME / "staging").mkdir()
                if done:
                    self.assertFalse(Path(track.filepath).exists())
                    self.assertEqual((self.flac().pk, waveform_cache.validate(self.flac()).status), (track.pk, waveform_cache.TRUSTED))
                else:
                    self.nothing_happened(track, before)
                    self.assertEqual(cache.read_text(), "an earlier waveform")
                self.settled()
                self.analyze()                                       # and the analyzer goes on
                self.assertEqual((self.flac().pk, self.job(track).state), (track.pk, "completed"))
                Track.objects.all().delete()
                for file in (self.lib / "Show").iterdir():
                    file.unlink()

    def test_the_original_is_kept_if_it_is_another_file_by_then(self):
        track = self.wav()
        self.killed(media_publication, "_drop_converted", after=False)
        Path(track.filepath).write_bytes(b"new")
        media_publication.recover_all()
        self.assertEqual(Path(track.filepath).read_bytes(), b"new")
        self.assertEqual(self.flac().pk, track.pk)
