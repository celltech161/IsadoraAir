"""Recurring deliveries with an integrity finding: one fresh copy, the station's policy, kept refusals (docs/DELIVERY_ADMISSION.md).

Real decoders, real commits and the generated corpus of damaged files. Nothing of a station is touched."""
import json
import os
import shutil
import signal
import tempfile
import time
from contextlib import redirect_stdout
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test import TransactionTestCase
from django.utils import timezone

from authz.models import Capability
from library.models import MediaAdmissionConfig, RecurringDelivery, Track
from library.services import (cue_markers, deliveries, media_integrity, media_publication as mp, playback_checks,
                              stereo_analysis, waveform_cache)
from library.tests import media_integrity_fixtures as fixtures
from library.tests.test_media_publication import MP3, Fixture, make
from monitoring.models import SystemEvent

S = RecurringDelivery.State


class Corpus:
    folder = cases = None

    @classmethod
    def get(cls):
        if cls.folder is None:
            cls.folder = Path(tempfile.mkdtemp(prefix="deliveries-"))
            cls.cases = fixtures.build(cls.folder)
        return cls


def tearDownModule():
    if Corpus.folder:
        shutil.rmtree(Corpus.folder)
        Corpus.folder = None


class Station(Fixture, TransactionTestCase):
    def setUp(self):
        self.station()

    def policy(self, **values):
        MediaAdmissionConfig.objects.update_or_create(pk=1, defaults=values)

    def command(self, *items, **options):
        """What an ingest script gets: the exit and the last line."""
        out = StringIO()
        try:
            with redirect_stdout(StringIO()):
                call_command("publish_media", item=[[str(a), str(b)] for a, b in items], program="The Weekly Show", stdout=out, **options)
        except CommandError:
            return False, json.loads((out.getvalue().splitlines() or ["{}"])[-1])
        return True, json.loads(out.getvalue().splitlines()[-1])

    def one(self):
        return RecurringDelivery.objects.get()

    # the files: a sound one, one with foreign data, one whose last frame is cut, a damaged one

    def ranged(self, name="ranged.mp3", **kw):
        path = self.new(name, **kw)
        raw = path.read_bytes()
        lyrics = b"LYRICSBEGIN" + b"\xff\xfb\x90\x00" * 700
        path.write_bytes(raw + lyrics + b"%06dLYRICS200" % len(lyrics))
        return path

    def cut(self, name="cut.mp3", **kw):
        path = make(self.src / name, *MP3, "-write_xing", "0", "-id3v2_version", "0", **{"lead": 1.3, "seconds": 7, **kw})
        path.write_bytes(path.read_bytes()[:-200])
        return path

    def damaged(self, name="damaged.mp3", **kw):
        path = self.new(name, **kw)
        raw = path.read_bytes()
        path.write_bytes(raw[:len(raw) // 2])
        return path


class PublicationTests(Station):
    def setUp(self):
        super().setUp()
        self.new_audio = self.new("fresh.mp3")
        self.dest = self.lib / "Show" / "weekly.mp3"
        old = make(self.src / "old.mp3", *MP3, lead=0.4, seconds=5)
        done, _answer = self.command((old, self.dest))
        assert done
        self.track = Track.objects.get(filepath=str(self.dest))
        self.old = self.dest.read_bytes()
        self.quiet()

    def quiet(self):
        SystemEvent.objects.all().delete()
        self.sent.clear()

    def first(self, path):
        done, answer = self.command((path, self.dest), fetch_again=True)
        self.assertFalse(done)
        self.assertEqual((answer["code"], answer["items"], self.dest.read_bytes()), ("fetch_again", [0], self.old))
        self.assertFalse(SystemEvent.objects.exists(), "the fresh copy decides; nothing is reported before")
        return answer["delivery"]

    def refused(self, answer, code):
        self.assertEqual((answer["code"], answer["published"]), (code, False))
        self.assertEqual(self.dest.read_bytes(), self.old)
        self.assertEqual(self.one().state, S.REFUSED)
        self.assertEqual(SystemEvent.objects.filter(level="critical").count(), 1)
        self.assertIn(f"Track {self.track.pk}", answer["in_service"])
        self.assertIn("delivered", answer["in_service"])

    def test_01_a_clean_first_copy_costs_nothing_more(self):
        with mock.patch.object(media_integrity, "inspect") as inspect, mock.patch.object(playback_checks, "play") as play:
            done, _answer = self.command((self.new_audio, self.dest), fetch_again=True)
        self.assertTrue(done)
        self.assertFalse(inspect.called or play.called or RecurringDelivery.objects.exists())
        self.assertNotEqual(self.dest.read_bytes(), self.old)

    def test_02_a_minor_finding_then_a_clean_copy(self):
        token = self.first(self.ranged())
        kept = self.lib / mp.CONTROL_DIRNAME / "deliveries" / token
        self.assertTrue(kept.is_dir())
        done, _answer = self.command((self.new_audio, self.dest), fetch_again=True, delivery=token)
        self.assertTrue(done)
        record = self.one()
        self.assertEqual((record.state, record.second_outcome, record.files), (S.RECOVERED, "clean", []))
        self.assertFalse(kept.exists())
        self.assertEqual([e.level for e in SystemEvent.objects.filter(title__contains="fresh copy")], ["info"])
        self.assertFalse(SystemEvent.objects.filter(level__in=("warning", "critical")).exists())

    def test_03_repeated_minor_findings_are_published_with_a_warning(self):
        for source, verified in ((self.ranged, True), (self.cut, False)):
            with self.subTest(source.__name__):
                RecurringDelivery.objects.all().delete()
                SystemEvent.objects.all().delete()
                self.old = self.dest.read_bytes()
                token = self.first(source())
                done, _answer = self.command((source("again.mp3"), self.dest), fetch_again=True, delivery=token)
                self.assertTrue(done)
                record = self.one()
                self.assertEqual((record.state, record.second_outcome, record.evidence["2"][0]["playback"]), (S.ACCEPTED, "findings", "played"))
                self.assertIn("WITH FINDINGS", SystemEvent.objects.get(level="warning").title)
                self.track.refresh_from_db()
                self.assertEqual(waveform_cache.validate(self.track).measurable, True)
                self.assertEqual(self.dest.read_bytes(), (self.src / "again.mp3").read_bytes())

    def test_04_strict_verification_refuses_what_repeats(self):
        self.policy(deliveries="strict")
        token = self.first(self.ranged())
        done, answer = self.command((self.ranged("again.mp3"), self.dest), fetch_again=True, delivery=token)
        self.assertFalse(done)
        self.refused(answer, "strict_policy")
        self.assertIn("strict verification", answer["reason"])

    def test_05_serious_damage_then_a_clean_copy(self):
        token = self.first(self.damaged())
        self.assertTrue(self.command((self.new_audio, self.dest), fetch_again=True, delivery=token)[0])
        self.assertEqual(self.one().state, S.RECOVERED)

    def test_06_repeated_serious_damage_keeps_the_previous_audio(self):
        self.damaged_twice()

    def test_06_so_does_strict_verification(self):
        self.policy(deliveries="strict")
        self.damaged_twice()

    def damaged_twice(self):
        token = self.first(self.damaged())
        done, answer = self.command((self.damaged("again.mp3"), self.dest), fetch_again=True, delivery=token)
        self.assertFalse(done)
        self.refused(answer, "integrity")
        self.assertTrue(self.sent[0][0].startswith("[IsadoraAir] CRITICAL: "))
        self.assertIn("Audio in service: Track", self.sent[0][1])

    def test_07_the_on_air_decoder_refuses(self):
        token = self.first(self.cut())
        refusal = ({}, playback_checks.R.REFUSED, "no audio in it")
        with mock.patch.object(playback_checks, "play", return_value=refusal):
            done, answer = self.command((self.cut("again.mp3"), self.dest), fetch_again=True, delivery=token)
        self.assertFalse(done)
        self.refused(answer, "playback")

    def test_08_the_fresh_copy_cannot_be_fetched(self):
        token = self.first(self.cut())
        done, answer = self.command(delivery=token, fetch_failed="HTTP 503")
        self.assertFalse(done)
        self.refused(answer, "retrieval")
        record = self.one()
        self.assertEqual(record.second_outcome, "failed")
        self.assertEqual(deliveries.kept_file(record, 0).read_bytes(), (self.src / "cut.mp3").read_bytes())
        self.assertFalse(self.command(delivery=token, fetch_failed="again")[0])
        self.assertEqual(SystemEvent.objects.filter(level="critical").count(), 1)

    def test_09_a_fault_of_this_system_is_not_a_finding(self):
        """No other copy is asked for, and nothing is published."""
        with mock.patch.object(stereo_analysis, "analyze", side_effect=stereo_analysis.AnalysisFailed("decoder_killed", "killed", False)):
            done, answer = self.command((self.new_audio, self.dest), fetch_again=True)
        self.assertFalse(done)
        self.assertEqual(answer["code"], "operational")
        self.assertFalse(RecurringDelivery.objects.exists())
        self.quiet()
        token = self.first(self.cut())
        with mock.patch.object(playback_checks, "play", return_value=({}, playback_checks.R.INCONCLUSIVE, "no answer in time")):
            done, answer = self.command((self.cut("again.mp3"), self.dest), fetch_again=True, delivery=token)
        self.assertEqual((done, answer["code"], self.one().code), (False, "operational", "operational"))
        self.assertEqual(self.dest.read_bytes(), self.old)
        self.assertNotIn("has the problem, too", answer["reason"])

    def test_10_another_format_is_no_finding(self):
        for name, rate, channels, codec in (("a.mp3", 48000, 1, MP3), ("b.mp3", 22050, 2, ("-c:a", "libmp3lame", "-q:a", "4")),
                                            ("c.mp3", 32000, 1, ("-c:a", "libmp3lame", "-b:a", "64k")), ("d.mp3", 44100, 2, MP3)):
            with self.subTest(name):
                path = make(self.src / name, *codec, "-ar", str(rate), "-ac", str(channels), lead=0.9, seconds=6)
                self.assertTrue(self.command((path, self.dest), fetch_again=True)[0])
                self.track.refresh_from_db()
                self.assertEqual((self.track.sample_rate, self.track.channels), (rate, channels))
                self.assertTrue(waveform_cache.validate(self.track).trusted)
        self.assertFalse(RecurringDelivery.objects.exists())
        flac = self.lib / "Show" / "weekly.flac"
        for depth, rate, channels in (("s16", 44100, 1), ("s32", 96000, 2), ("s16", 48000, 2)):
            path = make(self.src / f"{depth}{rate}.flac", "-c:a", "flac", "-sample_fmt", depth, "-ar", str(rate), "-ac", str(channels),
                        lead=0.9, seconds=6)
            self.assertTrue(self.command((path, flac), fetch_again=True)[0])
        self.assertFalse(RecurringDelivery.objects.exists())

    def test_12_a_hold_stays(self):
        from library.services import media_review
        user = User.objects.create_superuser("reviewer")
        media_review.decide(self.track.pk, "hold", user=user, need="replace", token=media_review.describe(self.track.pk)["token"])
        self.quiet()
        token = self.first(self.ranged())
        self.assertTrue(self.command((self.ranged("again.mp3"), self.dest), fetch_again=True, delivery=token)[0])
        self.track.refresh_from_db()
        self.assertFalse(self.track.ready2air)
        self.assertEqual(media_review.describe(self.track.pk)["state"], "held")

    def test_13_no_part_of_an_episode_is_published_alone(self):
        second = self.lib / "Show" / "weekly-2.mp3"
        items = [(self.new_audio, self.dest), (self.damaged("p2.mp3"), second)]
        done, answer = self.command(*items, fetch_again=True)
        self.assertEqual((done, answer["code"], answer["items"]), (False, "fetch_again", [1]))
        done, answer = self.command(items[0], (self.damaged("p2-again.mp3"), second), fetch_again=True, delivery=answer["delivery"])
        self.assertEqual((done, answer["code"], second.exists(), self.dest.read_bytes()), (False, "integrity", False, self.old))
        self.assertEqual(len(self.one().files), 1)

    def test_14_an_interrupted_publication_is_settled_with_its_record(self):
        token = self.first(self.cut())
        again = self.cut("again.mp3")
        connections.close_all()
        pid = os.fork()
        if not pid:                                          # killed inside the publishing transaction, the file replaced
            try:
                with mock.patch.object(deliveries.Admission, "commit", lambda *_: os.kill(os.getpid(), signal.SIGKILL)):
                    self.command((again, self.dest), fetch_again=True, delivery=token)
            finally:
                os._exit(0)
        self.assertEqual(os.waitpid(pid, 0)[1] & 127, signal.SIGKILL)
        self.assertNotEqual(self.dest.read_bytes(), self.old)
        for _ in range(50):                                  # until the server has ended the dead session
            if mp.recover_all() is not None and self.dest.read_bytes() == self.old:
                break
            time.sleep(0.1)
        self.assertEqual(self.dest.read_bytes(), self.old)
        self.track.refresh_from_db()
        self.assertTrue(waveform_cache.validate(self.track).trusted)
        self.assertIn(self.one().state, RecurringDelivery.OPEN)
        RecurringDelivery.objects.update(created_at=timezone.now() - timedelta(days=1))
        deliveries.tidy()
        self.assertEqual(self.one().state, S.REFUSED)

    def test_15_kept_files_are_bounded_private_and_deletable(self):
        token = self.first(self.cut())
        self.command(delivery=token, fetch_failed="HTTP 503")
        record = self.one()
        path = deliveries.kept_file(record, 0)
        self.assertEqual(path.parent.stat().st_mode & 0o077, 0)
        self.assertTrue(mp.private(str(path)))
        with self.assertRaises(mp.PublicationFailed):
            mp.publish([(path, path)])
        RecurringDelivery.objects.update(keep_until=timezone.now() - timedelta(seconds=1))
        deliveries.tidy()
        self.assertFalse(path.exists())
        self.assertEqual(self.one().kept_bytes, 0)
        self.quiet()
        self.policy(keep_megabytes=0)
        token = self.first(self.cut("other.mp3"))
        self.assertIn("no room", RecurringDelivery.objects.get(folder=token).not_kept)
        self.policy(keep_megabytes=2000, keep_days=0)
        self.command(delivery=token, fetch_failed="HTTP 503")
        self.quiet()
        token = self.first(self.cut("third.mp3"))
        self.assertIn("switched off", RecurringDelivery.objects.get(folder=token).not_kept)

    def test_15_the_oldest_goes_first(self):
        for name in ("a.mp3", "b.mp3"):
            self.quiet()
            self.command(delivery=self.first(self.cut(name)), fetch_failed="HTTP 503")
        size = RecurringDelivery.objects.first().kept_bytes
        self.policy(keep_megabytes=1)
        with mock.patch.object(MediaAdmissionConfig, "load_or_default", return_value=mock.Mock(keep_days=14, keep_megabytes=size * 1.5 / 1e6)):
            deliveries.prune()
        old, new = RecurringDelivery.objects.order_by("created_at")
        self.assertEqual((old.kept_bytes, new.kept_bytes), (0, size))

    def test_15_access(self):
        self.command(delivery=self.first(self.cut()), fetch_failed="HTTP 503")
        pk = self.one().pk
        audio = f"/api/deliveries/refused/{pk}/0/audio/"
        self.client.force_login(User.objects.create_user("listener"))
        for answer in (self.client.get("/api/deliveries/refused/", secure=True), self.client.get(audio, secure=True), self.client.post(f"/api/deliveries/refused/{pk}/delete/", secure=True)):
            self.assertEqual(answer.status_code, 403)
        manager = User.objects.create_user("manager")
        Capability.objects.get_or_create(slug="library.manage_tracks", defaults={"label": "Manage tracks"})
        manager.is_superuser = True
        manager.save()
        self.client.force_login(manager)
        data = self.client.get("/api/deliveries/refused/", secure=True).json()
        self.assertEqual((len(data["deliveries"]), data["keep_days"]), (1, 14))
        self.assertNotIn(str(self.lib), json.dumps(data))
        self.assertEqual(self.client.get(audio, headers={"range": "bytes=0-99"}, secure=True).status_code, 206)
        self.assertIn("attachment", self.client.get(audio + "?download=1", secure=True)["Content-Disposition"])
        self.assertEqual(self.client.post(f"/api/deliveries/refused/{pk}/delete/", secure=True).json()["deliveries"][0]["files"], [])
        self.assertEqual(self.client.get(audio, secure=True).status_code, 404)

    def test_16_a_later_delivery_closes_the_refusal(self):
        self.command(delivery=self.first(self.damaged()), fetch_failed="HTTP 503")
        self.assertTrue(self.command((self.new_audio, self.dest), fetch_again=True)[0])
        self.assertIsNotNone(self.one().superseded_at)
        self.assertIn("RECOVERED", self.sent[-1][0].upper())

    def test_16_the_same_refusal_is_not_repeated(self):
        for _ in range(2):
            token = self.first_again()
            self.command((self.src / "same.mp3", self.dest), fetch_again=True, delivery=token)
        self.assertEqual(SystemEvent.objects.filter(level="critical").count(), 1)

    def first_again(self):
        if not (self.src / "same.mp3").exists():
            self.damaged("same.mp3")
        return self.command((self.src / "same.mp3", self.dest), fetch_again=True)[1]["delivery"]

    def with_a_cue_out(self):
        done = cue_markers.apply_calculation(
            self.track.pk, {"cue_in_seconds": 0.0, "next_start_seconds": 2.5, "cue_out_seconds": 3.0}, duration=5.0,
            media_replaced=True, audio_revision="a" * 64,
            basis_revision=cue_markers.snapshot(self.track.pk)["cue_marker_revision"])
        self.track.refresh_from_db()
        self.assertEqual(self.track.cue_out_seconds, 3.0, done)

    def test_17_an_incomplete_last_frame_gets_its_own_cue_points(self):
        self.with_a_cue_out()
        token = self.first(self.cut_unverified())
        done, answer = self.command((self.cut_unverified("again.mp3"), self.dest), fetch_again=True, delivery=token)
        self.assertTrue(done, answer)
        self.track.refresh_from_db()
        found = waveform_cache.validate(self.track)
        self.assertEqual((found.trusted, found.incomplete_end), (False, True), found.reason)
        self.assertIsNotNone(self.track.next_start_seconds)
        self.assertNotEqual(self.track.cue_out_seconds, 3.0)
        self.assertIn("WARNING", self.sent[-1][0])

    def test_17_no_cue_point_of_the_earlier_audio_stays(self):
        self.with_a_cue_out()
        token = self.first(self.with_junk())
        done, _answer = self.command((self.with_junk("again.mp3"), self.dest), fetch_again=True, delivery=token)
        self.assertTrue(done)
        self.track.refresh_from_db()
        self.assertEqual((self.track.cue_out_seconds, self.track.next_start_seconds, self.track.waveform_path), (None, None, ""))
        self.assertFalse(waveform_cache.validate(self.track).measurable)
        self.assertGreater(self.track.duration_seconds, 1)

    def with_junk(self, name="junk.mp3"):
        """Unknown bytes behind the audio: nothing can be verified, and it plays."""
        path = self.src / name
        shutil.copyfile(Corpus.get().folder / "junk-tail.mp3", path)
        return path

    def cut_unverified(self, name="cut-id3.mp3"):
        """The last frame is cut in front of an ID3 tag: the strict decoder refuses it, the on-air decoder does not."""
        path = self.src / name
        shutil.copyfile(Corpus.get().folder / "terminal-id3.mp3", path)
        return path

    def test_without_the_option_a_finding_is_refused_as_before(self):
        done, answer = self.command((self.cut_unverified(), self.dest))
        self.assertEqual((done, answer["code"]), (False, "validation"))
        self.assertFalse(RecurringDelivery.objects.exists())


class SourceCheckTests(Station):
    """For producers that edit the audio: the finished file is their own and clean, whatever they made it from."""

    def setUp(self):
        super().setUp()
        self.dest = self.lib / "Show" / "weekly.mp3"

    def check(self, path, **options):
        return self.command((path, self.dest), check=True, fetch_again=True, **options)

    def test_clean(self):
        self.assertEqual(self.check(self.new("a.mp3")), (True, {"checked": True, "delivery": ""}))
        self.assertFalse(RecurringDelivery.objects.exists() or self.dest.exists())

    def test_findings_are_remembered_until_the_edited_audio_is_published(self):
        for repeated, state in ((self.new, S.RECOVERED), (self.ranged, S.ACCEPTED)):
            with self.subTest(state):
                RecurringDelivery.objects.all().delete()
                done, answer = self.check(self.ranged("a.mp3"))
                self.assertEqual((done, answer["code"]), (False, "fetch_again"))
                done, answer = self.check(repeated("b.mp3"), delivery=answer["delivery"])
                self.assertTrue(done)
                self.assertEqual(self.one().state, S.CHECKED)
                self.assertTrue(self.command((self.new("edited.mp3", lead=0.8), self.dest), delivery=answer["delivery"])[0])
                self.assertEqual(self.one().state, state)

    def test_a_wav_that_ends_early(self):
        """Cut between two samples, ffmpeg does not notice."""
        whole = make(self.src / "a.wav", seconds=6)
        raw, path = whole.read_bytes(), self.src / "cut.wav"
        data = raw.index(b"data")
        for keep, length, found in ((len(raw), None, False), (data + 8 + 400_000, None, True), (data + 8 + 400_001, None, True),
                                    (data + 8 + 400_000, 0xFFFFFFFF, False), (len(raw) - 1, None, False)):
            with self.subTest(keep=keep, length=length):
                path.write_bytes((raw if length is None else raw[:data + 4] + length.to_bytes(4, "little") + raw[data + 8:])[:keep])
                finding = deliveries.wav_finding(path)
                self.assertEqual(finding is not None, found)
                if found:
                    self.assertEqual((finding.level, deliveries.inspect_source(path).level), (deliveries.DAMAGED,) * 2)
                    self.assertIn("100000 of 264600 samples", finding.text)

    def test_a_damaged_source_is_refused_before_it_is_edited(self):
        answer = self.check(self.damaged("a.mp3"))[1]
        done, answer = self.check(self.damaged("b.mp3"), delivery=answer["delivery"])
        self.assertEqual((done, answer["code"], self.one().state), (False, "integrity", S.REFUSED))
        self.assertEqual(SystemEvent.objects.filter(level="critical").count(), 1)

    def test_an_edit_that_fails_closes_the_record(self):
        answer = self.check(self.ranged("a.mp3"))[1]
        answer = self.check(self.new("b.mp3"), delivery=answer["delivery"])[1]
        bad = self.new("edited.mp3")
        bad.write_bytes(b"x" * 4000)
        self.assertFalse(self.command((bad, self.dest), delivery=answer["delivery"])[0])
        self.assertEqual(self.one().state, S.REFUSED)


class CorpusTests(Station):
    def test_every_generated_file(self):
        """No damaged file is published, no sound one is refused, and the two checks agree."""
        corpus, dest = Corpus.get(), self.lib / "Show"
        missed = {"frames-removed.mp3", "payload-changed.mp3"}
        for name, (_expected, _codes, truth) in corpus.cases.items():
            source = corpus.folder / name
            if source.suffix not in (".mp3", ".flac"):
                continue
            with self.subTest(name, truth=truth):
                admission, level = deliveries.Admission("p"), None
                try:
                    with redirect_stdout(StringIO()):
                        mp.publish([(source, dest / f"x{source.suffix}")], "p", admission=admission)
                except mp.PublicationFailed as failure:
                    self.assertIn(failure.code, ("integrity", "playback"))
                if admission.record:
                    level = admission.record.evidence["1"][0]["level"]
                found = deliveries.inspect_source(source)
                self.assertEqual(found and found.level, level)
                if "clean control" in truth:
                    self.assertIsNone(level)
                if any(word in truth for word in ("half", "missing", "removed", "zeroed", " hole")) and name not in missed \
                        and "separable" not in truth and "JPEG" not in truth:
                    self.assertEqual(level, "damaged")
