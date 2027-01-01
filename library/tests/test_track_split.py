"""Splitting a Track's FLAC in two (docs/TRACK_SPLITTING.md): generated audio, real ffmpeg, real PostgreSQL commits and real
process death, in per-test temporary directories. No station media, database or service is touched."""
import hashlib
import json
import subprocess
from datetime import timedelta
from pathlib import Path

from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone
from mutagen.flac import FLAC, Picture

from library.models import (MediaRemediation, NewMusicTrack, PlayEvent, Playlist, PlaylistItem, RotationPolicy, Track,
                            TrackAnalysisJob, UploadItem, UploadSession)
from library.services import flac_split, media_publication as mp, media_review, new_music, rotation_policy, track_split, upload_report, waveform_cache
from library.tests.test_media_remediation import _Remediation

S = MediaRemediation.State
RATE = 44100


def generate(path, segments, *, rate=RATE, bits=16, channels=2):
    """A FLAC of ``(seconds, frequency or 0 for silence)`` segments; the two channels differ."""
    at, left, right = 0.0, "0", "0"
    for seconds, tone in segments:
        if tone:
            window = f"gte(t,{at})*lt(t,{at + seconds})"
            left += f"+{window}*0.4*sin(2*PI*{tone}*t)"
            right += f"+{window}*0.25*sin(2*PI*{tone * 5 // 4}*t)"
        at += seconds
    keep = ["-sample_fmt", "s16"] if bits == 16 else ["-sample_fmt", "s32", "-bits_per_raw_sample", "24"]
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"aevalsrc='{left}{'|' + right if channels == 2 else ''}':s={rate}:d={at}", "-c:a", "flac", *keep,
                    str(path)], check=True)
    return Path(path)


def pcm(path, bits=16):
    """The samples as ffmpeg decodes them, in the file's own format."""
    fmt = "s16le" if bits == 16 else "s24le"
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", fmt, "-c:a", f"pcm_{fmt}", "-"],
                          check=True, capture_output=True).stdout


