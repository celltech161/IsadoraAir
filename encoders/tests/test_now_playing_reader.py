"""Current Now Playing polling and compatibility with legacy v6 readers.

The polling reader and race-safe legacy placeholder were introduced in r0157.

Popen is mocked (EncoderManagerFixtureMixin); real Liquidsoap runs are in
test_now_playing_liquidsoap. Every runtime path is redirected to a temporary
directory by the fixtures.
"""
import json
import time
from unittest.mock import patch

from django.test import SimpleTestCase, TransactionTestCase

import encoders.services.encoder_manager as em
from encoders.services import lkg as lkg_module
from encoders.services import preflight as preflight_module
from encoders.tests.test_candidate_qualification import CandidateFixtureMixin
from encoders.tests.test_encoder_manager import make_encoder
from isadoraair import now_playing


def v6_reader_lines():
    """The exact Now Playing lines the r0156 (format v6) renderer emitted."""
    path = em._liq_string(em.NOW_PLAYING_PATH)
    return [
        'def update_now_playing() =',
        '  try',
        f'    content = file.contents({path})',
        '    parsed = metadata.json.parse(content)',
        '    source.insert_metadata(new_track=true, parsed)',
        '  catch err do',
        '    print("update_now_playing: skipping malformed read (#{err})")',
        '  end',
        'end',
        f'file.watch({path}, update_now_playing)',
        'update_now_playing()',
    ]


def render_v6(input_device, encoders, generation="v6-gen", **kwargs):
    """Render a compatibility fixture with the exact r0156 Now Playing block."""
    script = em.build_liquidsoap_script(input_device, encoders, generation=generation, **kwargs)
    reader = "\n".join(em._now_playing_reader_lines())
    assert script.count(reader) == 1, "fixture assumption broken: polling reader block not found"
    return script.replace(reader, "\n".join(v6_reader_lines()))


class RenderedReaderTests(SimpleTestCase):
    def setUp(self):
        self.script = em.build_liquidsoap_script("airtap", [make_encoder()], shared_capture=True, generation="g")

    def test_polls_the_authoritative_file_once_a_second_without_file_watch(self):
        self.assertNotIn("file.watch(", self.script)
        self.assertIn(em._liq_string(em.NOW_PLAYING_V2_PATH), self.script)
        self.assertIn("thread.run.recurrent(delay=0., fast=false, poll_now_playing)", self.script)
        self.assertEqual(em.NOW_PLAYING_POLL_SECONDS, 1.0)
        self.assertIn("\n  1.0\nend\nthread.run.recurrent", self.script)
        self.assertEqual(em.now_playing_reader_kind(self.script), "v7-poll")

    def test_inserts_only_typed_changed_snapshots_with_new_track(self):
        self.assertIn("let json.parse (np : {title: string, artist: string, timestamp: string}) = content",
                      self.script)
        self.assertIn('key = "#{stamp}\\n#{title}\\n#{artist}"', self.script)
        self.assertIn("if key != now_playing_delivered() then", self.script)
        self.assertIn("source.insert_metadata(new_track=true,", self.script)
        # Delivery is recorded only after insert_metadata returns.
        body = self.script[self.script.index("source.insert_metadata(new_track=true,"):]
        self.assertLess(body.index("now_playing_delivered := key"), body.index("catch err do"))

    def test_v6_fixture_is_classified_as_legacy(self):
        v6 = render_v6("airtap", [make_encoder()], shared_capture=True)
        self.assertEqual(em.now_playing_reader_kind(v6), "legacy-file-watch")
        self.assertTrue(em.script_watches_legacy_now_playing(v6))
        self.assertFalse(em.script_watches_legacy_now_playing(self.script))

    def test_format_v10_fingerprint_differs_from_v6_to_v9_for_identical_rows(self):
        encoders = [make_encoder()]
        self.assertEqual(lkg_module.ENCODER_CONFIG_FORMAT_VERSION, 10)
        current = lkg_module.compute_fingerprint("airtap", encoders)
        for previous_version in (6, 7, 8, 9):
            with self.subTest(previous_version=previous_version):
                with patch.object(lkg_module, "ENCODER_CONFIG_FORMAT_VERSION", previous_version):
                    previous = lkg_module.compute_fingerprint("airtap", encoders)
                self.assertNotEqual(current, previous)

    def test_current_and_legacy_reader_scripts_pass_liquidsoap_check(self):
        import shutil
        import tempfile
        from pathlib import Path
        if shutil.which("liquidsoap") is None:
            self.skipTest("liquidsoap not installed")
        encoders = [make_encoder()]
        for label, script in (("current", self.script), ("v6-reader", render_v6("airtap", encoders, shared_capture=True))):
            with self.subTest(reader=label), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "check.liq"
                path.write_text(script, encoding="utf-8")
                result = preflight_module.check_liquidsoap_syntax(path, encoders)
                self.assertTrue(result.ok, (result.reason, result.detail.get("stderr", "")[-1500:]))


