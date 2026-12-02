"""2.1-A Legacy Aircheck retirement: guard, version-6 fingerprint, LKG quarantine
and every launch path.

Nothing here spawns Liquidsoap or opens an audio device: Popen is mocked by the
shared fixture, and rendered/legacy scripts exist only in per-test temporary
directories.  The legacy script below is synthetic -- it reproduces the *shape*
of a pre-retirement script (the markers the guard keys on) and carries only a
fake credential, so the test output can be inspected freely.
"""
import hashlib
import stat
from unittest.mock import patch

from django.test import SimpleTestCase, TransactionTestCase

import encoders.services.encoder_manager as em
from encoders.services import legacy_guard
from encoders.services import lkg as lkg_module
from encoders.services import preflight as preflight_module
from encoders.tests.test_candidate_qualification import CandidateFixtureMixin
from encoders.tests.test_encoder_manager import make_encoder

FAKE_PASSWORD = "fake-credential-not-real"


def legacy_script(generation="old-gen"):
    """Synthetic v5-shaped script: streaming output + the retired recorder."""
    return "\n".join([
        "settings.server.telnet.set(true)",
        'settings.server.telnet.bind_addr.set("127.0.0.1")',
        "settings.server.telnet.port.set(1234)",
        f'generation = "{generation}"',
        'source = input.alsa(buffer_size=1.0, device="airtap")',
        f'output_1 = output.shoutcast(%mp3(bitrate=128), host="192.0.2.1", password="{FAKE_PASSWORD}", source)',
        "aircheck_output = output.file(",
        "  id=\"aircheck\", fallible=true, flush=true, reopen_delay={0.},",
        "  %flac,",
        '  "/run/isadoraair/aircheck-current.audio",',
        "  source",
        ")",
        "def aircheck_reopen_handler(_) =",
        "  aircheck_output.reopen()",
        '  "reopened"',
        "end",
        'server.register(namespace="aircheck", "reopen", aircheck_reopen_handler)',
        "",
    ])


def write_legacy_lkg(slug, fingerprint="old-fp", generation="old-gen"):
    """Persist a legacy-bearing LKG exactly as a pre-2.1-A manager would have,
    bypassing the (new) write guard."""
    with patch.object(legacy_guard, "assert_no_legacy_aircheck"):
        lkg_module.write_lkg(slug, legacy_script(generation), {"fingerprint": fingerprint})


class GuardDetectionTests(SimpleTestCase):
    def test_legacy_markers_are_found_by_name(self):
        markers = legacy_guard.find_legacy_aircheck_markers(legacy_script())
        for name in ("output.file", "aircheck_output", "aircheck_reopen_handler", "settings.server.telnet",
                     "server.register", "server.telnet", "legacy_recording_path"):
            self.assertIn(name, markers)

    def test_each_marker_alone_is_enough(self):
        for text, expected in (
            ('x = output.file(%wav, "a.wav", source)', "output.file"),
            ('settings.server.telnet.set(true)', "settings.server.telnet"),
            ('server.register(namespace="aircheck", "reopen", f)', "server.register"),
            ('p = "/run/isadoraair/aircheck-current.audio"', "legacy_recording_path"),
            ('p = "/run/isadoraair/aircheck-other.tmp"', "legacy_recording_path"),
            ('aircheck_output.reopen()', "aircheck_output"),
        ):
            with self.subTest(text=text):
                self.assertIn(expected, legacy_guard.find_legacy_aircheck_markers(text))

    def test_spacing_variants_do_not_evade_the_guard(self):
        for text in ('output . file (%mp3, "x", source)', 'settings .server.  telnet.set(true)',
                     'server.register (namespace="a", "b", f)'):
            with self.subTest(text=text):
                self.assertTrue(legacy_guard.script_contains_legacy_aircheck(text))

    def test_legitimate_text_that_merely_mentions_aircheck_is_not_flagged(self):
        legit = "\n".join([
            "# Aircheck output.file settings.server.telnet server.register used to live here",
            'generation = "g1"',
            'source = input.alsa(buffer_size=1.0, device="airtap")',
            'out = output.icecast(%mp3(bitrate=128), host="h", port=8000, mount="/aircheck",'
            ' name="Aircheck output.file stream", description="settings.server.telnet", password="aircheck-current.audio", source)',
            'meta = [("title", "server.register( x )"), ("artist", "output.file(")]',
            'path = "/run/isadoraair/post_stereotool_audio.json"',
            'msg = "update: #{err} aircheck_output"',
            "",
        ])
        self.assertEqual(legacy_guard.find_legacy_aircheck_markers(legit), [])

    def test_unterminated_string_fails_closed_to_the_raw_scan(self):
        text = 'x = "unterminated\noutput.file(%mp3, "/run/isadoraair/aircheck-current.audio", source)'
        self.assertIn("output.file", legacy_guard.find_legacy_aircheck_markers(text))

    def test_non_text_is_not_a_legacy_script(self):
        self.assertEqual(legacy_guard.find_legacy_aircheck_markers(None), [])

    def test_error_names_markers_but_never_script_text(self):
        with self.assertRaises(legacy_guard.LegacyAircheckScriptError) as caught:
            legacy_guard.assert_no_legacy_aircheck(legacy_script(), context="unit")
        self.assertNotIn(FAKE_PASSWORD, str(caught.exception))
        self.assertNotIn("192.0.2.1", str(caught.exception))
        self.assertIn("output.file", str(caught.exception))


