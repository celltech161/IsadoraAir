"""fix_unknown_artists' conversion of WAV and AIFF (docs/FLAC_CONVERSION.md), with generated audio, a real journal and real kills."""
import os
import shutil
import signal
import subprocess
import time
from collections import namedtuple
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection, connections
from django.test import TransactionTestCase
from django.utils import timezone
from mutagen.flac import FLAC

from library.models import Artist, NewMusicTrack, PlayEvent, RotationPolicy, Track
from library.services import (audio_identity, cue_markers, flac_conversion, media_publication, media_review, native_flac,
                              new_music, rotation_policy, stereo_analysis, waveform_cache)
from library.tests.test_media_publication import Fixture


class _Conversions(Fixture, TransactionTestCase):
    def setUp(self):
        self.station()

    def wav(self, name="Band - Tune.wav", codec="pcm_s24le", rate=48000, channels=2, ready=True, **fields):
        path = self.lib / "Show" / name
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        f"anoisesrc=d=4:a=0.4:seed=5:r={rate}", "-ac", str(channels), "-c:a", codec, "-metadata",
                        "comment=kept", str(path)], check=True)
        artist, _ = Artist.get_or_create_ci("Unknown Artist")
        return Track.objects.create(filepath=str(path), filename=name, format=path.suffix[1:], title=Path(name).stem, artist=artist,
                                    category=self.category, duration_seconds=4.0, sample_rate=rate, channels=channels, ready2air=ready,
                                    year=1999, composer="Someone", rotation_weight=4, **fields)

    def run_command(self, *args):
        said = StringIO()
        call_command("fix_unknown_artists", "--apply", *args, stdout=said)
        return said.getvalue()

    def flac(self):
        return Track.objects.get(format="flac")

    def nothing_happened(self, track, before):
        self.assertEqual(Track.objects.filter(pk=track.pk).values().get(), before)
        self.assertEqual(Track.objects.count(), 1)
        self.assertEqual([p.name for p in (self.lib / "Show").iterdir()], [track.filename])
        if (self.lib / media_publication.CONTROL_DIRNAME).exists():
            self.settled()

    @staticmethod
    def row(track):
        return Track.objects.filter(pk=track.pk).values().get()


