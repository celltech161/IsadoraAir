# Legacy Aircheck retirement (2.1-A)

The **independent recorder** (`isadoraair-manual-aircheck.service`, see
`docs/MANUAL_AIRCHECK.md`) is the only supported Aircheck. The old recorder that
lived inside the encoder's Liquidsoap process is removed. Nothing is renamed:
the `aircheck` app, the `aircheck.control` capability, the Library `Aircheck`
category, the shared capture/diagnostics machinery and the historical
migrations all stay.

If the independent recorder misbehaves the fallback is to **disable it and
repair it** (`docs/MANUAL_AIRCHECK.md`); there is no second recorder to fall
back to.

## 1. What changed

| Area | After 2.1-A |
|---|---|
| Liquidsoap script | No `output.file` recording branch, no `aircheck_*` helpers, no telnet server (`settings.server.telnet`, `server.register`). `build_liquidsoap_script(..., shared_capture=, ...)` replaces the overloaded `host_aircheck` flag. |
| Encoder config version | `ENCODER_CONFIG_FORMAT_VERSION` 5 -> 6. Every group's fingerprint changes (see section 4). |
| Launch guard | `encoders/services/legacy_guard.py` refuses any script with a legacy marker on **every** launch path (fast path, candidate, rejected-fingerprint fallback, prelaunch fallback, rollback, generation substitution, reconciliation) and in LKG read/write/candidate/preflight. It tokenises: comments and string contents are ignored, an unterminated string fails closed. Markers are reported by name only, never by line. |
| LKG | A persisted LKG that contains legacy markers is non-launchable. `quarantine_legacy_lkg` moves it (modes, bytes and hash preserved, directory 0700) to `LKG_DIR/<slug>/quarantine-legacy-aircheck/<version>` with a `NON-LAUNCHABLE-EVIDENCE.txt` note, and never prunes it. |
| Endpoints / commands | `/api/aircheck/api-status|start|stop`, `maintain_aircheck_buffer`, `maintain_aircheck_recovery`, `aircheck.services.*`, `aircheck.views` are gone. `aircheck.control` now gates `POST /api/aircheck/manual/command/`. |
| Models | `AircheckConfig` / `AircheckSession` and their rows are kept as read-only history (admin: view only, even for a superuser). No migration. |
| Monitoring | The legacy card, polling and assets are removed. `ensure_run_tmpfs_monitor_check()` moved to `monitoring/services/run_check.py` and runs when the monitoring service starts (the `/run` tmpfs capacity check is retained). |
| systemd | The four `isadoraair-aircheck-{buffer,recovery}.{service,timer}` templates are **inert compatibility units** (`ExecStart=/bin/true`; timers `OnCalendar=2000-01-01 00:00:00 UTC`, `Persistent=false`, `RemainAfterElapse=yes`). Same names, same protected policy (generation 16, no policy change, no manual Git advance). |
| Backup | The music exclusion is unchanged. Published legacy recordings stay in the Library. |

New operator tools (all read-only or dry-run by default):

* `manage.py check_encoder_retirement_readiness` - section 6, step 4.
* `manage.py export_legacy_aircheck_provenance [--hash-files]` - JSON of the historical rows and files.
* `deploy/preserve_legacy_aircheck_evidence.sh` - section 5.

## 2. Why the transition needs care

The running station is on r0152: the encoder child (Liquidsoap) still holds the
legacy recording branch and the old LKG contains it. Installing the release
changes code, not the running child. The child keeps writing
`/run/isadoraair/aircheck-current.audio` until the encoder service restarts it.

The Liquidsoap child and the independent recorder both capture the airtap
source. The preflight in this release is static (`liquidsoap --check`, never
opens ALSA), and no step below starts a second live capture.

## 3. LKG transition (Option A, fix-forward)

On the first manager start after install, per group:

1. `_launch_group` quarantines legacy-bearing LKG versions (contained: an
   `OSError` is logged and raised as a monitor event, never fatal).
2. With no valid LKG the launch is a **candidate** under the normal probation
   (about 25 s probation plus 8-12 s Liquidsoap startup for airtap).
3. On probation success the v6 script is promoted to LKG.

There is deliberately **no fallback to a legacy script** during the first v6
probation: if the first v6 candidate fails the group stays down and the failure
is recorded. The fix is forward: correct the cause and restart
`isadoraair-encoders`. `check_encoder_retirement_readiness` (step 4) exists so a
bad candidate is found **before** the running child is stopped.

## 4. Expected interruption and format-bump restarts

* Airtap (shared capture): one encoder restart, about 35-40 s of off-air
  encoder output (stream reconnects), on the first start of the new code.
* Other groups: their fingerprints also change under v6, so each gets a fresh
  candidate launch on that same first manager start; each is a normal
  candidate launch of that group only. No additional restart afterwards.
* The format bump does not by itself cause any later restart. Only a real
  configuration change does.

## 5. Preserving the KOGR Session 37 evidence

Run on KOGR **before** installing, from a release checkout (never write under
`/opt/isadoraair`). The script only reads the Library, names every source file
explicitly (no glob, no recursion), refuses an evidence directory inside or
containing the Library/Aircheck/waveform/recorder trees, a non-empty directory
or any symlink, copies the five ADTS segments, `segments.ffconcat` and the
hidden partial M4A, hashes before and after, verifies with
`sha256sum --check --strict`, and re-hashes the sources.