class RenderMatrixTests(SimpleTestCase):
    """Every supported streaming format and diagnostic state renders clean, and
    the diagnostics latch (the one thing the old host_aircheck flag also gated)
    is preserved exactly when asked for."""

    def test_every_format_group_and_diagnostic_state_is_clean(self):
        for fmt, bitrates in (("mp3", (96, 128, 192, 320)), ("aac", (32, 64, 96, 128, 256)), ("vorbis", (128,))):
            for bitrate in bitrates:
                for shared in (True, False):
                    for diagnostics in (True, False):
                        with self.subTest(fmt=fmt, bitrate=bitrate, shared=shared, diag=diagnostics):
                            device = "airtap" if shared else "plughw:3,1"
                            script = em.build_liquidsoap_script(
                                device, [make_encoder(format=fmt, bitrate_kbps=bitrate, password=FAKE_PASSWORD)],
                                shared_capture=shared, generation="g", audio_gap_diagnostics_enabled=diagnostics)
                            self.assertEqual(legacy_guard.find_legacy_aircheck_markers(script), [])
                            self.assertEqual(script.count("input.alsa"), 1)
                            self.assertEqual("write_post_stereotool_diag" in script, shared and diagnostics)
                            self.assertEqual(em.script_requires_fdkaac(script), fmt == "aac")

    def test_streaming_outputs_and_metadata_are_unchanged_by_the_retirement(self):
        encoders = [make_encoder(name="a", format="mp3", mount="/1"),
                    make_encoder(name="b", format="aac", mount="/2", bitrate_kbps=64)]
        script = em.build_liquidsoap_script("airtap", encoders, shared_capture=True, generation="g")
        self.assertEqual(script.count("output.shoutcast("), 2)
        self.assertIn("update_now_playing", script)
        self.assertIn("blank.detect", script)
        self.assertIn("on_connect", script)


class VersionSixFingerprintTests(SimpleTestCase):
    def test_format_version_is_six(self):
        self.assertEqual(lkg_module.ENCODER_CONFIG_FORMAT_VERSION, 6)

    def test_v6_fingerprint_differs_from_v5_for_identical_rows(self):
        encoders = [make_encoder()]
        v6 = lkg_module.compute_fingerprint("airtap", encoders)
        with patch.object(lkg_module, "ENCODER_CONFIG_FORMAT_VERSION", 5):
            v5 = lkg_module.compute_fingerprint("airtap", encoders)
        self.assertNotEqual(v5, v6)
        # The diagnostics-gated fingerprint inherits the same bump.
        with patch.object(lkg_module, "ENCODER_CONFIG_FORMAT_VERSION", 5):
            v5d = lkg_module.compute_fingerprint("airtap", encoders, audio_gap_diagnostics_enabled=True)
        self.assertNotEqual(v5d, lkg_module.compute_fingerprint("airtap", encoders, audio_gap_diagnostics_enabled=True))


