"""Read-only pre-restart check for the 2.1-A Legacy Aircheck retirement.

Run it BEFORE the running encoder group is stopped (see
docs/LEGACY_AIRCHECK_RETIREMENT.md).  For every enabled encoder group it renders
the version-6 script from the current database, applies the same validation,
legacy launch guard and static ``liquidsoap --check`` preflight the encoder
manager would apply to a fresh candidate, and reports what the manager will do
with the persisted last-known-good (LKG).

Safety properties, all enforced by construction:

* never opens an ALSA device or connects to any destination (``liquidsoap
  --check`` is a static parse; see encoders/services/preflight.py);
* never touches the live script directory, the candidate directory, the audio
  state files or the LKG store -- the rendered text exists only in a private
  0700 temporary directory that is removed on exit;
* never prints a script line, a credential or an LKG script: the output is
  counts, marker names, fingerprints and verdicts only;
* changes nothing in the database.

Exit status is non-zero when any group would be refused or fail preflight.

``--writer-state-only`` / ``--require-writer-stopped`` additionally prove that the
retired Legacy Aircheck writer is gone (no open handle on its working file, buffer
not changing).  The supported transition stops ``isadoraair-encoders`` before the
install because that writer has no size limit of its own and its only limiter,
``maintain_aircheck_buffer``, is removed by the install.
"""
import shutil
import tempfile
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from encoders.models import Encoder
from encoders.services import legacy_guard, legacy_writer, lkg, preflight
from encoders.services.encoder_manager import (
    DEFAULT_INPUT_DEVICE,
    _group_by_input_device,
    _slug,
    build_liquidsoap_script,
)
from encoders.services.validation import validate_full_configuration
from hardware.models import AudioPipeline


def _lkg_status(slug):
    """(verdict, accepted_fingerprint, quarantine_candidates) -- metadata only."""
    versions_dir = lkg._versions_dir(slug)
    legacy_versions = []
    if versions_dir.is_dir():
        for entry in sorted(versions_dir.iterdir()):
            script = entry / "script.liq"
            if script.is_file() and legacy_guard.script_contains_legacy_aircheck(
                    script.read_text(encoding="utf-8")):
                legacy_versions.append(entry.name)
    script_text, meta = lkg.read_lkg(slug)
    if script_text is not None:
        return "valid clean LKG", (meta or {}).get("fingerprint"), legacy_versions
    if legacy_versions:
        return "legacy-bearing LKG: will be quarantined, not launchable", None, legacy_versions
    return "no valid LKG", None, legacy_versions


class Command(BaseCommand):
    help = ("Render and statically preflight the version-6 encoder scripts for the current configuration, "
            "and report how the persisted LKG will be treated. Opens no audio device, changes nothing.")

    def add_arguments(self, parser):
        parser.add_argument("--writer-state-only", action="store_true",
                            help="Only report whether a retired Legacy Aircheck writer is still running "
                                 "(no database access, no rendering); non-zero if one is.")
        parser.add_argument("--require-writer-stopped", action="store_true",
                            help="Also fail unless no retired Legacy Aircheck writer is running.")

    def _writer_state(self):
        """True when no legacy writer is running. Reads /proc link targets and file sizes only."""
        problems = legacy_writer.writer_problems()
        if problems:
            for problem in problems:
                self.stdout.write(f"legacy writer: RUNNING - {problem}")
            return False
        self.stdout.write("legacy writer: none (no open handle on the working file, buffer not changing)")
        return True

    def handle(self, *args, **options):
        if options["writer_state_only"]:
            if not self._writer_state():
                raise CommandError("A retired Legacy Aircheck writer is still running; stop "
                                   "isadoraair-encoders before installing the retirement release.")
            return
        diagnostics = bool(AudioPipeline.load().audio_gap_diagnostics_enabled) \
            if AudioPipeline.objects.exists() else False
        groups = _group_by_input_device(Encoder.objects.filter(enabled=True))
        if not groups:
            raise CommandError("No enabled encoder groups are configured.")
        self.stdout.write(f"config format version: {lkg.ENCODER_CONFIG_FORMAT_VERSION}")
        scratch = Path(tempfile.mkdtemp(prefix="isadoraair-retirement-check-"))
        scratch.chmod(0o700)
        failed = False
        try:
            for input_device, encoders in sorted(groups.items()):
                failed |= not self._check_group(scratch, input_device, encoders, diagnostics)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        if options["require_writer_stopped"] and not self._writer_state():
            failed = True
        if failed:
            raise CommandError("At least one encoder group would be refused or fail preflight, "
                               "or a retired Legacy Aircheck writer is still running.")

    def _check_group(self, scratch, input_device, encoders, diagnostics):
        slug = _slug(input_device)
        shared = input_device == DEFAULT_INPUT_DEVICE
        self.stdout.write(f"group: {input_device}")
        errors = validate_full_configuration(encoders)
        if errors:
            self.stdout.write(f"  validation: FAILED ({len(errors)} problem(s))")
            return False
        script = build_liquidsoap_script(
            input_device, encoders, shared_capture=shared,
            generation="retirement-readiness", audio_gap_diagnostics_enabled=diagnostics)
        markers = legacy_guard.find_legacy_aircheck_markers(script)
        self.stdout.write(f"  rendered legacy markers: {len(markers)}"
                          + (f" ({', '.join(markers)})" if markers else ""))
        if markers:
            return False
        desired = lkg.compute_fingerprint(
            input_device, encoders, audio_gap_diagnostics_enabled=diagnostics and shared)
        verdict, accepted_fp, legacy_versions = _lkg_status(slug)
        self.stdout.write(f"  desired fingerprint: {desired[:12]}")
        self.stdout.write(f"  last-known-good: {verdict}")
        if legacy_versions:
            self.stdout.write(f"  legacy-bearing LKG versions: {len(legacy_versions)}")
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
