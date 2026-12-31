"""r0163 (FLAC-J, presentation only): Track Detail tells every waveform verdict apart, keeps the validator's
own result, and changes nothing by being looked at."""
import json
import os
from pathlib import Path
from unittest import mock

from library.models import Track
from library.services import waveform_cache
from library.tests.earlier_analysis import earlier_analysis
from library.tests.test_cue_marker_controls_package_c import _Controls, _row

ALL_VERDICTS = (waveform_cache.TRUSTED, waveform_cache.TRUSTED_STALE_MARKERS, waveform_cache.LEGACY,
                waveform_cache.UNVERIFIED_AUDIO, waveform_cache.INCOMPLETE, waveform_cache.MISSING,
                waveform_cache.MALFORMED, waveform_cache.UNREADABLE, waveform_cache.INCONSISTENT,
                waveform_cache.UNSUPPORTED, waveform_cache.WRONG_TRACK)


class WaveformTrustDisplayTests(_Controls):
    def wave(self, track):
        return self.state(track)["waveform"]

    def test_every_verdict_has_its_own_label_and_explanation(self):
        from library.views import _waveform_trust_text
        texts = {status: _waveform_trust_text(waveform_cache.Verdict(status, "r")) for status in ALL_VERDICTS}
        self.assertEqual(len({label for label, _tone, _text in texts.values()}), len(ALL_VERDICTS))
        self.assertEqual(len({text for _label, _tone, text in texts.values()}), len(ALL_VERDICTS))
        self.assertEqual({s for s, (_l, tone, _t) in texts.items() if tone == "ok"}, {waveform_cache.TRUSTED})
        self.assertEqual(texts[waveform_cache.LEGACY][1], "note")        # not presented as damage
        self.assertNotIn("damaged", texts[waveform_cache.LEGACY][2].lower())

    def test_real_caches_report_their_verdict_unchanged(self):
        track = self.track()
        self.reanalyze(track)
        cache = self.cache(track)
        good = cache.read_text()
        self.assertEqual((self.wave(track)["status"], self.wave(track)["tone"]), ("trusted", "ok"))
        self.act(track, {"cue_marker_revision": _row(track.pk)["cue_marker_revision"], "unlock": ["cue_in_seconds"]})
        stale = self.wave(track)
        self.assertEqual((stale["status"], stale["trusted"], stale["markers_current"], stale["tone"]),
                         ("trusted_stale_markers", True, False, "note"))
        self.assertIn("no reanalysis is needed", stale["explanation"])

        def altered(**changes):
            payload = json.loads(good)
            payload.update(changes)
            cache.write_text(json.dumps(payload))
            return self.wave(track)

        for changes, status in (({"track_id": track.pk + 1}, "wrong_track"),
                                ({"schema_version": 99}, "unsupported"),
                                ({"samples_left": [], "samples_right": []}, "incomplete"),
                                ({"marker_revision": 999}, "inconsistent")):
            state = altered(**changes)
            self.assertEqual((state["status"], state["trusted"]), (status, False), changes)
        cache.write_text("{")
        self.assertEqual((self.wave(track)["status"], self.wave(track)["label"]), ("malformed", "Damaged cache"))
        cache.unlink()
        self.assertEqual(self.wave(track)["status"], "missing")
        self.assertNotIn(str(Path(track.filepath).parent), json.dumps(self.wave(track)))

    def test_an_unsupported_audio_identity_is_not_explained_as_a_changed_or_moved_file(self):
        """R9: the independent counterexample, a real cache whose identity names an unsupported algorithm."""
        track = self.track()
        self.reanalyze(track)
        cache = self.cache(track)
        payload = json.loads(cache.read_text())
        payload["audio_identity"]["algorithm"] = "SYNTHETIC-UNSUPPORTED-v0"
        cache.write_text(json.dumps(payload))
        state = self.wave(track)
        self.assertEqual((state["status"], state["trusted"]), ("unverified_audio", False))
        self.assertIn("unsupported algorithm", state["reason"])                 # the validator's own reason, unchanged
        self.assertNotIn("changed or moved", state["explanation"])
        self.assertNotIn("changed or moved", state["label"])
        self.assertIn("method this release does not support", state["explanation"])
        self.assertEqual(state["label"], "Audio check not supported")

    def test_the_other_unverified_reasons_keep_their_own_explanations(self):
        track = self.track()
        self.reanalyze(track)
        cache = self.cache(track)
        good = json.loads(cache.read_text())
        payload = json.loads(json.dumps(good))
        payload["source"]["path"] = "/somewhere/else.flac"
        cache.write_text(json.dumps(payload))
        moved = self.wave(track)
        self.assertEqual((moved["status"], moved["label"]), ("unverified_audio", "Audio not verified"))
        self.assertIn("changed or moved", moved["explanation"])
        other = self.track("other.flac")
        with earlier_analysis():                                               # it could leave a waveform without an identity
            self.reanalyze(other)
        payload = json.loads(self.cache(other).read_text())
        payload["audio_identity"] = None
        self.cache(other).write_text(json.dumps(payload))
        self.assertIn("could not be identified", self.wave(other)["explanation"])
        cache.write_text(json.dumps(good))
        os.utime(track.filepath, ns=(1, 1))                                    # the file itself changed
        changed = self.wave(track)
        self.assertEqual(changed["status"], "unverified_audio")
        self.assertIn("changed or moved", changed["explanation"])

    def test_looking_changes_nothing_and_decodes_nothing(self):
        track = self.track()
        self.reanalyze(track)
        cache = self.cache(track)
        before = (cache.read_bytes(), cache.stat().st_mtime_ns, Track.objects.filter(pk=track.pk).values().get(),
                  Path(track.filepath).stat().st_mtime_ns)
        with mock.patch("subprocess.run") as run, mock.patch("subprocess.Popen") as popen:
            self.wave(track)
            self.client.get(f"/track/{track.pk}/")
        run.assert_not_called()
        popen.assert_not_called()
        self.assertEqual(before, (cache.read_bytes(), cache.stat().st_mtime_ns,
                                  Track.objects.filter(pk=track.pk).values().get(),
                                  Path(track.filepath).stat().st_mtime_ns))

    def test_the_page_renders_the_badge_from_the_same_interface(self):
        html = self.client.get(f"/track/{self.track().pk}/").content.decode()
        for fragment in ("function renderWaveTrust(wave)", "wave-badge wave-", "trust.dataset.status",
                         "Validator result: "):
            self.assertIn(fragment, html)