class FlacSplitTests(SimpleTestCase):
    def setUp(self):
        import tempfile
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def cut(self, source, end_a, start_b, name="p"):
        a, b = self.root / f"{name}-a.flac", self.root / f"{name}-b.flac"
        return flac_split.split(source, end_a, start_b, a, b), a, b

    def test_each_part_holds_exactly_the_samples_of_its_range(self):
        for bits, channels, rate in [(16, 2, 44100), (16, 1, 48000), (24, 2, 48000), (24, 1, 96000), (24, 2, 96000)]:
            with self.subTest(bits=bits, channels=channels, rate=rate):
                source = generate(self.root / f"s{bits}{channels}{rate}.flac", [(2, 440), (3, 0), (2, 660)], rate=rate,
                                  bits=bits, channels=channels)
                original, frame = pcm(source, bits), channels * bits // 8
                end_a, start_b = rate * 2 + 7, rate * 5 - 11
                proof, a, b = self.cut(source, end_a, start_b, name=f"{bits}{channels}{rate}")
                self.assertEqual(pcm(a, bits), original[:end_a * frame])
                self.assertEqual(pcm(b, bits), original[start_b * frame:])
                for path, samples in ((a, end_a), (b, rate * 7 - start_b)):
                    info = FLAC(str(path)).info
                    self.assertEqual((info.sample_rate, info.channels, info.bits_per_sample, info.total_samples),
                                     (rate, channels, bits, samples))
                    self.assertEqual(info.md5_signature,
                                     int.from_bytes(hashlib.md5(pcm(path, bits)).digest(), "big"))
                    subprocess.run(["flac", "--test", "--silent", str(path)], check=True)
                self.assertEqual(proof["source_checksum"], "verified")

    def test_a_contiguous_split_loses_nothing(self):
        source = generate(self.root / "c.flac", [(3, 440), (3, 660)])
        _proof, a, b = self.cut(source, RATE * 3, RATE * 3)
        self.assertEqual(pcm(a) + pcm(b), pcm(source))

    def test_times_round_to_the_nearest_sample_with_halves_upwards(self):
        self.assertEqual(flac_split.sample_of(1, 44100), 44100)
        self.assertEqual(flac_split.sample_of(0.5, 3), 2)
        self.assertEqual(flac_split.sample_of(1.0000113, 44100), 44100)      # 44100.498
        self.assertEqual(flac_split.sample_of(1.0000114, 44100), 44101)      # 44100.503
        self.assertEqual(flac_split.sample_of(70.125, 96000), 6732000)

    def test_boundaries_outside_the_recording_are_refused(self):
        source = generate(self.root / "r.flac", [(3, 440)])
        for end_a, start_b in [(0, 10), (-5, 10), (RATE, RATE - 1), (RATE, RATE * 3), (RATE * 3, RATE * 3),
                               (RATE, RATE * 9)]:
            with self.subTest(end_a=end_a, start_b=start_b), self.assertRaises(flac_split.Unusable):
                self.cut(source, end_a, start_b, name=f"{end_a}_{start_b}")

    def test_a_damaged_or_cut_off_source_is_refused_and_left_alone(self):
        whole = generate(self.root / "w.flac", [(4, 440), (4, 660)]).read_bytes()
        cut = self.root / "cut.flac"
        cut.write_bytes(whole[:len(whole) * 3 // 4])
        broken = self.root / "broken.flac"
        broken.write_bytes(whole[:len(whole) // 2] + bytes(range(1, 250)) * 6 + whole[len(whole) // 2:])
        for source in (cut, broken):
            before = source.read_bytes()
            with self.subTest(source=source.name), self.assertRaises(flac_split.Unusable):
                self.cut(source, RATE, RATE * 2, name=source.stem)
            self.assertEqual(source.read_bytes(), before)

    def test_other_formats_are_refused(self):
        source = generate(self.root / "six.flac", [(3, 440)], channels=2)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source), "-ac", "4",
                        str(self.root / "four.flac")], check=True)
        with self.assertRaisesRegex(flac_split.Unusable, "mono and stereo"):
            self.cut(self.root / "four.flac", RATE, RATE)


#: A song, a long quiet gap, a hidden song: what the detector's ordinary settings find.
HIDDEN = [(70, 440), (25, 0), (20, 660)]
SHORT = [(6, 440), (3, 0), (5, 660)]


class _Split(_Remediation):
    def track(self, segments=SHORT, name="combined.flac", **kw):
        source = generate(self.src / f"new-{name}", segments, **kw)
        audio = FLAC(str(source))
        audio["title"], audio["artist"], audio["album"] = "First / Second", "The Band", "An Album"
        audio["isrc"], audio["replaygain_track_gain"], audio["copyright"] = "XX0000000001", "-3 dB", "(c) 1999"
        cover = self.src / "cover.png"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "color=red:s=8x8", "-frames:v", "1",
                        str(cover)], check=True)
        picture = Picture()
        picture.data, picture.mime, picture.type = cover.read_bytes(), "image/png", 3
        audio.add_picture(picture)
        audio.save()
        mp.publish([(source, self.dest(name))])
        self.worker()
        return Track.objects.select_related("artist", "album", "category").get(filepath=str(self.dest(name)))

    def state(self, track, client=None):
        return (client or self.client).get(f"/api/tracks/{track.pk}/split/").json()

    def plan(self, track, end_a=6.0, start_b=9.0, keep="a", **changes):
        state = self.state(track)
        first = {**state["current"], "title": "First Song"}
        second = {**state["current"], "title": "Second Song", "artist": "Other Singer", "ready2air": False}
        if keep == "b":
            first["ready2air"], second["ready2air"] = False, state["current"]["ready2air"]
        if keep == "new":
            first["ready2air"] = False
        return {"action": "stage", "revision": state["revision"], "fingerprint": state["fingerprint"], "end_a": end_a,
                "start_b": start_b, "keep": keep, "portions": {"a": first, "b": second},
                "confirm_markers": state["marker_names"], "references": state.get("references"), **changes}

    def send(self, track, body, client=None):
        return (client or self.client).post(f"/api/tracks/{track.pk}/split/", data=json.dumps(body),
                                            content_type="application/json")

    def staged(self, track, **kw):
        response = self.send(track, self.plan(track, **kw))
        self.assertEqual(response.status_code, 202, response.json())
        self.worker()
        op = self.state(track)["operation"]
        self.assertEqual(op["state"], "ready", op)
        return op

    def apply(self, track, op, **changes):
        return self.send(track, {"action": "approve", "operation": op["id"], "token": op["token"],
                                 "references": op.get("references"), **changes})

    def split(self, track, **kw):
        op = self.staged(track, **kw)
        response = self.apply(track, op)
        self.assertEqual(response.status_code, 202, response.json())
        self.worker()
        done = MediaRemediation.objects.get(pk=op["id"])
        self.assertEqual(done.state, "completed", done.detail)
        return done

    def parts(self, op):
        return tuple(Track.objects.select_related("artist", "album", "category").get(pk=op.result["tracks"][part])
                     for part in ("a", "b"))


