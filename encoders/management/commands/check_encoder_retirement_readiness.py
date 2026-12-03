"""Read-only station checks for the 2.1-A Legacy Aircheck retirement transition.

Three modes, one per gate of docs/LEGACY_AIRCHECK_RETIREMENT.md section 6.  Run
from a verified release checkout as the application user.  None of them
changes anything, opens an audio device for capture, or prints a script line,
a credential or an LKG script: output is states, counts, marker names,
fingerprint prefixes and verdicts.

(default)            Before the encoders are stopped.  The shared airtap
                     capture must be ``ready`` (the existing
                     ``check_airtap_admission`` gate), and for every enabled
                     group the version-6 script is rendered into a private
                     temporary directory, validated, checked by the legacy
                     launch guard and statically preflighted (``liquidsoap
                     --check``), exactly as the manager would for a fresh
                     candidate.  Also reports how the persisted LKG will be
                     treated.

--encoders-stopped   After ``systemctl disable`` + ``stop`` and before the
                     install.  Proves from systemd, the service cgroup and the
                     socket table that the encoder service and every process
                     it started have terminated, nothing is queued to start
                     it, it will not start at boot, and nothing listens on the
                     legacy telnet port.  Anything it cannot establish is
                     INDETERMINATE, which fails like NOT STOPPED.

--converged          After the install.  The encoder service is active, every
                     group's live accepted child and persisted LKG match the
                     expected v6 fingerprint, its script has no legacy marker and
                     its Monitoring health is ok, nothing listens on the
                     legacy telnet port, the independent recorder is ready, and
                     the one test recording requested after --recorded-after
                     finished and was published (with registration as configured).

Exit status is non-zero whenever a gate does not pass.
"""
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from encoders.models import Encoder
from encoders.services import encoder_manager, legacy_guard, legacy_writer, lkg, preflight, source_admission
from encoders.services.encoder_manager import (
    DEFAULT_INPUT_DEVICE,
    _group_by_input_device,
    _slug,
    build_liquidsoap_script,
)
from encoders.services.validation import validate_full_configuration
from hardware.models import AudioPipeline


def _diagnostics_enabled():
    return bool(AudioPipeline.load().audio_gap_diagnostics_enabled) if AudioPipeline.objects.exists() else False


def _desired_fingerprint(input_device, encoders, diagnostics):
    return lkg.compute_fingerprint(
        input_device, encoders, audio_gap_diagnostics_enabled=diagnostics and input_device == DEFAULT_INPUT_DEVICE)


def _lkg_status(slug):
    """(verdict, accepted_fingerprint, {classification: count}) -- metadata only."""
    counts = {}
    versions_dir = lkg._versions_dir(slug)
    try:
        entries = sorted(versions_dir.iterdir()) if versions_dir.is_dir() else []
    except OSError:
        return "LKG store unreadable: no LKG will be used", None, counts
    for entry in entries:
        kind = lkg.classify_version(entry)
        counts[kind] = counts.get(kind, 0) + 1
    try:
        script_text, meta = lkg.read_lkg(slug)
    except OSError:
        script_text, meta = None, None
    if script_text is not None:
        return "valid clean LKG", (meta or {}).get("fingerprint"), counts
    return "no launchable LKG", None, counts


