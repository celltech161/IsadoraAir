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
| Endpoints / commands | Removed routes: `GET /api/aircheck/status/` (`aircheck:api-status`), `POST /api/aircheck/start/` (`api-start`), `POST /api/aircheck/stop/` (`api-stop`) and their handlers in `aircheck/views.py`. Removed commands: `maintain_aircheck_buffer`, `maintain_aircheck_recovery`. Removed modules: `aircheck/services/` (`recorder`, `recovery`), `aircheck/views.py`. Kept: `/api/aircheck/manual/status/`, `/api/aircheck/manual/command/` (both gated by `aircheck.control`). |
| Models | `AircheckConfig` / `AircheckSession` and their rows are kept as read-only history (admin: view only, even for a superuser). No migration. |
| Monitoring | The legacy card, polling and assets are removed. `ensure_run_tmpfs_monitor_check()` moved to `monitoring/services/run_check.py` and runs when the monitoring service starts (the `/run` tmpfs capacity check is retained). |
| systemd | The four `isadoraair-aircheck-{buffer,recovery}.{service,timer}` templates are **inert compatibility units** (`ExecStart=/bin/true`; timers `OnCalendar=2000-01-01 00:00:00 UTC`, `Persistent=false`, `RemainAfterElapse=yes`). Same names, same protected policy (generation 16, no policy change, no manual Git advance). |
| Backup | The music exclusion is unchanged. Published legacy recordings stay in the Library. |

New operator tools (all read-only or dry-run by default):

* `manage.py check_encoder_retirement_readiness` - section 6 (`--writer-state-only` proves the legacy writer is stopped).
* `manage.py export_legacy_aircheck_provenance [--hash-files]` - JSON of the historical rows and files.
* `deploy/preserve_legacy_aircheck_evidence.sh` - section 5.

## 2. The legacy writer and why the transition is controlled

### 2.1 Verified behaviour of the r0152 writer (source evidence)

All references are to r0152 `2100a46` unless stated. *Verified* = read in source;
*assumed* = not exercised on a station.