class LkgStoreTests(CandidateFixtureMixin, TransactionTestCase):
    slug = "airtap"

    def test_read_lkg_refuses_a_legacy_bearing_version(self):
        write_legacy_lkg(self.slug)
        self.assertEqual(lkg_module.read_lkg(self.slug), (None, None))
        self.assertFalse(lkg_module.lkg_exists(self.slug))
        self.assertIsNone(lkg_module.read_lkg_meta(self.slug))
        self.assertIn("predates the Legacy Aircheck retirement", lkg_module.describe_lkg_problem(self.slug))

    def test_write_lkg_and_write_candidate_refuse_legacy_scripts(self):
        with self.assertRaises(legacy_guard.LegacyAircheckScriptError):
            lkg_module.write_lkg(self.slug, legacy_script(), {"fingerprint": "x"})
        with self.assertRaises(legacy_guard.LegacyAircheckScriptError):
            lkg_module.write_candidate(self.slug, legacy_script())
        self.assertFalse(lkg_module._slug_dir(self.slug).exists())
        self.assertFalse(lkg_module.CANDIDATE_DIR.exists() and any(lkg_module.CANDIDATE_DIR.iterdir()))

    def test_clean_lkg_round_trips_and_is_never_quarantined(self):
        clean = em.build_liquidsoap_script("airtap", [make_encoder()], shared_capture=True, generation="g")
        lkg_module.write_lkg(self.slug, clean, {"fingerprint": "fp6"})
        self.assertEqual(lkg_module.quarantine_legacy_lkg(self.slug), {"quarantined": [], "pointer_moved": False})
        script, meta = lkg_module.read_lkg(self.slug)
        self.assertEqual(script, clean)
        self.assertEqual(meta["fingerprint"], "fp6")

    def test_quarantine_moves_never_deletes_and_keeps_private_modes(self):
        write_legacy_lkg(self.slug, "fp-a", "gen-a")
        write_legacy_lkg(self.slug, "fp-b", "gen-b")
        versions = sorted(p.name for p in lkg_module._versions_dir(self.slug).iterdir())
        self.assertEqual(len(versions), 2)
        digests = {
            v: hashlib.sha256((lkg_module._versions_dir(self.slug) / v / "script.liq").read_bytes()).hexdigest()
            for v in versions
        }
        result = lkg_module.quarantine_legacy_lkg(self.slug)
        self.assertEqual(sorted(result["quarantined"]), versions)
        self.assertTrue(result["pointer_moved"])
        self.assertEqual(list(lkg_module._versions_dir(self.slug).iterdir()), [])
        self.assertFalse(lkg_module._current_pointer_path(self.slug).exists())
        quarantine = lkg_module._slug_dir(self.slug) / lkg_module.LEGACY_QUARANTINE_DIRNAME
        self.assertEqual(stat.S_IMODE(quarantine.stat().st_mode), 0o700)
        for v in versions:
            moved = quarantine / v
            self.assertEqual(stat.S_IMODE(moved.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((moved / "script.liq").stat().st_mode), 0o600)
            self.assertEqual(hashlib.sha256((moved / "script.liq").read_bytes()).hexdigest(), digests[v])
        self.assertTrue((quarantine / "NON-LAUNCHABLE-EVIDENCE.txt").is_file())
        self.assertEqual(lkg_module.read_lkg(self.slug), (None, None))
        # Idempotent.
        self.assertEqual(lkg_module.quarantine_legacy_lkg(self.slug), {"quarantined": [], "pointer_moved": False})

    def test_promoting_a_clean_lkg_never_prunes_legacy_evidence(self):
        write_legacy_lkg(self.slug, "fp-a", "gen-a")
        legacy_dir = next(lkg_module._versions_dir(self.slug).iterdir())
        digest = hashlib.sha256((legacy_dir / "script.liq").read_bytes()).hexdigest()
        clean = em.build_liquidsoap_script("airtap", [make_encoder()], shared_capture=True, generation="g")
        # Without any quarantine pass at all: the prune step must skip it.
        lkg_module.write_lkg(self.slug, clean, {"fingerprint": "fp6"})
        lkg_module.write_lkg(self.slug, clean, {"fingerprint": "fp6b"})
        lkg_module.write_lkg(self.slug, clean, {"fingerprint": "fp6c"})
        self.assertTrue((legacy_dir / "script.liq").is_file())
        self.assertEqual(hashlib.sha256((legacy_dir / "script.liq").read_bytes()).hexdigest(), digest)
        self.assertEqual(lkg_module.read_lkg(self.slug)[1]["fingerprint"], "fp6c")


class LiquidsoapLaunchProbe:
    @staticmethod
    def liquidsoap_launches():
        """Mocked Popen calls that would have started Liquidsoap (other Popen
        users, e.g. the manager's git probe, are not launches)."""
        return [call for call in em.subprocess.Popen.call_args_list
                if call.args and call.args[0] and call.args[0][0] == "liquidsoap"]


class LaunchPathRefusalTests(LiquidsoapLaunchProbe, CandidateFixtureMixin, TransactionTestCase):
    """A v5-shaped (legacy-bearing) script is refused on EVERY launch path,
    is never written to the script directory, and never reaches Popen."""


    def test_start_group_refuses_a_legacy_script_override(self):
        manager = em.EncoderManager()
        ok = manager._start_group("airtap", [make_encoder()], script_override=legacy_script())
        self.assertFalse(ok)
        self.assertEqual(list(self.script_dir.glob("*.liq")), [])
        self.assertEqual(self.liquidsoap_launches(), [], "Liquidsoap must not have been launched")
        self.assertNotIn("airtap", manager._current)
        failure = manager._group_meta("airtap")["last_failure_message"]
        self.assertIn("legacy Aircheck launch guard", failure)
        self.assertNotIn(FAKE_PASSWORD, failure)

    def test_accepted_fast_path_refuses_a_matching_legacy_lkg(self):
        manager = em.EncoderManager()
        encoders = [make_encoder()]
        fingerprint = lkg_module.compute_fingerprint("airtap", encoders)
        # Even if an LKG reader ever returned the legacy script with a matching
        # fingerprint (the read guard bypassed), the launch choke point refuses.
        with patch.object(lkg_module, "read_lkg", return_value=(legacy_script(), {"fingerprint": fingerprint})):
            ok = manager._launch_group("airtap", encoders)
        self.assertFalse(ok)
        self.assertEqual(list(self.script_dir.glob("*.liq")), [])
        self.assertEqual(self.liquidsoap_launches(), [], "Liquidsoap must not have been launched")

    def test_rejected_fingerprint_fallback_refuses_a_legacy_lkg(self):
        manager = em.EncoderManager()
        encoders = [make_encoder()]
        manager._rejected_fingerprints["airtap"] = {lkg_module.compute_fingerprint("airtap", encoders)}
        with patch.object(lkg_module, "read_lkg", return_value=(legacy_script(), {"fingerprint": "old"})):
            ok = manager._launch_group("airtap", encoders)
        self.assertFalse(ok)
        self.assertEqual(list(self.script_dir.glob("*.liq")), [])
        self.assertEqual(self.liquidsoap_launches(), [], "Liquidsoap must not have been launched")

    def test_rejected_prelaunch_candidate_fallback_refuses_a_legacy_lkg(self):
        manager = em.EncoderManager()
        ok = manager._fallback_after_rejected_prelaunch_candidate(
            "airtap", [make_encoder()], legacy_script(), {"fingerprint": "old"})
        self.assertFalse(ok)
        self.assertEqual(list(self.script_dir.glob("*.liq")), [])
        self.assertEqual(self.liquidsoap_launches(), [], "Liquidsoap must not have been launched")

    def test_failed_preflight_with_legacy_lkg_on_disk_launches_nothing(self):
        manager = em.EncoderManager()
        write_legacy_lkg("airtap")
        failed = preflight_module.PreflightResult(ok=False, reason="syntax", detail={})
        with patch.object(preflight_module, "run_preflight", return_value=failed):
            ok = manager._launch_group("airtap", [make_encoder()])
        self.assertFalse(ok)
        self.assertEqual(list(self.script_dir.glob("*.liq")), [])
        self.assertEqual(self.liquidsoap_launches(), [], "Liquidsoap must not have been launched")

    def test_rollback_refuses_a_legacy_lkg(self):
        manager = em.EncoderManager()
        with patch.object(lkg_module, "read_lkg", return_value=(legacy_script(), {"fingerprint": "old", "destinations": []})):
            manager._start_rollback("airtap", [make_encoder()], "candidate failed")
        self.assertEqual(list(self.script_dir.glob("*.liq")), [])
        self.assertEqual(self.liquidsoap_launches(), [], "Liquidsoap must not have been launched")
        self.assertTrue(manager._critical_stopped.get("airtap"))

    def test_rollback_with_legacy_lkg_on_disk_finds_no_lkg(self):
        manager = em.EncoderManager()
        write_legacy_lkg("airtap")
        manager._start_rollback("airtap", [make_encoder()], "candidate failed")
        self.assertEqual(list(self.script_dir.glob("*.liq")), [])
        self.assertEqual(self.liquidsoap_launches(), [], "Liquidsoap must not have been launched")

    def test_generation_substitution_cannot_launder_a_legacy_script(self):
        manager = em.EncoderManager()
        laundered = em._substitute_generation(legacy_script(), "fresh-generation")
        self.assertIn("fresh-generation", laundered)
        self.assertFalse(manager._start_group("airtap", [make_encoder()], script_override=laundered))
        self.assertEqual(list(self.script_dir.glob("*.liq")), [])

    def test_reconciliation_candidate_refuses_a_legacy_script(self):
        manager = em.EncoderManager()
        from encoders.models import Encoder
        encoder = Encoder.objects.create(
            name="e", enabled=True, protocol="shoutcast2", host="192.0.2.1", port=8000, mount="/1",
            password=FAKE_PASSWORD, format="mp3", bitrate_kbps=128, station_name="S")
        fp = lkg_module.compute_fingerprint("airtap", [encoder])
        with patch.object(manager, "_static_check_candidate", return_value=(True, legacy_script(), None, None, {})):
            manager._reconcile_changed_group("airtap", [encoder], fp)
        self.assertEqual(list(self.script_dir.glob("*.liq")), [])
        self.assertEqual(self.liquidsoap_launches(), [], "Liquidsoap must not have been launched")

    def test_static_candidate_pipeline_never_hands_back_a_legacy_script(self):
        manager = em.EncoderManager()
        with patch.object(em, "build_liquidsoap_script", return_value=legacy_script()):
            ok, script, kind, reason, _ = manager._static_check_candidate("airtap", [make_encoder()])
        self.assertFalse(ok)
        self.assertIsNone(script)
        self.assertEqual(kind, "preflight")
        self.assertNotIn(FAKE_PASSWORD, reason)


class TransitionTests(LiquidsoapLaunchProbe, CandidateFixtureMixin, TransactionTestCase):
    """The real on-disk transition: a v5 LKG exists, v6 code starts."""


    def test_v5_lkg_is_quarantined_and_a_clean_candidate_replaces_it(self):
        write_legacy_lkg("airtap", fingerprint="v5-fp")
        legacy_dir = next(lkg_module._versions_dir("airtap").iterdir()).name
        manager = em.EncoderManager()
        encoders = [make_encoder()]
        with patch.object(preflight_module, "run_preflight", return_value=preflight_module.PreflightResult(ok=True)):
            ok = manager._launch_group("airtap", encoders)
            self.assertTrue(ok)
            # Not the accepted fast path: the group runs on probation.
            self.assertEqual(manager._launch_kind["airtap"], "candidate")
            launched = (self.script_dir / "encoders_airtap.liq").read_text()
            self.assertEqual(legacy_guard.find_legacy_aircheck_markers(launched), [])
            self.assertNotIn("output.file", launched)
            self.qualify_ok(manager, "airtap")
        # Promoted: a v6 LKG exists, the old one is evidence, not deleted.
        self.assertEqual(manager._launch_kind["airtap"], "accepted")
        script, meta = lkg_module.read_lkg("airtap")
        self.assertEqual(legacy_guard.find_legacy_aircheck_markers(script), [])
        self.assertEqual(meta["fingerprint"], lkg_module.compute_fingerprint("airtap", encoders))
        quarantine = lkg_module._slug_dir("airtap") / lkg_module.LEGACY_QUARANTINE_DIRNAME
        self.assertTrue((quarantine / legacy_dir / "script.liq").is_file())

    def test_clean_v6_lkg_takes_the_accepted_fast_path_and_ordinary_fallback_works(self):
        manager = em.EncoderManager()
        encoders = [make_encoder()]
        with patch.object(preflight_module, "run_preflight", return_value=preflight_module.PreflightResult(ok=True)):
            self.assertTrue(manager._launch_group("airtap", encoders))
            self.qualify_ok(manager, "airtap")
        self.assertEqual(manager._launch_kind["airtap"], "accepted")
        # A fresh manager (service restart) relaunches the clean LKG verbatim.
        manager2 = em.EncoderManager()
        mock_preflight = patch.object(preflight_module, "run_preflight")
        with mock_preflight as run_preflight:
            self.assertTrue(manager2._launch_group("airtap", encoders))
            run_preflight.assert_not_called()
        self.assertEqual(manager2._launch_kind["airtap"], "accepted")
        launched = (self.script_dir / "encoders_airtap.liq").read_text()
        self.assertEqual(legacy_guard.find_legacy_aircheck_markers(launched), [])
        # Ordinary fallback after a rejected candidate relaunches that clean LKG.
        edited = [make_encoder(bitrate_kbps=192)]
        failed = preflight_module.PreflightResult(ok=False, reason="syntax", detail={})
        manager3 = em.EncoderManager()
        with patch.object(preflight_module, "run_preflight", return_value=failed):
            self.assertTrue(manager3._launch_group("airtap", edited))
        self.assertEqual(manager3._launch_kind["airtap"], "accepted")

    def test_a_failed_first_v6_candidate_leaves_the_group_down_not_on_the_old_lkg(self):
        write_legacy_lkg("airtap", fingerprint="v5-fp")
        manager = em.EncoderManager()
        failed = preflight_module.PreflightResult(ok=False, reason="syntax", detail={})
        with patch.object(preflight_module, "run_preflight", return_value=failed):
            ok = manager._launch_group("airtap", [make_encoder()])
        self.assertFalse(ok)
        self.assertEqual(self.liquidsoap_launches(), [], "Liquidsoap must not have been launched")
        self.assertEqual(list(self.script_dir.glob("*.liq")), [])

    def test_quarantine_failure_is_contained_and_the_legacy_lkg_stays_refused(self):
        write_legacy_lkg("airtap")
        manager = em.EncoderManager()
        with patch.object(lkg_module, "quarantine_legacy_lkg", side_effect=OSError("disk")), \
                patch.object(preflight_module, "run_preflight", return_value=preflight_module.PreflightResult(ok=True)):
            ok = manager._launch_group("airtap", [make_encoder()])
        self.assertTrue(ok)
        self.assertEqual(manager._launch_kind["airtap"], "candidate")
        self.assertEqual(legacy_guard.find_legacy_aircheck_markers((self.script_dir / "encoders_airtap.liq").read_text()), [])