class Command(BaseCommand):
    help = ("Read-only gates for the Legacy Aircheck retirement transition: pre-stop readiness (default), "
            "--encoders-stopped before the install, --converged after it.")

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--encoders-stopped", action="store_true",
                          help="Prove the encoder service and all its processes have stopped and cannot restart "
                               "by themselves (no database access).")
        mode.add_argument("--converged", action="store_true",
                          help="Verify the station converged on the retirement release.")
        parser.add_argument("--recorded-after", metavar="TIMESTAMP",
                            help="Required with --converged. ISO 8601 time with offset, recorded after the "
                                 "install and before starting a single test recording.")

    def handle(self, *args, **options):
        recorded_after = options["recorded_after"]
        if recorded_after is not None and not options["converged"]:
            raise CommandError("--recorded-after requires --converged.")
        if options["encoders_stopped"]:
            return self._encoders_stopped()
        if options["converged"]:
            try:
                boundary = datetime.fromisoformat(recorded_after or "")
            except ValueError:
                boundary = None
            if boundary is None or boundary.tzinfo is None:
                raise CommandError("--converged requires --recorded-after as an ISO 8601 timestamp with offset.")
            return self._converged(boundary)
        return self._ready_to_stop()

    # -- gate 1: before the stop -------------------------------------------------

    def _ready_to_stop(self):
        groups = _group_by_input_device(Encoder.objects.filter(enabled=True))
        if not groups:
            raise CommandError("No enabled encoder groups are configured.")
        diagnostics = _diagnostics_enabled()
        failed = False
        if DEFAULT_INPUT_DEVICE in groups:
            failed |= not self._shared_capture_ready()
        self.stdout.write(f"config format version: {lkg.ENCODER_CONFIG_FORMAT_VERSION}")
        scratch = Path(tempfile.mkdtemp(prefix="isadoraair-retirement-check-"))
        scratch.chmod(0o700)
        try:
            for input_device, encoders in sorted(groups.items()):
                failed |= not self._check_group(scratch, input_device, encoders, diagnostics)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        if failed:
            raise CommandError("Not ready: do not stop the encoders or install.")
        self.stdout.write("READY to stop the encoders")

    def _shared_capture_ready(self):
        rate = AudioPipeline.objects.filter(pk=1).values_list("sample_rate", flat=True).first()
        if rate is None:
            self.stdout.write("shared capture: FAILED (no station audio pipeline is configured)")
            return False
        admission = source_admission.AirtapAdmission(DEFAULT_INPUT_DEVICE, lambda: rate).check()
        self.stdout.write(f"shared capture: {admission.state}" + (f" ({admission.reason})" if admission.reason else ""))
        return admission.state == source_admission.READY

    def _check_group(self, scratch, input_device, encoders, diagnostics):
        slug = _slug(input_device)
        self.stdout.write(f"group: {input_device}")
        errors = validate_full_configuration(encoders)
        if errors:
            self.stdout.write(f"  validation: FAILED ({len(errors)} problem(s))")
            return False
        script = build_liquidsoap_script(
            input_device, encoders, shared_capture=input_device == DEFAULT_INPUT_DEVICE,
            generation="retirement-readiness", audio_gap_diagnostics_enabled=diagnostics)
        markers = legacy_guard.find_legacy_aircheck_markers(script)
        self.stdout.write(f"  rendered legacy markers: {len(markers)}"
                          + (f" ({', '.join(markers)})" if markers else ""))
        if markers:
            return False
        desired = _desired_fingerprint(input_device, encoders, diagnostics)
        verdict, accepted_fp, counts = _lkg_status(slug)
        self.stdout.write(f"  desired fingerprint: {desired[:12]}")
        self.stdout.write(f"  last-known-good: {verdict}")
        if counts:
            self.stdout.write("  LKG versions: " + ", ".join(f"{kind}={n}" for kind, n in sorted(counts.items())))
        self.stdout.write("  launch kind on restart: "
                          + ("accepted (fast path)" if accepted_fp == desired
                             else "candidate (fresh validate/preflight/probation)"))
        candidate = scratch / f"{slug}.liq"
        candidate.write_text(script, encoding="utf-8")
        candidate.chmod(0o600)
        result = preflight.run_preflight(candidate, encoders)
        candidate.unlink()
        self.stdout.write(f"  preflight: {'ok' if result.ok else 'FAILED: ' + result.reason}")
        needs_fdkaac = bool(preflight.script_requires_fdkaac(script))
        self.stdout.write(f"  fdkaac required by script: {'yes' if needs_fdkaac else 'no'}")
        return result.ok

    # -- gate 2: before the install ----------------------------------------------

    def _encoders_stopped(self):
        verdict, reasons = legacy_writer.encoder_service_stopped()
        label = {legacy_writer.STOPPED: "STOPPED", legacy_writer.NOT_STOPPED: "NOT STOPPED"}.get(verdict, "INDETERMINATE")
        self.stdout.write(f"encoder service: {label}")
        for reason in reasons:
            self.stdout.write(f"  - {reason}")
        if verdict != legacy_writer.STOPPED:
            raise CommandError("The encoder service is not proven stopped: do not install.")

    # -- gate 3: after the install -----------------------------------------------

    def _converged(self, recorded_after):
        from monitoring.services.probes import evaluate_encoder_group_health

        failed = False
        try:
            props = legacy_writer.systemctl_show()
            active = props.get("ActiveState") == "active" and not props.get("Job")
            self.stdout.write(f"encoder service: {props.get('ActiveState')}/{props.get('SubState')}")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            active = False
            self.stdout.write(f"encoder service: unknown ({exc})")
        failed |= not active

        groups = _group_by_input_device(Encoder.objects.filter(enabled=True))
        if not groups:
            raise CommandError("No enabled encoder groups are configured.")
        diagnostics = _diagnostics_enabled()
        for input_device, encoders in sorted(groups.items()):
            slug = _slug(input_device)
            desired = _desired_fingerprint(input_device, encoders, diagnostics)
            try:
                _, meta = lkg.read_lkg(slug)
            except OSError:
                meta = None
            accepted = (meta or {}).get("fingerprint")
            live_markers = self._live_script_markers(slug)
            health, detail = evaluate_encoder_group_health(
                slug, lkg.resolve_expected_destinations(slug, encoders, "accepted"), legacy_writer.ENCODER_UNIT,
                accepted_fingerprint=desired)
            ok = accepted == desired and live_markers == 0 and health == "ok"
            self.stdout.write(f"group: {input_device}")
            self.stdout.write(f"  expected v{lkg.ENCODER_CONFIG_FORMAT_VERSION} configuration accepted: "
                              + ("yes" if accepted == desired else
                                 f"NO (accepted {str(accepted)[:12] or 'none'}, expected {desired[:12]})"))
            self.stdout.write(f"  live script legacy markers: {'unreadable' if live_markers is None else live_markers}")
            self.stdout.write(f"  stream health: {health}" + (f" ({detail.get('reason')})" if detail.get("reason") else ""))
            failed |= not ok

        try:
            telnet = legacy_writer.tcp_listeners(legacy_writer.LEGACY_TELNET_PORT)
        except (OSError, ValueError):
            telnet = None
        self.stdout.write(f"legacy telnet listeners: {'unknown' if telnet is None else telnet}")
        failed |= telnet != 0

        failed |= not self._recorder_converged(recorded_after)
        if failed:
            raise CommandError("The station has not converged on the retirement release.")
        self.stdout.write("CONVERGED")

    @staticmethod
    def _live_script_markers(slug):
        try:
            text = (encoder_manager.SCRIPT_DIR / f"encoders_{slug}.liq").read_text(encoding="utf-8")
        except (OSError, ValueError):
            return None
        return len(legacy_guard.find_legacy_aircheck_markers(text))

    def _recorder_converged(self, recorded_after):
        from aircheck.manual.views import status_snapshot
        from aircheck.models import ManualAircheckConfig, ManualRecording

        status = status_snapshot()
        # The display state can retain the last result, including "staged".
        # The recorder's ready flag is the authority for current Start readiness.
        ok = status.get("ready") is True
        self.stdout.write(f"independent recorder: {status.get('state')} (ready for Start: {'yes' if ok else 'no'})")
        recordings = list(ManualRecording.objects.filter(requested_at__gt=recorded_after)
                          .order_by("requested_at", "pk")[:2])
        if len(recordings) != 1:
            self.stdout.write("  expected exactly one test recording requested after "
                              f"{recorded_after.isoformat()} (found {'multiple' if recordings else 'none'})")
            return False
        recording = recordings[0]
        if recording.open:
            self.stdout.write(f"  test recording {recording.pk}: still open")
            return False
        register = ManualAircheckConfig.objects.filter(pk=1).values_list("register_library", flat=True).first()
        expected_library = "registered" if register else "disabled"
        legs = list(recording.legs.order_by("ordinal").values("state", "library_state", "library_track_id"))
        published = bool(legs) and all(leg["state"] == "published" for leg in legs)
        library_ok = all(leg["library_state"] == expected_library
                         and (leg["library_track_id"] is not None) == bool(register) for leg in legs)
        self.stdout.write(f"  test recording {recording.pk}: requested {recording.requested_at.isoformat()}, "
                          f"{len(legs)} leg(s), published: {'yes' if published else 'NO'}")
        self.stdout.write(f"  Library registration ({'enabled' if register else 'disabled'}): "
                          + ("as configured" if library_ok else
                             "NOT as configured (" + ", ".join(sorted({leg['library_state'] for leg in legs})) + ")"))
        return ok and published and library_ok