| Question | Finding |
|---|---|
| Does the Liquidsoap writer have its own size or duration limit? | **No (verified).** `_aircheck_block()` (`encoders/services/encoder_manager.py:739-781`) builds one `output.file(id=..., fallible=true, flush=true, reopen_delay={0.}, <format>, "/run/isadoraair/aircheck-current.audio", source)`. It passes no size, duration or rotation argument, and nothing else in the script closes or truncates the file. |
| How is the 64 MiB limit enforced? | **Only externally (verified).** `AIRCHECK_WORKING_FILE_MAX_BYTES = 64 * 1024 * 1024` (`aircheck/services/recorder.py:114`) is read by `maintain_idle_buffer()` (`recorder.py:1124-1210`), which runs once a minute from `isadoraair-aircheck-buffer.timer` (`OnBootSec=1min`, `OnUnitActiveSec=1min`) through `manage.py maintain_aircheck_buffer`. When the file is at or above the limit and no session is active it sends `aircheck.reopen` over the telnet server (`recorder.py:1203`). The source comment calls the limit "a cut trigger rather than a mathematical hard maximum". |
| What happens when the maintenance command is unavailable while the writer stays active? | **Unbounded growth (verified from the code path; growth not measured on a station).** Nothing else sends `reopen`. `/run/isadoraair` is created by `deploy/isadoraair-tmpfiles.conf` with no age-based cleanup, and the file lives on `/run` tmpfs, so it grows until `/run` is full. At the configured default bitrates (HE-AAC 64k, MP3 320k, FLAC/WAV lossless; `aircheck/models.py:16-24`) that is roughly 29 MB/h, 144 MB/h and several hundred MB/h; the time to fill depends on the host's `/run` size and is only a delay, not a bound. |
| Can the maintenance command become unavailable before the compatibility units are installed? | **Yes (verified).** The updater advances the source first (`isadoraair_updater/executor.py:1850-1863`, `_advance_source` at `:1063`), and only later runs `systemd.reconcile` (`:1872-1875`). From the moment the source moves, the still-installed r0152 buffer service runs `manage.py maintain_aircheck_buffer` against a checkout that no longer has the command. It fails every minute while the old writer keeps running. Installing the inert units later does not help: they do not perform maintenance. |
| What is the actual updater order? | Source advance (`:1850-1863`) -> `collectstatic` if declared (`:1865`) -> `systemd.reconcile` installs changed units and runs one `daemon-reload` (`:1872-1875`) -> restarts of the services the **release manifest** declares, in the closed order gunicorn, engine, monitoring, spoken-render-worker, active-message-worker, **encoders**, rbds (`release.py` `RESTART_ORDER`; `executor.py:1876-1895`, `systemd.py:183-194` `restart_declared`) -> postflight identity/schema/HTTP checks (`:1897-1905`). Encoders restart late in the sequence. There is **no rollback**: a failure raises, `store.fail(...)` records it with `manual=True` once the mutation boundary is crossed, and the remaining steps do not run. An interrupted restart is recorded as `AMBIGUOUS_INTERRUPTED_SERVICE_RESTART` (`:1881-1888`). The updater does not require the encoder service to be active or inactive before it starts: the only unit-state check is `verify_unit` after a restart (`systemd.py:218-264`, requires `ActiveState=active` for a `simple` service). |
| Does the install restart the encoders by itself? | **Only if the release manifest lists `isadoraair-encoders` in `services_requiring_restart`** (`updatecenter/planner.py:579`, `release.py:936-967`). The retirement release changes `encoders/`, so its manifest must declare it (release-preparation requirement, section 8). |
| Can an interrupted update leave an old writer running without maintenance? | **Yes (verified).** Any failure or interruption between source advance and the encoder restart leaves the old encoder manager and its Liquidsoap child running (the updater never stops them) while the maintenance command is gone. |
| Can the old manager or child relaunch the legacy writer during an interrupted transition? | **Yes (verified from source).** The running manager has the r0152 modules loaded in memory, so advancing the checkout does not change its behaviour. On a child exit `_handle_exit` (`encoder_manager.py:2078`) schedules a retry and `_launch_group` (`:2210`) relaunches from the in-memory `build_liquidsoap_script(host_aircheck=True)` or from the persisted v5 LKG on disk, which still contains the legacy branch. Systemd also restarts the manager after a crash (`Restart=on-failure`, `RestartSec=5`), but a restarted manager runs the new code and cannot launch the legacy writer. |
| What does stopping `isadoraair-encoders` do? | **Removes the writer (verified).** The service has no `KillMode` override, so systemd kills its whole control group; the manager's own stop path terminates each child (`terminate()`, a 5 s wait, then `kill()`, `encoder_manager.py:~1470-1480`). A manual `systemctl stop` is not a failure, so `Restart=on-failure` does not restart it. No other unit, timer or Python code in the tree restarts `isadoraair-encoders`; only the updater's declared restart does. |

**Conclusion.** The earlier text ("a prolonged transition is bounded by the writer's own `/run` buffer"; "before restart there is nothing to undo") was wrong. An in-place install with the encoders running is **not a supported transition**: it can leave an unmaintained legacy writer, and an old manager can even relaunch one. Neither a prompt restart, a finite tmpfs, nor the existing `/run` capacity alarm is accepted as enforcement.

### 2.2 The supported transition: stop the writer before the install

The invariant is: **no supported transition or documented failure state leaves a legacy writer running without effective buffer maintenance.** It holds by removing the writer *before* the maintenance is removed:

1. The operator stops `isadoraair-encoders` (this also ends the writer) after the checks that need it running.
2. The install then runs with no writer. A failure at any updater step leaves the encoders stopped, which is safe (no writer, no growth).
3. The encoders are started only on the new code (updater restart, or by hand), where the legacy guard makes launching a legacy writer impossible.
4. If the install never advances the source, the abort is to start the encoders on the **old** code, where the old timers and commands are still intact.

Cost, stated plainly: all stream groups are off air from the stop until the encoders start again, which is the whole install (source fast-forward, optional `collectstatic`, unit reconcile, then the earlier service restarts) plus the new manager's startup and candidate probation. That is longer than the roughly in-place restart the previous procedure assumed; the duration was **not measured** and must be recorded at the station. Plan it for a low-impact window and announce it.