class LaunchPlaceholderTests(CandidateFixtureMixin, TransactionTestCase):
    """A legacy file-watch script gets a race-safe placeholder.

    Polling scripts launch without a placeholder.
    """

    def legacy_path(self):
        from pathlib import Path
        return Path(em.NOW_PLAYING_PATH)

    def test_polling_reader_launch_creates_no_placeholder(self):
        manager = em.EncoderManager()
        self.assertTrue(manager._start_group("airtap", [make_encoder()]))
        self.assertFalse(self.legacy_path().exists())
        self.assertEqual(manager._current["airtap"]["now_playing_reader"], "v7-poll")
        state = json.loads(em._group_state_path_for_slug("airtap").read_text())
        self.assertEqual(state["now_playing_reader"], "v7-poll")

    def test_v6_script_launch_creates_a_placeholder_when_missing(self):
        manager = em.EncoderManager()
        v6 = render_v6("airtap", [make_encoder()])
        self.assertTrue(manager._start_group("airtap", [make_encoder()], script_override=v6))
        self.assertEqual(now_playing.read(self.legacy_path()),
                         {"title": "", "artist": "", "timestamp": now_playing.PLACEHOLDER_TIMESTAMP})
        self.assertEqual(manager._current["airtap"]["now_playing_reader"], "legacy-file-watch")

    def test_v6_script_launch_never_overwrites_a_real_publication(self):
        snapshot = now_playing.make_snapshot("Real", "Artist")
        now_playing.publish_legacy(snapshot, self.legacy_path())
        manager = em.EncoderManager()
        self.assertTrue(manager._start_group("airtap", [make_encoder()],
                                             script_override=render_v6("airtap", [make_encoder()])))
        self.assertEqual(now_playing.read(self.legacy_path()), snapshot)

    def test_placeholder_failure_is_a_contained_launch_failure(self):
        manager = em.EncoderManager()
        with patch.object(now_playing, "ensure_legacy_placeholder", side_effect=OSError(13, "denied")):
            ok = manager._start_group("airtap", [make_encoder()], script_override=render_v6("airtap", [make_encoder()]))
        self.assertFalse(ok)
        self.assertIn("now-playing placeholder", manager._group_meta("airtap")["last_failure_message"])


class V6LastKnownGoodCompatibilityTests(CandidateFixtureMixin, TransactionTestCase):
    """A v6 fingerprint forces a fresh candidate. Rollback reuses the
    persisted LKG and a successful candidate can be promoted.
    """

    def seed_v6_lkg(self, encoders):
        with patch.object(lkg_module, "ENCODER_CONFIG_FORMAT_VERSION", 6):
            fingerprint = lkg_module.compute_fingerprint("airtap", encoders)
        script = render_v6("airtap", encoders, generation="v6-accepted-gen")
        lkg_module.write_lkg(em._slug("airtap"), script, {
            "fingerprint": fingerprint, "accepted_at": time.time() - 86400,
        })
        return fingerprint, script

    def launched_script(self):
        return (self.script_dir / "encoders_airtap.liq").read_text(encoding="utf-8")

    def test_upgrade_forces_a_candidate_then_rolls_back_to_the_exact_v6_lkg(self):
        encoders = [make_encoder()]
        v6_fp, v6_script = self.seed_v6_lkg(encoders)
        v6_meta = lkg_module.read_lkg_meta(em._slug("airtap"))
        manager = em.EncoderManager()
        with patch.object(preflight_module, "run_preflight", return_value=preflight_module.PreflightResult(ok=True)):
            self.assertTrue(manager._launch_group("airtap", encoders))
        self.assertEqual(manager._launch_kind["airtap"], "candidate")       # same rows, new format
        self.assertEqual(em.now_playing_reader_kind(self.launched_script()), "v7-poll")

        self.exit_current_child(manager, "airtap", returncode=1)
        manager._handle_exit("airtap", 1)
        self.assertEqual(manager._launch_kind["airtap"], "rollback")
        relaunched = self.launched_script()
        generation = manager._current["airtap"]["generation"]
        self.assertEqual(relaunched, em._substitute_generation(v6_script, generation))   # byte-exact but generation
        self.assertEqual(manager._current["airtap"]["now_playing_reader"], "legacy-file-watch")
        self.assertIsNotNone(now_playing.read(em.NOW_PLAYING_PATH))                       # placeholder for file.watch
        # The v6 LKG itself is untouched and still the accepted one.
        self.assertEqual(lkg_module.read_lkg(em._slug("airtap")), (v6_script, v6_meta))

        self.qualify_ok(manager, "airtap")
        self.assertEqual(manager._launch_kind["airtap"], "accepted")
        self.assertEqual(lkg_module.read_lkg_meta(em._slug("airtap"))["fingerprint"], v6_fp)

    def test_current_candidate_qualifies_and_is_promoted(self):
        encoders = [make_encoder()]
        self.seed_v6_lkg(encoders)
        manager = em.EncoderManager()
        with patch.object(preflight_module, "run_preflight", return_value=preflight_module.PreflightResult(ok=True)):
            manager._launch_group("airtap", encoders)
        self.qualify_ok(manager, "airtap")
        script, meta = lkg_module.read_lkg(em._slug("airtap"))
        self.assertEqual(meta["fingerprint"], lkg_module.compute_fingerprint("airtap", encoders))
        self.assertEqual(em.now_playing_reader_kind(script), "v7-poll")
        self.assertEqual(manager._launch_kind["airtap"], "accepted")