class ConversionTests(_Conversions):
    def test_every_supported_format_keeps_its_audio_exactly(self):
        for number, (codec, bits, rate, channels, end) in enumerate((
                ("pcm_s16le", 16, 44100, 2, "wav"), ("pcm_s24le", 24, 96000, 2, "wav"), ("pcm_s16le", 16, 22050, 1, "wav"),
                ("pcm_s24be", 24, 48000, 2, "aiff"))):
            track = self.wav(f"Band - T{number}.{end}", codec, rate, channels)
            before = Path(track.filepath).read_bytes()
            self.run_command()
            new = Track.objects.get(title=f"T{number}")
            self.assertEqual((new.sample_rate, new.channels, new.bit_depth, new.format), (rate, channels, bits, "flac"))
            self.assertTrue(audio_identity.same_audio(audio_identity.compute(track.filepath), audio_identity.compute(new.filepath)))
            self.assertEqual(Path(track.filepath).read_bytes(), before)

    def test_the_new_track_is_complete_before_it_is_ready(self):
        track = self.wav()
        with cue_markers._authorized():
            Track.objects.filter(pk=track.pk).update(
                intro_until_seconds=1.0, next_start_seconds=3.1, cue_in_seconds=0.4, cue_marker_revision=3, cue_marker_state={
                    "intro_until_seconds": {"protection": "locked", "source": "operator"},
                    "next_start_seconds": {"protection": "locked", "source": "operator"}, "cue_in_seconds": {"source": "analysis"}})
        with patch.object(stereo_analysis, "analyze", wraps=stereo_analysis.analyze) as decode, \
                patch.object(audio_identity, "compute", wraps=audio_identity.compute) as identity:
            said = self.run_command()
        self.assertEqual((decode.call_count, identity.call_count), (1, 0), said)      # and the one that converts
        new = self.flac()
        verdict = waveform_cache.validate(new)
        self.assertEqual((verdict.status, new.ready2air, new.analysis_job.state), (waveform_cache.TRUSTED, True, "completed"))
        self.assertEqual(native_flac.current(new, verdict)["checksum"], native_flac.VERIFIED)
        self.assertEqual((new.intro_until_seconds, new.next_start_seconds, new.cue_in_seconds), (1.0, 3.1, 0.0))
        self.assertEqual(cue_markers.protection_of("next_start_seconds", self.row(new)), "locked")
        self.assertEqual((new.title, new.artist.name, new.year, new.composer, new.rotation_weight), ("Tune", "Band", 1999, "Someone", 4))
        tags = FLAC(new.filepath)
        self.assertEqual((tags["artist"], tags["title"], tags["date"], tags["description"]), (["Band"], ["Tune"], ["1999"], ["kept"]))
        old = Track.objects.get(pk=track.pk)
        self.assertEqual((old.ready2air, Path(old.filepath).exists()), (False, True))
        self.settled()

    def test_the_new_track_continues_the_promotion_with_its_plays(self):
        RotationPolicy.objects.update_or_create(pk=1, defaults={"baseline_at": timezone.now() - timedelta(days=30),
                                                                "promotion": "targeted", "max_share": 100})
        track = self.wav()
        new_music.sweep()
        began = timezone.now() - timedelta(days=5)
        NewMusicTrack.objects.filter(track=track).update(started_at=began)
        PlayEvent.objects.create(track=track, started_at=began + timedelta(days=1), track_title=track.title, track_artist="x")
        self.run_command()
        new = self.flac()
        new_music.sweep()
        self.assertEqual(NewMusicTrack.objects.get(track=new).started_at, began)
        promotion = rotation_policy.load().promotion
        self.assertEqual((promotion.tracks[new.pk].spins, promotion.bearers), (1, {self.category.pk: {new.pk}}))

    def test_a_track_that_was_not_ready_does_not_become_ready(self):
        self.wav(ready=False)
        self.assertIn("not ready to air", self.run_command())
        self.assertFalse(self.flac().ready2air)

    def test_what_cannot_be_kept_exactly_is_refused(self):
        for codec in ("pcm_s32le", "pcm_f32le"):
            track = self.wav(codec=codec)
            before = self.row(track)
            self.assertIn("cannot be kept exactly", self.run_command())
            self.nothing_happened(track, before)
            track.delete()

    def test_other_audio_in_the_flac_is_refused(self):
        track = self.wav()
        before, real = self.row(track), flac_conversion.encode

        def encode(source, target, **kwargs):
            identity, stream = real(source, target, **kwargs)
            return {**identity, "sha256": "0" * 64}, stream
        with patch.object(flac_conversion, "encode", side_effect=encode):
            self.assertIn("exactly the original's audio", self.run_command())
        self.nothing_happened(track, before)

    def test_a_damaged_original_space_and_time(self):
        track = self.wav()
        before = self.row(track)
        usage = namedtuple("usage", "total used free")
        with patch.object(flac_conversion.shutil, "disk_usage", return_value=usage(9, 9, 1000)):
            self.assertIn("not enough free space", self.run_command())
        with patch.object(flac_conversion, "encode", side_effect=OSError(28, "No space left on device")):
            self.assertIn("No space left", self.run_command())
        real = flac_conversion.encode
        with patch.object(flac_conversion, "encode", side_effect=lambda a, b: real(a, b, timeout=0.0001)):
            self.assertIn("took longer", self.run_command())
        self.nothing_happened(track, before)
        Path(track.filepath).write_bytes(b"RIFF" + bytes(3000))
        self.assertIn("cannot be read", self.run_command())
        self.nothing_happened(track, before)

    def test_what_changes_meanwhile(self):
        track, real = self.wav(), media_publication._decode
        path = Path(track.filepath)

        def after(change):
            def decode(*args):
                prepared = real(*args)
                change()
                return prepared
            return patch.object(media_publication, "_decode", side_effect=decode)

        def rewritten():
            info = path.stat()
            with open(path, "r+b") as file:
                file.seek(-50, 2)
                file.write(bytes(50))
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        target = path.with_suffix(".flac")
        for change, words in ((rewritten, "original file changed"),
                              (lambda: Track.objects.filter(pk=track.pk).update(title="Other - Name"), "edited meanwhile")):
            with after(change):
                self.assertIn(words, self.run_command())
            self.assertEqual((Track.objects.count(), target.exists()), (1, False))
        with after(lambda: target.write_bytes(b"someone else's")):
            self.assertIn("changed while", self.run_command())
        self.assertEqual((target.read_bytes(), Track.objects.count()), (b"someone else's", 1))
        self.assertIn("target FLAC already exists", self.run_command())
        self.assertEqual(target.read_bytes(), b"someone else's")

    def test_held_managed_and_unfinished_tracks_are_left(self):
        track = self.wav()
        before = self.row(track)
        with patch.object(media_review, "held_among", return_value={track.pk}):
            self.assertIn("on hold", self.run_command())
        with patch.object(media_review, "owner", return_value="Aircheck"):
            self.assertIn("Aircheck", self.run_command())
        self.nothing_happened(track, before)

    def test_a_dry_run_changes_nothing(self):
        track = self.wav()
        before = self.row(track)
        call_command("fix_unknown_artists", stdout=StringIO())
        self.nothing_happened(track, before)


class KilledConversionTests(_Conversions):
    def test_every_boundary_leaves_the_original_or_a_whole_new_track(self):
        mp = media_publication
        boundaries = {
            "converting": (flac_conversion, "encode", 0), "journal written": (mp, "_journal", 0),
            "before the file has its name": (mp.os, "replace", 0), "registered": (mp, "_timing", 1),
            "committed": (mp, "_release", 0)}
        for name, (module, attribute, skip) in boundaries.items():
            with self.subTest(name):
                track = self.wav()
                before = self.row(track)
                connections.close_all()
                pid = os.fork()
                if pid == 0:
                    try:
                        real, calls = getattr(module, attribute), [0]

                        def wrapped(*args, **kwargs):
                            calls[0] += 1
                            result = real(*args, **kwargs) if name != "committed" else None
                            if calls[0] > skip:
                                os.kill(os.getpid(), signal.SIGKILL)
                            return result
                        setattr(module, attribute, wrapped)
                        call_command("fix_unknown_artists", "--apply", stdout=StringIO())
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
                media_publication.recover_all()
                shutil.rmtree(self.lib / mp.CONTROL_DIRNAME / "staging", ignore_errors=True)    # swept later by age
                (self.lib / mp.CONTROL_DIRNAME / "staging").mkdir()
                if name == "committed":
                    new = self.flac()
                    self.assertEqual((waveform_cache.validate(new).status, new.ready2air), (waveform_cache.TRUSTED, True))
                    self.settled()
                else:
                    self.nothing_happened(track, before)
                    self.run_command()                               # and it can be done again
                    self.assertTrue(self.flac().ready2air)
                Track.objects.all().delete()
                for file in (self.lib / "Show").iterdir():
                    file.unlink()