class SplitTests(_Split, TransactionTestCase):
    def test_the_first_part_keeps_the_track_and_both_are_analyzed_as_new_audio(self):
        track = self.track(HIDDEN, name="hidden.flac")
        Track.objects.filter(pk=track.pk).update(ready2air=True, play_count=12, isrc="XX0000000001")
        playlist = Playlist.objects.create(name="Mix")
        PlaylistItem.objects.create(playlist=playlist, track=track, position=0)
        original, before = Path(track.filepath).read_bytes(), pcm(track.filepath)
        old_waveform = json.loads(Path(Track.objects.get(pk=track.pk).waveform_path).read_text())
        state = self.state(track)
        self.assertEqual(state["cannot"], "")
        suggested = state["suggestion"]["spans"][0]
        self.assertAlmostEqual(suggested["end_a"], 70, delta=0.2)
        self.assertAlmostEqual(suggested["start_b"], 95, delta=0.2)
        self.assertEqual(state["dependencies"]["playlists"], ["Mix"])

        op = self.split(track, end_a=70.0, start_b=95.0)

        first, second = self.parts(op)
        self.assertEqual(first.pk, track.pk)
        self.assertEqual(first.filepath, track.filepath)
        self.assertEqual(pcm(first.filepath), before[:70 * RATE * 4])
        self.assertEqual(pcm(second.filepath), before[95 * RATE * 4:])
        self.assertEqual([p.read_bytes() for p in self.originals()], [original])
        self.assertEqual((first.title, first.artist.name, second.title, second.artist.name),
                         ("First Song", "The Band", "Second Song", "Other Singer"))
        self.assertEqual((first.ready2air, first.play_count, second.ready2air, second.play_count), (True, 12, False, 0))
        self.assertEqual((first.isrc, second.isrc), ("", ""), "the code of the combined recording names neither retitled song")
        self.assertEqual(list(PlaylistItem.objects.values_list("track_id", flat=True)), [track.pk])
        for part, seconds in ((first, 70), (second, 20)):
            self.assertAlmostEqual(part.duration_seconds, seconds, delta=0.05)
            verdict = waveform_cache.validate(part)
            self.assertTrue(verdict.trusted and not verdict.range_verified, verdict)
            self.assertAlmostEqual(part.next_start_seconds, seconds, delta=0.3)
            self.assertLess(part.cue_in_seconds, 0.2)
            self.assertEqual(TrackAnalysisJob.objects.get(track=part).state, "completed")
            flac = json.loads(Path(part.waveform_path).read_text())["native_flac"]
            self.assertEqual((flac["checksum"], flac["samples"]), ("verified", "matches"))
            self.assertFalse(track_split.suggestion(part)["spans"], "no hidden track is left in either part")
            tags = FLAC(part.filepath)
            self.assertEqual((tags["title"], tags["artist"], tags["copyright"]), ([part.title], [part.artist.name], ["(c) 1999"]))
            self.assertNotIn("isrc", tags)
            self.assertNotIn("replaygain_track_gain", tags)
            self.assertEqual(len(tags.pictures), 1)
        payloads = [json.loads(Path(p.waveform_path).read_text()) for p in (first, second)]
        identities = {payload["audio_identity"]["sha256"] for payload in payloads} | {old_waveform["audio_identity"]["sha256"]}
        self.assertEqual(len(identities), 3, "each part has its own audio identity")
        self.private_is_empty()

        self.worker()                                                          # the report's qualification
        session = UploadSession.objects.get(source="split")
        self.assertEqual({(item.condition, item.hidden_state) for item in session.items.all()}, {("excellent", "none")})
        roles = {item.split_role: item.track_id for item in session.items.all()}
        self.assertEqual(roles, {"kept": first.pk, "new": second.pk})
        self.assertIsNotNone(session.closed_at)
        Track.objects.filter(pk__in=[first.pk, second.pk]).update(ready2air=True)
        adds = [row.track_id for row in upload_report.adds_rows({})]
        self.assertEqual(adds, [second.pk], "the Track that was already in the Library is not counted as added again")

    def test_the_second_part_can_keep_the_track(self):
        track = self.track()
        before = pcm(track.filepath)
        op = self.split(track, keep="b")
        first, second = self.parts(op)
        self.assertEqual((second.pk, second.filepath), (track.pk, track.filepath))
        self.assertNotEqual(first.pk, track.pk)
        self.assertEqual(pcm(second.filepath), before[9 * RATE * 4:])
        self.assertEqual(pcm(first.filepath), before[:6 * RATE * 4])
        self.assertEqual(second.title, "Second Song")

    def test_two_new_tracks_retire_the_recording_without_touching_it(self):
        track = self.track()
        Track.objects.filter(pk=track.pk).update(ready2air=True, play_count=3)
        original = Path(track.filepath).read_bytes()
        op = self.split(track, keep="new")
        first, second = self.parts(op)
        self.assertEqual(len({track.pk, first.pk, second.pk}), 3)
        kept = Track.objects.get(pk=track.pk)
        self.assertEqual((kept.ready2air, kept.title, kept.play_count), (False, "First / Second", 3))
        self.assertEqual(Path(kept.filepath).read_bytes(), original)
        self.assertEqual(media_review.held_among([kept.pk]), {kept.pk})
        self.assertEqual(self.originals(), [], "nothing was replaced, so nothing was copied aside")

    def assert_the_parts_share(self, keep):
        RotationPolicy.objects.update_or_create(pk=1, defaults={
            "baseline_at": timezone.now() - timedelta(days=30), "promotion": "targeted", "max_share": 100})
        track = self.track(name=f"{keep}.flac")
        Track.objects.filter(pk=track.pk).update(ready2air=True)
        new_music.sweep()
        began = timezone.now() - timedelta(days=5)
        NewMusicTrack.objects.filter(track=track).update(started_at=began)
        PlayEvent.objects.create(track=track, started_at=began + timedelta(days=1), track_title=track.title,
                                 track_artist=track.artist.name)
        parts = self.parts(self.split(track, keep=keep))
        Track.objects.filter(pk__in=[part.pk for part in parts]).update(ready2air=True)
        new_music.sweep()
        records = NewMusicTrack.objects.filter(track__in=parts)
        self.assertEqual({(r.started_at, r.ended_at) for r in records}, {(began, None)})
        self.assertEqual(len({r.entitlement for r in records}), 1)
        promotion = rotation_policy.load().promotion
        self.assertEqual({promotion.tracks[part.pk].spins for part in parts}, {1})
        self.assertEqual(len(promotion.bearers[parts[0].category_id] & {part.pk for part in parts}), 1)

    def test_the_parts_share_the_promotion_and_the_plays_of_the_recording(self):
        self.assert_the_parts_share("a")

    def test_two_new_tracks_share_them_as_well(self):
        self.assert_the_parts_share("new")