The independent recorder is not stopped by this. Its readiness is judged from the producer's PCM substream (`aircheck/manual/source.py`), not from the encoder service; this was read in source, not exercised.

## 3. LKG transition (Option A, fix-forward)

On the first manager start on the new code, per group:

1. `_launch_group` quarantines legacy-bearing LKG versions (contained: an `OSError` is logged and raised as a monitor event, never fatal).
2. With no valid LKG the launch is a **candidate** under the normal probation.
3. On probation success the v6 script is promoted to LKG.

There is deliberately **no fallback to a legacy script**. If the first v6 candidate fails the group stays down and the failure is recorded. The fix is forward: correct the cause and restart `isadoraair-encoders` on the new code. Once the source has advanced, never restore, copy or launch a legacy-bearing script, and never roll the checkout back to r0152 to "get the old encoder back": that path would resurrect the unmaintained writer. `check_encoder_retirement_readiness` (section 6, step 4) exists so a bad candidate is found before the encoders are stopped.

## 4. Interruption terms (expected vs. measured)

These are different things and are not interchangeable:

* **Liquidsoap startup** (a process starts and opens its sources; observed in prior launches as roughly 8-12 s for airtap, not re-measured here).
* **Candidate probation** (the manager's qualification window before it promotes a script, roughly 25 s for a new candidate, not re-measured here). Probation is a manager state; the stream may already be carrying audio during it.
* **Actual listener interruption.** Under this procedure it starts when the encoders are stopped (step 6 below) and ends when each destination reconnects. It is **not measured**; record the real stop and reconnect times at each station. Do not quote the startup/probation figures as an outage figure.

Other groups: their fingerprints also change under v6, so each gets a fresh candidate launch on the first start. The format bump itself causes no later restart.

## 5. Preserving the KOGR Session 37 evidence

Run on KOGR **before** the encoders are stopped, from a release checkout (never write under `/opt/isadoraair`). The script only reads the Library, names every source file explicitly (no glob, no recursion), refuses an evidence directory inside or containing the Library/Aircheck/waveform/recorder trees, a non-empty directory or any symlink, copies the five ADTS segments, `segments.ffconcat` and the hidden partial M4A, hashes before and after, verifies with `sha256sum --check --strict`, and re-hashes the sources. This engineering assignment does **not** execute it.

```bash
# 1. Dry run: prints every source with byte counts and writes nothing.
deploy/preserve_legacy_aircheck_evidence.sh \
    --source-dir /srv/isadoraair/music/Aircheck \
    --evidence-dir /srv/isadoraair/evidence/legacy-aircheck-session37-KOGR
```

```bash
# 2. Provenance export (read-only): historical config/session rows, Library tracks, file facts with SHA-256.
cd /path/to/verified-release-checkout
/opt/isadoraair/venv/bin/python manage.py export_legacy_aircheck_provenance --hash-files \
    > /srv/isadoraair/evidence/legacy-aircheck-provenance-KOGR.json
```

Before step 3, assemble the record list:

* **Historical incident reports and provenance.** Pass every relevant existing report as its own `--record /absolute/path` (the Session 37 incident and investigation reports, the 2026-11-24 audit notes, and the provenance export from step 2). Do not add a directory: each record is one named regular file.
* **Surviving published legacy recordings.** Inventory **both** published legacy recordings in place with `--inventory` (hashed, not copied, never moved). Name them from the provenance export's `library_tracks`/`files` entries (they match `aircheck-YYYYMMDD-HHMMSS.<ext>`); do not infer them from a glob. The earlier example named only `aircheck-20261124-203605.m4a`; add the second surviving recording by its exact path.

```bash
# 3. Execute. Repeat --record and --inventory once per file.
deploy/preserve_legacy_aircheck_evidence.sh --execute \
    --source-dir /srv/isadoraair/music/Aircheck \
    --evidence-dir /srv/isadoraair/evidence/legacy-aircheck-session37-KOGR \
    --record /srv/isadoraair/evidence/legacy-aircheck-provenance-KOGR.json \
    --record /absolute/path/to/each/incident-report \
    --inventory /srv/isadoraair/music/Aircheck/aircheck-20261124-203605.m4a \
    --inventory /srv/isadoraair/music/Aircheck/<second-surviving-legacy-recording>
```

Record the printed `SHA256SUMS` digest. Nothing is moved or deleted; the published legacy recordings stay in the Library. Do not touch the independent recorder's staging, publication or recovery directories.

**Operator acceptance requirement (independent copy).** The evidence directory is on the station. Acceptance of this step additionally requires a copy stored **independently of the station** (another host or removable media of the operator's choosing), re-verified there with `cd <copy> && sha256sum --check --strict SHA256SUMS`, with the verification output and the `SHA256SUMS` digest recorded. This does not change the automated backup policy, which keeps excluding the music tree. Do not proceed to the encoder stop until this is done.

Diagnostics stay credential-safe throughout: no command here prints a script line, a destination credential or an LKG script; outputs are counts, names, hashes and verdicts.

## 6. Station convergence runbook (KOGR)

Everything here is an **operator action on the station**; the release does none of it by itself. Do not run it as part of the engineering review.

1. **Baseline.** Note the installed release and commit (`git -C /opt/isadoraair rev-parse HEAD` must be the r0152 commit), protected generation (16), encoder and destination status, the independent recorder's state, and that the last backup succeeded. Confirm `isadoraair-aircheck-buffer.timer` is active.
2. **No active recording.** Neither recorder may be recording and no legacy session may be running. Do not proceed mid-recording.
3. **Preserve evidence** (section 5): dry run, provenance export, execute, and the independent verified copy.
4. **Pre-stop validation** (read-only; run from a separate verified release checkout with the production venv and environment, as the application user). The encoders must still be running for the old LKG to be assessed:

   ```bash
   /opt/isadoraair/venv/bin/python manage.py check_encoder_retirement_readiness
   ```

   Expect, for every enabled group: no validation problems, `rendered legacy markers: 0`, `preflight: ok`, a `launch kind on restart` and the fdkaac need. Non-zero exit = **stop**; do not stop the encoders or install.
5. **Confirm the release manifest declares `isadoraair-encoders` in `services_requiring_restart`** (section 8). If it does not, do not proceed: the install would not start the encoders again.
6. **Stop the legacy writer** (this is when listener interruption begins; note the time):

   ```bash
   sudo systemctl stop isadoraair-encoders
   ```

   Then prove it, as the application user:

   ```bash
   systemctl is-active isadoraair-encoders        # expect: inactive
   /opt/isadoraair/venv/bin/python manage.py check_encoder_retirement_readiness --writer-state-only
   ```

   The second command must print `legacy writer: none` and exit 0. If it reports a running writer, do not install; stop the process holding the file via the service, never by `rm`/`kill` of arbitrary pids, and re-check. Re-check `is-active` immediately before starting the install.
7. **Install** through the Update Center. The updater advances the source, reconciles the four inert units (nothing is enabled or started for them), restarts the declared services in order, and starts `isadoraair-encoders` on the new code last, then runs its postflight checks.
8. **Verify** (all must hold; note the time each destination reconnects):
   * the updater job succeeded and HEAD is the release commit;
   * all enabled destinations connected;
   * the v6 script promoted to LKG (`check_encoder_retirement_readiness` shows a valid clean LKG; legacy versions appear only under `quarantine-legacy-aircheck`);
   * no legacy markers in the live script, nothing listening on the old telnet port (`:1234`), no process holding `/run/isadoraair/aircheck-current.audio`, and the file not changing (`--writer-state-only`);
   * the independent recorder reports `capture_ready` and a **short test recording** completes and appears in the Library.
9. **Disable the inert timers** (tidy-up, after convergence): `sudo systemctl disable --now isadoraair-aircheck-buffer.timer isadoraair-aircheck-recovery.timer`.
10. **Remove obsolete `/run` files**, only now, after step 8 confirms no process holds them: `/run/isadoraair/aircheck-current.audio`, `/run/isadoraair/aircheck.lock`, `/run/isadoraair/aircheck_buffer_state.json` (exact names, no globs).
11. **Fresh backup** and confirm it succeeds. (A protected-runtime generation change would require a recovery-payload refresh; this release does not change the generation.)

### 6.1 Abort and fix-forward by state

| State | Writer | Safe action |
|---|---|---|
| **A. Before step 6** (nothing stopped) | Old writer, maintained by the old timers | Abort freely; change nothing. |
| **B. Pre-install abort** (encoders stopped, install not started, or the job failed before `source_advanced`, e.g. validation, fetch, preflight) | None | Check `git -C /opt/isadoraair rev-parse HEAD` is still the r0152 commit and the old timer is active, then `sudo systemctl start isadoraair-encoders`. This is the pre-retirement state with its maintenance intact; the old LKG and old code are still consistent. Re-plan the window. |
| **C. Interrupted or failed install, source advanced, convergence incomplete** (failure at `collectstatic`, unit reconcile or any service restart, or an `AMBIGUOUS_INTERRUPTED_SERVICE_RESTART`) | None (encoders still stopped; the updater never starts them before its own encoder restart) | Do **not** start the old code and do not roll the checkout back. Resolve the recorded failure as the Update Center instructs (it is `manual=True` here), confirm HEAD is the release commit, then either let a re-run complete the declared restarts or `sudo systemctl start isadoraair-encoders` on the new code. A start on the new code cannot launch a legacy writer. |
| **D. Failed first v6 candidate** (encoders running on new code, a group down) | None | Fix-forward only: read the group failure in Monitoring (credential-safe), correct the cause (configuration, source, destination), `sudo systemctl restart isadoraair-encoders`. No legacy fallback and no legacy LKG, ever. Quarantined versions stay as evidence. |
| **E. Successful convergence** | None | Steps 8-11. |
| **F. Out-of-procedure install** (the encoders were left running and the source advanced) | Old writer, **unmaintained** | Not a supported path, but recover immediately: `sudo systemctl restart isadoraair-encoders` (the new code starts; the old child is terminated), then `--writer-state-only` and step 8. The `/run` capacity check is only a detective alarm, never the control. |

If the stop in step 6 is not acceptable for the station's schedule, do not install; there is no supported in-place alternative.

## 7. WRJE

The same, but first run **inventory only**: a dry run of the preserve script (the Session 37 files will not exist there and the script exits non-zero on missing files, which is the expected result), `export_legacy_aircheck_provenance --hash-files`, and `check_encoder_retirement_readiness`. Preserve any legacy session evidence that exists, and the independent verified copy, before stopping anything. WRJE runs at 48 kHz (KOGR 44.1 kHz); the check reports its own groups. The same stop-before-install sequence and state table apply.

## 8. Release preparation requirements (for the later release work)

* The release manifest must list `isadoraair-encoders` in `services_requiring_restart`, so the installed release starts the encoder service again after the declared earlier restarts.
* The release notes must carry the section 6 stop-before-install instruction as a mandatory pre-install step and state that the install must not run with the encoder service active.
* No signed-policy change and no protected-runtime generation change are required or made (section 1, systemd row). A general signed unit-retirement capability remains the deployment/updater project's.

## 9. Residual limitations

* Real Liquidsoap, systemd and VM behaviour were not exercised by this change's automated tests (scripts are rendered and statically validated; `Popen` is mocked). A bounded native qualification needs a separate VM approval; the first v6 candidate's real qualification is part of it.
* The unmaintained-writer growth rate and the real interruption duration were not measured.
* The guard is lexical: a hand-edited custom script that builds the markers at runtime from string concatenation would not be recognised (no supported path to the legacy recorder exists in this codebase).
* `--writer-state-only` inspects only processes owned by the calling user (the application user runs the encoder service); run it as that user. It reads link targets and file sizes only.
* The operator stop depends on the operator following the sequence; the updater cannot enforce it (state F documents the recovery).
* `systemd-analyze verify` cannot run inside the kernel test sandbox (it creates `/run/systemd`); it was run outside the sandbox on rendered copies.
* Permanent removal of the four unit names, and a general signed-retirement capability, belong to the deployment/updater project.
* A Shoutcast destination password was exposed in an earlier investigation transcript (not by this change). Consider rotating it; this work did not.