```bash
# 1. Dry run: prints every source with byte counts and writes nothing.
deploy/preserve_legacy_aircheck_evidence.sh \
    --source-dir /srv/isadoraair/music/Aircheck \
    --evidence-dir /srv/isadoraair/evidence/legacy-aircheck-session37-KOGR
```

```bash
# 2. Provenance export (read-only), kept beside the evidence.
cd /path/to/verified-release-checkout
/opt/isadoraair/venv/bin/python manage.py export_legacy_aircheck_provenance --hash-files \
    > /srv/isadoraair/evidence/legacy-aircheck-provenance-KOGR.json
```

```bash
# 3. Execute, naming the incident/provenance records and inventorying the published recordings in place.
deploy/preserve_legacy_aircheck_evidence.sh --execute \
    --source-dir /srv/isadoraair/music/Aircheck \
    --evidence-dir /srv/isadoraair/evidence/legacy-aircheck-session37-KOGR \
    --record /srv/isadoraair/evidence/legacy-aircheck-provenance-KOGR.json \
    --inventory /srv/isadoraair/music/Aircheck/aircheck-20261124-203605.m4a
```

Record the printed `SHA256SUMS` digest. Nothing is moved or deleted; the
published legacy recordings stay in the Library. Do not touch the independent
recorder's staging, publication or recovery directories.

## 6. Station convergence runbook (KOGR)

Everything here is an **operator action on the station**; the release does none
of it by itself.

1. **Baseline.** Note installed release, protected generation (16), encoder and
   destination status, `systemctl status isadoraair-encoders`, and the
   independent recorder's state. Confirm the last backup succeeded.
2. **No active recording.** Confirm neither recorder is recording (independent
   recorder idle; no legacy session running). Do not proceed mid-recording.
3. **Preserve evidence.** Section 5 (dry run, provenance export, execute).
4. **Pre-restart validation.** From a separate verified release checkout with
   the production venv and environment (read-only; prints no script text):

   ```bash
   /opt/isadoraair/venv/bin/python manage.py check_encoder_retirement_readiness
   ```

   Expect, for every enabled group: no validation problems, `rendered legacy
   markers: 0`, `preflight: ok`, a `launch kind on restart` (candidate where the
   old LKG will be quarantined) and the fdkaac need. Non-zero exit =
   **stop**; do not install.
5. **Install** the release through the Update Center (the four units are
   replaced with inert versions; nothing is enabled or started by the updater).
6. **Transition window.** Between the install and the encoder restart the old
   child still writes the legacy buffer. The timers are inert and no longer
   run the buffer/recovery commands, so a long gap is bounded by the writer's
   own `/run` buffer. Restart promptly:
   `sudo systemctl restart isadoraair-encoders`.
   * **Abort / fix-forward by state:** before restart - nothing to undo, the
     old child keeps running; after restart, failed first candidate - correct
     the cause and `sudo systemctl restart isadoraair-encoders` again (there is
     no legacy fallback by design); never restore a legacy script.
7. **Verify** (all must hold):
   * all enabled destinations connected;
   * the v6 script promoted to LKG (`check_encoder_retirement_readiness` shows
     a valid LKG; legacy versions listed only under `quarantine-legacy-aircheck`);
   * no legacy markers in the live script, nothing listening on the old
     telnet port (`:1234`), and no growing `/run/isadoraair/aircheck-current.audio`;
   * the independent recorder reports `capture_ready` and a **short test
     recording** completes and appears in the Library.
8. **Disable the inert timers** (optional tidy-up, after convergence):
   `sudo systemctl disable --now isadoraair-aircheck-buffer.timer isadoraair-aircheck-recovery.timer`.
9. **Remove obsolete `/run` files**, only now, after confirming no process
   writes them: `/run/isadoraair/aircheck-current.audio`,
   `/run/isadoraair/aircheck.lock`, `/run/isadoraair/aircheck_buffer_state.json`
   (exact names, no globs).
10. **Fresh backup** and confirm it succeeds. (A protected-runtime generation
    change would require a recovery-payload refresh; this release does not
    change the generation.)

## 7. WRJE

The same, but first run **inventory only**: dry-run of the preserve script
(Session 37 files will not exist - it exits non-zero on missing files, which is
the expected result), `export_legacy_aircheck_provenance --hash-files`, and
`check_encoder_retirement_readiness`. Preserve any legacy session evidence that
exists before installing. WRJE runs at 48 kHz (KOGR 44.1 kHz); the check
reports its own groups.

## 8. Residual limitations

* Real Liquidsoap, systemd and VM behaviour were not exercised by this change's
  automated tests (scripts are rendered and statically validated; `Popen` is
  mocked). A bounded native qualification needs a separate VM approval.
* The guard is lexical: a hand-edited custom script that builds the markers at
  runtime from string concatenation would not be recognised (such a script has
  no supported path to the legacy recorder in this codebase).
* `systemd-analyze verify` cannot run inside the kernel test sandbox (it
  creates `/run/systemd`); it was run outside the sandbox on rendered copies.
* Permanent removal of the four unit names, and a general signed-retirement
  capability, belong to the deployment/updater project.
* A Shoutcast destination password was exposed in an earlier investigation
  transcript (not by this change). Consider rotating it; this work did not.
