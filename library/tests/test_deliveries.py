"""Recurring deliveries with an integrity finding: one fresh copy, the station's policy, kept refusals (docs/DELIVERY_ADMISSION.md).

Real decoders, real commits and the generated corpus of damaged files. Nothing of a station is touched."""
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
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
from library.services import (audio_identity, cue_markers, deliveries, media_integrity, media_publication as mp, media_structure, playback_checks,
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

    def quiet(self):
        SystemEvent.objects.all().delete()
        self.sent.clear()
        for incident in (self.lib / mp.CONTROL_DIRNAME).glob("*.incident"):       # as if the cooldown were over
            incident.unlink()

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
        self.assertEqual(self.check(self.new("a.mp3")), (True, {"checked": True, "delivery": "", "outcome": "clean", "findings": [],
                                                                "first_copy": "", "fresh_copy": ""}))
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


class RetentionTests(Station):
    """The limit holds whatever is open, whoever writes, and whatever cannot be deleted; and it decides nothing else."""

    def setUp(self):
        super().setUp()
        self.size = self.cut("size.mp3").stat().st_size

    def limit(self, files, days=14):
        return mock.patch.object(MediaAdmissionConfig, "load_or_default", return_value=mock.Mock(
            keep_days=days, keep_megabytes=files * self.size / 1e6))

    def hand_in(self, name):
        done, answer = self.command((self.cut(name), self.lib / "Show" / name), fetch_again=True)
        self.assertEqual((done, answer["code"]), (False, "fetch_again"))
        return RecurringDelivery.objects.get(folder=answer["delivery"])

    def on_disk(self):
        return sum(p.stat().st_size for p in (self.lib / mp.CONTROL_DIRNAME / deliveries.FOLDER).rglob("*") if p.is_file())

    def test_open_deliveries_count_and_stay(self):
        with self.limit(2.5):
            self.command(delivery=self.hand_in("old.mp3").folder, fetch_failed="HTTP 503")
            waiting = self.hand_in("a.mp3")
            other = self.hand_in("b.mp3")               # in place of the refused one
            self.assertEqual(RecurringDelivery.objects.get(state=S.REFUSED).kept_bytes, 0)
            third = self.hand_in("c.mp3")
        self.assertEqual([r.kept_bytes for r in (waiting, other, third)], [self.size, self.size, 0])
        self.assertEqual((third.not_kept, third.evidence["1"][0]["level"]), ("There was no room for it.", "prominent"))
        self.assertEqual(self.on_disk(), 2 * self.size)

    def test_nothing_is_deleted_for_a_file_that_would_not_fit_anyway(self):
        with self.limit(2.5):
            self.command(delivery=self.hand_in("old.mp3").folder, fetch_failed="HTTP 503")
            self.hand_in("a.mp3")
        with self.limit(1.5):
            self.assertFalse(deliveries._prune(room=self.size))
        self.assertEqual(self.on_disk(), 2 * self.size)

    def test_simultaneous_deliveries(self):
        """Six at once, room for two. Real threads and connections; the copying of each waits for all the reckoning."""
        files = [self.cut(f"{n}.mp3") for n in range(6)]
        rows = [RecurringDelivery(folder=f"{n:032x}", program="p", paths=[str(n)], state=S.FETCHING, created_at=timezone.now()) for n in range(6)]
        copy, copying = shutil.copyfile, threading.Event()

        def slowly(*args):
            copying.wait(5)
            return copy(*args)

        def keep(n):
            try:
                deliveries._keep(rows[n], [(files[n], files[n].name)])
                rows[n].save()
            finally:
                connections.close_all()
        with self.limit(2.5), mock.patch.object(deliveries.shutil, "copyfile", slowly):
            threads = [threading.Thread(target=keep, args=(n,)) for n in range(6)]
            for thread in threads:
                thread.start()
            limit = time.monotonic() + 10
            while sum(bool(r.not_kept) for r in rows) < 4 and time.monotonic() < limit:
                time.sleep(0.02)
            refused_while_copying = sum(bool(r.not_kept) for r in rows)
            copying.set()
            for thread in threads:
                thread.join(30)
        self.assertEqual(refused_while_copying, 4, "the copying of one keeps the others waiting")
        self.assertEqual(sorted(RecurringDelivery.objects.values_list("kept_bytes", flat=True)), [0] * 4 + [self.size] * 2)
        self.assertEqual(self.on_disk(), 2 * self.size)

    def test_the_disk_reserve(self):
        free = mock.Mock(free=deliveries.RESERVE_BYTES + 5 * self.size // 2)
        with mock.patch.object(deliveries.shutil, "disk_usage", return_value=free):
            self.assertEqual(self.hand_in("a.mp3").kept_bytes, self.size)
            RecurringDelivery.objects.update(files=[])              # as if it were still being written
            self.assertEqual(self.hand_in("b.mp3").not_kept, "There was no room for it.")

    def test_a_file_that_cannot_be_deleted_stays_counted(self):
        with self.limit(1.5):
            old = self.hand_in("old.mp3")
            self.command(delivery=old.folder, fetch_failed="HTTP 503")
            self.quiet()
            folder = deliveries._folder(old)
            os.chmod(folder, 0o500)
            try:
                self.assertIn("no room", self.hand_in("a.mp3").not_kept)
                self.assertIn("no room", self.hand_in("b.mp3").not_kept)
                old.refresh_from_db()
                self.assertEqual((old.kept_bytes, self.on_disk()), (self.size, self.size))
                self.assertIn("could not be deleted", old.not_kept)
                self.assertEqual(SystemEvent.objects.filter(title__contains="could not be deleted").count(), 1)
                self.assertFalse(deliveries.discard(old.pk, user=None))
            finally:
                os.chmod(folder, 0o700)
            self.assertTrue(deliveries.discard(old.pk, user=None))
            old.refresh_from_db()
            self.assertEqual((old.kept_bytes, old.not_kept, self.on_disk()), (0, "", 0))

    def test_no_failure_of_it_changes_the_decision(self):
        for number, target in enumerate((mock.patch.object(deliveries, "_storage", side_effect=mp.PublicationFailed("busy", "x")),
                                         mock.patch.object(deliveries, "shutil", mock.Mock(wraps=shutil, copyfile=mock.Mock(side_effect=OSError(28, "No space left on device")))),
                                         mock.patch.object(deliveries, "_prune", side_effect=RuntimeError),
                                         self.limit(9, days=0))):
            with self.subTest(number), target:
                row = self.hand_in(f"{number}.mp3")
                self.assertEqual((row.state, row.kept_bytes, row.files), (S.FETCHING, 0, []))
                self.assertTrue(row.not_kept and row.evidence["1"])
                done, answer = self.command((self.cut(f"{number}.mp3"), self.lib / "Show" / f"{number}.mp3"), fetch_again=True, delivery=row.folder)
                self.assertTrue(done, answer)
        self.assertEqual(self.on_disk(), 0)


class FinishedFileTests(Station):
    """B2: a checked source says nothing about what was made from it, and a token nothing about another delivery."""

    def setUp(self):
        super().setUp()
        self.dest = self.lib / "Show" / "weekly.mp3"
        self.assertTrue(self.command((make(self.src / "old.mp3", *MP3, lead=0.4, seconds=5), self.dest))[0])
        self.old = self.dest.read_bytes()
        self.quiet()

    def stopped(self, name="stopped.mp3"):
        """What a converter leaves that ends early: whole frames only, so that every decoder is content."""
        path = self.new(name)
        with open(path, "rb") as f:
            s = media_structure.structure(f.fileno(), time.monotonic() + 9)
        size = (s.facts["frames_end"] - s.facts["first_frame"]) // s.facts["frames"]
        raw, end = path.read_bytes(), s.facts["first_frame"]
        while end < len(raw) // 2:
            end += media_structure.mpeg_frame(raw[end:end + 4])[0]
        self.assertTrue(size)
        path.write_bytes(raw[:end])
        audio_identity.compute(path)                    # does not raise: the strict decoder alone does not notice
        return path

    def stopped_flac(self):
        """The header promises more than there is, as after an encoder that was killed; its frames are whole."""
        path = make(self.src / "stopped.flac", seconds=6)
        raw = bytearray(path.read_bytes())
        total = int.from_bytes(raw[18:26], "big") + 44100
        raw[18:26] = total.to_bytes(8, "big")
        path.write_bytes(raw)
        return path

    def token(self, second=None, dests=None):
        items = lambda path: [(path, dest) for dest in dests or [self.dest]]
        answer = self.command(*items(self.ranged("a.mp3")), check=True, fetch_again=True)[1]
        done, answer = self.command(*items(second or self.new("b.mp3")), check=True, fetch_again=True, delivery=answer["delivery"])
        self.assertTrue(done, answer)
        return answer["delivery"]

    def assertKept(self, answer, code="integrity"):
        self.assertEqual((answer["code"], answer["published"], answer["outcome"]), (code, False, "rejected" if code == "integrity" else "failed"))
        self.assertEqual(self.dest.read_bytes(), self.old)
        self.assertEqual(SystemEvent.objects.filter(level="critical").count(), 1)

    def test_a_truncated_product_of_a_clean_source(self):
        self.assertEqual(self.command((self.new("s.mp3"), self.dest), check=True, fetch_again=True)[1]["delivery"], "")
        answer = self.command((self.stopped(), self.dest))[1]
        self.assertKept(answer)
        self.assertIn("audio is missing", answer["reason"])
        self.assertEqual(self.one().state, S.REFUSED)
        self.assertNotIn("2", self.one().evidence, "nothing was to be fetched again")

    def test_a_truncated_product_after_a_finding(self):
        for second, name in ((None, "clean"), (self.ranged("c.mp3"), "accepted")):
            with self.subTest(name):
                self.quiet()
                RecurringDelivery.objects.all().delete()
                token = self.token(second)
                answer = self.command((self.stopped(), self.dest), delivery=token)[1]
                self.assertKept(answer)
                self.assertIn("the download it was made from had passed", answer["reason"])
                source = RecurringDelivery.objects.get(folder=token)
                self.assertEqual((source.state, list(source.evidence["refused"])), (S.REFUSED, [str(self.dest)]))

    def test_a_truncated_flac_on_both_backends(self):
        dest = self.lib / "Show" / "weekly.flac"
        for backend in ("d4p", "legacy"):
            with self.subTest(backend), mock.patch("library.services.analysis_backend.for_category_code", return_value=backend):
                self.quiet()
                done, answer = self.command((self.stopped_flac(), dest))
                self.assertEqual((done, answer["code"]), (False, "integrity"))
                self.assertIn("Audio is missing", answer["reason"])
                self.assertTrue(self.command((make(self.src / f"{backend}.flac", seconds=6), self.lib / "Show" / f"{backend}.flac"))[0])

    def test_a_clean_product_is_not_decoded_again(self):
        run, decodes = subprocess.Popen, []

        def counted(command, *args, **kw):
            decodes.append(command[0]) if "ffmpeg" in str(command[0]) else None
            return run(command, *args, **kw)
        for name, before in (("p.mp3", None), ("p.flac", None)):
            path, counts = make(self.src / name, *(MP3 if name.endswith("mp3") else ()), lead=0.6, seconds=6), []
            with mock.patch.object(subprocess, "Popen", counted):
                for number, look in enumerate((lambda prepared: None, deliveries.decoded_finding)):
                    decodes.clear()
                    with mock.patch.object(deliveries, "decoded_finding", look):
                        self.assertTrue(self.command((path, self.lib / "Show" / f"{number}{name}"))[0])
                    counts.append(len(decodes))
            self.assertEqual(counts[0], counts[1], name)

    def test_a_token_for_another_file(self):
        waiting = self.command((self.ranged("a.mp3"), self.lib / "Show" / "one.mp3"), fetch_again=True)[1]["delivery"]
        checked = self.token(dests=[self.lib / "Show" / "two.mp3"])
        for options in ({"delivery": waiting, "fetch_again": True}, {"delivery": waiting, "fetch_again": True, "check": True},
                        {"delivery": checked}, {"delivery": checked, "check": True}, {"delivery": "0" * 32}):
            with self.subTest(options):
                self.quiet()
                done, answer = self.command((self.new("n.mp3"), self.dest), **options)
                self.assertFalse(done)
                self.assertEqual((answer["code"], answer["outcome"], self.dest.read_bytes()), ("configuration", "failed", self.old))
        self.assertEqual({r.folder: r.state for r in RecurringDelivery.objects.all()}, {waiting: S.FETCHING, checked: S.CHECKED})

    def test_files_made_from_one_source(self):
        """Published one by one, one of them badly made, one never: each is recorded as what it became."""
        dests = [self.lib / "Show" / f"{n}.mp3" for n in "abcd"]
        token = self.token(self.ranged("again.mp3"), dests)
        self.quiet()
        self.assertEqual(self.command((self.new("x.mp3"), dests[0]), delivery=token)[1]["outcome"], "findings")
        self.assertFalse(self.command((self.stopped(), dests[1]), delivery=token)[0])
        self.assertEqual(self.command((self.new("y.mp3"), dests[2]), delivery=token)[1]["outcome"], "findings")
        self.assertEqual(self.command((self.new("y.mp3"), dests[2]), delivery=token)[1]["code"], "configuration", "each once")
        row = RecurringDelivery.objects.get(folder=token)
        self.assertEqual((row.state, row.evidence["published"], list(row.evidence["refused"])),
                         (S.ACCEPTED, [str(dests[0]), str(dests[2])], [str(dests[1])]))
        self.assertEqual(SystemEvent.objects.filter(title__contains="WITH FINDINGS").count(), 1)
        self.assertTrue(self.command((self.new("z.mp3"), dests[1]), delivery=token)[0], "a second try of the same file")
        row.refresh_from_db()
        self.assertEqual(row.evidence["refused"], {})

    def test_all_parts_or_none(self):
        dests = [self.dest, self.lib / "Show" / "part2.mp3"]
        token = self.token(dests=dests)
        done, answer = self.command((self.new("p1.mp3"), dests[0]), (self.stopped(), dests[1]), delivery=token)
        self.assertKept(answer)
        self.assertEqual((done, answer["segment"], dests[1].exists()), (False, "part2.mp3", False))
        row = RecurringDelivery.objects.get(folder=token)
        self.assertEqual((row.state, set(row.evidence["refused"]), row.evidence["published"]), (S.REFUSED, {str(d) for d in dests}, []))

    def test_an_inspection_that_fails_is_not_a_clean_one(self):
        def broken(path, **kw):
            return media_integrity.Report(str(path), reason="the inspection itself failed (RuntimeError)")
        with mock.patch.object(media_integrity, "missing_audio", broken):
            done, answer = self.command((self.new("n.mp3"), self.dest), fetch_again=True)
            self.assertTrue(done, "not a finding of the copy: no other one is asked for")
            self.assertEqual((answer["outcome"], answer["findings"][0]["level"]), ("findings", "unchecked"))
            self.assertEqual(self.one().evidence["1"][0]["playback"], "played")
            self.policy(deliveries="strict")
            self.assertEqual(self.command((self.new("n.mp3"), self.dest), fetch_again=True)[1]["code"], "operational")

    def test_stated_frame_counts(self):
        """Only a credible count can say that audio is missing."""
        whole = self.new("w.mp3").read_bytes()
        at = whole.index(b"Info") if b"Info" in whole else whole.index(b"Xing")
        frames, size = (int.from_bytes(whole[at + n:at + n + 4], "big") for n in (8, 12))
        self.assertEqual(whole[at + 7] & 3, 3)
        for name, count, length, level in (("fewer stated", frames - 40, size, "minor"), ("fewer of both", frames - 40, size - 9000, "minor"),
                                           ("more stated, all bytes here", frames + 40, size, "minor"),
                                           ("more of both", frames + 40, size + 9000, "damaged"), ("one off", frames + 1, size, None),
                                           ("as it is", frames, size, None)):
            with self.subTest(name):
                path = self.src / "counted.mp3"
                path.write_bytes(whole[:at + 8] + count.to_bytes(4, "big") + length.to_bytes(4, "big") + whole[at + 16:])
                finding = deliveries.structural_finding(path)
                self.assertEqual(finding and finding.level, level)
                source = deliveries.inspect_source(path)
                self.assertEqual(source and source.level, level)


class OutcomeTests(Station):
    """B3: what the producer is told, whatever the station's recipients were told before."""

    def setUp(self):
        super().setUp()
        self.dest = self.lib / "Show" / "weekly.mp3"

    def deliver(self, *copies):
        done, answer = self.command((copies[0], self.dest), fetch_again=True)
        for copy in copies[1:]:
            self.assertEqual((done, answer["outcome"]), (False, "fetch_again"))
            done, answer = self.command((copy, self.dest), fetch_again=True, delivery=answer["delivery"])
        return answer

    def test_consecutive_episodes_with_the_same_finding(self):
        for number in range(3):
            answer = self.deliver(self.ranged("a.mp3", lead=0.5 + number / 4), self.ranged("b.mp3", lead=0.5 + number / 4))
            self.assertEqual((answer["outcome"], answer["fresh_copy"], len(answer["findings"])), ("findings", "findings", 1))
            self.assertEqual(answer["findings"][0]["segment"], "weekly.mp3")
        self.assertEqual(SystemEvent.objects.filter(title__contains="WITH FINDINGS").count(), 3)
        self.assertEqual(sum("WITH FINDINGS" in subject for subject, *_ in self.sent), 1)

    def test_a_clean_second_copy(self):
        answer = self.deliver(self.ranged("a.mp3"), self.new("b.mp3"))
        self.assertEqual((answer["outcome"], answer["findings"], answer["fresh_copy"]), ("fresh_copy", [], "clean"))
        self.assertIn("foreign or unusual data", answer["first_copy"])

    def test_clean(self):
        self.assertEqual(self.deliver(self.new("a.mp3"))["outcome"], "clean")

    def test_refused(self):
        self.assertEqual(self.deliver(self.damaged("a.mp3"), self.damaged("b.mp3"))["outcome"], "rejected")

    def test_a_fault_of_this_system(self):
        with mock.patch.object(mp, "_require_durable_database", side_effect=mp.PublicationFailed("configuration", "x")):
            self.assertEqual(self.deliver(self.new("a.mp3"))["outcome"], "failed")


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
                admission.product = False               # as the last copy there is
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
