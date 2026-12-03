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
| LKG | A persisted LKG that contains legacy markers is non-launchable. `quarantine_legacy_lkg` moves it (modes, bytes and hash preserved, directory 0700) to `LKG_DIR/<slug>/quarantine-legacy-aircheck/<version>` with a `NON-LAUNCHABLE-EVIDENCE.txt` note, and never prunes it. A version that cannot be read or decoded is kept in place, never launched and never pruned; it does not block a clean LKG or a fresh candidate. |
| Endpoints / commands | Removed routes: `GET /api/aircheck/status/` (`aircheck:api-status`), `POST /api/aircheck/start/` (`api-start`), `POST /api/aircheck/stop/` (`api-stop`) and their handlers in `aircheck/views.py`. Removed commands: `maintain_aircheck_buffer`, `maintain_aircheck_recovery`. Removed modules: `aircheck/services/` (`recorder`, `recovery`), `aircheck/views.py`. Kept: `/api/aircheck/manual/status/`, `/api/aircheck/manual/command/` (both gated by `aircheck.control`). |
| Models | `AircheckConfig` / `AircheckSession` and their rows are kept as read-only history (admin: view only, even for a superuser). No migration. |
| Monitoring | The legacy card, polling and assets are removed. `ensure_run_tmpfs_monitor_check()` moved to `monitoring/services/run_check.py` and runs when the monitoring service starts (the `/run` tmpfs capacity check is retained). |
| systemd | The four `isadoraair-aircheck-{buffer,recovery}.{service,timer}` templates are **inert compatibility units** (`ExecStart=/bin/true`; timers `OnCalendar=2000-01-01 00:00:00 UTC`, `Persistent=false`, `RemainAfterElapse=yes`). Same names, same protected policy (generation 16, no policy change, no manual Git advance). |
| Backup | The music exclusion is unchanged. Published legacy recordings stay in the Library. |

New operator tools (both read-only):

* `manage.py check_encoder_retirement_readiness` - the three transition gates of section 6 (default: ready to stop; `--encoders-stopped`: ready to install; `--converged`: done).
* `manage.py export_legacy_aircheck_provenance [--hash-files]` - JSON of the historical rows and files (section 5).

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

The invariant is: **no supported transition or documented failure state leaves a legacy writer running without its buffer maintenance.** It holds by removing the writer *before* the maintenance is removed, and by never starting the encoders again until the code they will run is established:

1. The operator **disables** `isadoraair-encoders` (no boot start while the transition is incomplete; the updater's explicit `systemctl restart` still starts a disabled unit) and **stops** it. Stopping ends the manager and every process in its cgroup, Liquidsoap included.
2. `check_encoder_retirement_readiness --encoders-stopped` proves it from systemd: unit inactive, no main/control process, no queued job, unit disabled, the service cgroup gone or empty, nothing listening on the legacy telnet port `127.0.0.1:1234`. Anything it cannot read is INDETERMINATE, which blocks the install like a running writer.
3. On the supported r0152 path, the installer starts `isadoraair-encoders` in its declared restart after source advancement and unit reconciliation. The legacy guard refuses legacy scripts on the new code.
4. Every failure is resolved by its recorded milestones (section 6.1), never by a blind restart.

Cost, stated plainly: every stream group is off air from the stop until the new encoders connect, which is the whole install plus the new manager's startup and candidate probation. The duration was **not measured**; record it at the station and plan a low-impact window.

The independent recorder is not stopped by this. Its readiness is judged from the producer's PCM substream (`aircheck/manual/source.py`), not from the encoder service.

## 3. LKG transition (Option A, fix-forward)

On the first manager start on the new code, per group:

1. `_launch_group` classifies every stored LKG version: `clean`, `legacy`, `unclassifiable` (unreadable file or directory, undecodable bytes) or `no_script`. Legacy versions are moved to the quarantine directory; unclassifiable ones stay where they are. Neither is ever launched or pruned, each version is handled on its own, and any failure is logged and raised as a monitor event, never fatal. A clean current LKG or a fresh candidate proceeds regardless.
2. With no valid LKG the launch is a **candidate** under the normal probation.
3. On probation success the v6 script is promoted to LKG.

There is deliberately **no fallback to a legacy script**. If the first v6 candidate fails the group stays down and the failure is recorded. The fix is forward: correct the cause and restart `isadoraair-encoders` on the new code. Once the source has advanced, never restore, copy or launch a legacy-bearing script, and never roll the checkout back to r0152 to "get the old encoder back": that path would resurrect the unmaintained writer. The default `check_encoder_retirement_readiness` gate (section 6, step 5) exists so a bad candidate is found before the encoders are stopped.

## 4. Interruption terms (expected vs. measured)

These are different things and are not interchangeable:

* **Liquidsoap startup** (a process starts and opens its sources; observed in prior launches as roughly 8-12 s for airtap, not re-measured here).
* **Candidate probation** (the manager's qualification window before it promotes a script, roughly 25 s for a new candidate, not re-measured here). Probation is a manager state; the stream may already be carrying audio during it.
* **Actual listener interruption.** Under this procedure it starts when the encoders are stopped (step 6 below) and ends when each destination reconnects. It is **not measured**; record the real stop and reconnect times at each station. Do not quote the startup/probation figures as an outage figure.

Other groups: their fingerprints also change under v6, so each gets a fresh candidate launch on the first start. The format bump itself causes no later restart.

## 5. Preserving the KOGR Session 37 evidence (operator procedure, KOGR only)

This is a one-time, operator-supervised task, not a product feature. It must be complete and accepted **before** anything in section 6 is stopped. It reads and copies only; it never moves, renames or deletes an original. This engineering assignment does **not** execute it.

### 5.1 What is preserved

Exact sources, from the 2026-12-01 read-only KOGR inventory (`~/isadoraair-2.1-a-legacy-aircheck-retirement/kogr_legacy_files.txt`). Session 37 has **no database row** (it was deleted in admin), so these files are its only record.

| Bundle path | Source | Bytes |
|---|---|---|
| `session37/segment-000001.aac` | `/srv/isadoraair/music/Aircheck/.isadoraair-aircheck-staging/37/segment-000001.aac` | 67121152 |
| `session37/segment-000002.aac` | same directory, `segment-000002.aac` | 67379200 |
| `session37/segment-000003.aac` | same directory, `segment-000003.aac` | 67379200 |
| `session37/segment-000004.aac` | same directory, `segment-000004.aac` | 67424256 |
| `session37/segment-000005.aac` | same directory, `segment-000005.aac` | 27762688 |
| `session37/segments.ffconcat` | same directory, `segments.ffconcat` | 445 |
| `session37/.aircheck-20261124-220236.aircheck-partial-37.m4a` | `/srv/isadoraair/music/Aircheck/.aircheck-20261124-220236.aircheck-partial-37.m4a` | 294669735 |
| `legacy-files/aircheck-20261124-203605.m4a` | `/srv/isadoraair/music/Aircheck/aircheck-20261124-203605.m4a` (published, in the Library) | 784939 |
| `legacy-files/aircheck-20261128-134818.m4a` | `/srv/isadoraair/music/Aircheck/aircheck-20261128-134818.m4a` (published, in the Library) | 2422318 |
| `legacy-files/aircheck-20260720-230453.m4a` | `/srv/isadoraair/aircheck/aircheck-20260720-230453.m4a` (legacy-named, not in the Library) | 77989 |
| `legacy-files/aircheck-20260720-230527.mp3` | `/srv/isadoraair/aircheck/aircheck-20260720-230527.mp3` (legacy-named, not in the Library) | 45567 |
| `records/provenance.json` | `manage.py export_legacy_aircheck_provenance --hash-files` (historical config/session rows, Library tracks and file hashes) | - |
| `records/session37-investigation-README.md` | `~/isadoraair-aircheck-37-investigation-evidence/README.md` | - |
| `records/session37-investigation-SHA256SUMS` | `~/isadoraair-aircheck-37-investigation-evidence/SHA256SUMS` (118 entries) | - |
| `records/1.23-b-ARCHITECTURE_ASSESSMENT.md` | `~/isadoraair-1.23-aircheck-evidence/ARCHITECTURE_ASSESSMENT.md` | - |
| `records/2.1-a-inventory-REPORT.md` | `~/isadoraair-2.1-a-legacy-aircheck-retirement/REPORT.md` | - |
| `records/kogr_units.txt`, `kogr_runtime.txt`, `kogr_lkg_and_buffer.txt`, `kogr_db_readonly.txt`, `kogr_legacy_files.txt` | the same 2.1-A inventory directory (5 files; `kogr_runtime.txt` is the redacted copy) | - |
| `SOURCES.sha256` | Source digests bound to the exact bundle paths above, plus the digest of the newly generated provenance | - |

That is **22 files**, plus `SHA256SUMS` (every one of the 22) and `COMPLETE` (written last). If any byte count differs from the table, or a source is missing, stop and ask: the inventory is out of date. The published recordings stay in the Library; the bundle holds copies. The full Session 37 investigation directory (about 2.5 GB, including the recovery candidate) is preserved as-is in step 5.3.

### 5.2 Build the bundle on the station

As the application user, use a new directory outside the Library, the music tree and the configured recorder directories. Keep the private scratch directory until the independent copy is accepted. The map below lists the original source files and their expected bundle paths. It also determines the exact inventory.

```bash
E=/srv/isadoraair/evidence/legacy-aircheck-2.1-a-KOGR
S=/srv/isadoraair/music/Aircheck/.isadoraair-aircheck-staging/37
L=/srv/isadoraair/music/Aircheck
I=~/isadoraair-2.1-a-legacy-aircheck-retirement
W=$(mktemp -d)
{
    for n in 000001 000002 000003 000004 000005; do
        printf 'session37/segment-%s.aac|%s/segment-%s.aac\n' "$n" "$S" "$n"
    done
    cat <<EOF
session37/segments.ffconcat|$S/segments.ffconcat
session37/.aircheck-20261124-220236.aircheck-partial-37.m4a|$L/.aircheck-20261124-220236.aircheck-partial-37.m4a
legacy-files/aircheck-20261124-203605.m4a|$L/aircheck-20261124-203605.m4a
legacy-files/aircheck-20261128-134818.m4a|$L/aircheck-20261128-134818.m4a
legacy-files/aircheck-20260720-230453.m4a|/srv/isadoraair/aircheck/aircheck-20260720-230453.m4a
legacy-files/aircheck-20260720-230527.mp3|/srv/isadoraair/aircheck/aircheck-20260720-230527.mp3
records/session37-investigation-README.md|$HOME/isadoraair-aircheck-37-investigation-evidence/README.md
records/session37-investigation-SHA256SUMS|$HOME/isadoraair-aircheck-37-investigation-evidence/SHA256SUMS
records/1.23-b-ARCHITECTURE_ASSESSMENT.md|$HOME/isadoraair-1.23-aircheck-evidence/ARCHITECTURE_ASSESSMENT.md
records/2.1-a-inventory-REPORT.md|$I/REPORT.md
records/kogr_units.txt|$I/kogr_units.txt
records/kogr_runtime.txt|$I/kogr_runtime.txt
records/kogr_lkg_and_buffer.txt|$I/kogr_lkg_and_buffer.txt
records/kogr_db_readonly.txt|$I/kogr_db_readonly.txt
records/kogr_legacy_files.txt|$I/kogr_legacy_files.txt
EOF
} > "$W/source-map"
```

1. **Check paths and sizes.** The destination parent must already exist. Confirm every component of it and every source using `namei -l`. Require directories and a final regular source file, with no symlinks. Confirm the recorded byte counts in the table using `stat`. Use the redacted investigation records. Stop if a path or size differs.

   ```bash
   namei -l -- "$(dirname "$E")"
   while IFS='|' read -r relative source; do
       namei -l -- "$source"
       stat -c '%F %s %n' -- "$source"
   done < "$W/source-map"
   ```

2. **Hash every original, then copy.** The two checksum lists use the same digest with different paths. The original list verifies the source after copying. The bundle list checks the correct payload at each filename. Stop on any error and leave the incomplete directory for inspection.

   ```bash
   (
       set -euo pipefail
       umask 077
       test ! -e "$E" && test ! -L "$E" || exit 1
       mkdir -- "$E"
       mkdir -- "$E/session37" "$E/legacy-files" "$E/records"
       : > "$W/originals.sha256"
       : > "$E/SOURCES.sha256"
       while IFS='|' read -r relative source; do
           test -f "$source" && test ! -L "$source" || exit 1
           hash_line=$(sha256sum -- "$source")
           digest=${hash_line%% *}
           printf '%s  %s\n' "$digest" "$source" >> "$W/originals.sha256"
           printf '%s  %s\n' "$digest" "$relative" >> "$E/SOURCES.sha256"
       done < "$W/source-map"
       while IFS='|' read -r relative source; do
           cp --no-dereference --preserve=mode,timestamps -- "$source" "$E/$relative"
       done < "$W/source-map"
   )
   ```

3. **Export provenance and hash it at creation.** Set `APP_USER` to the station application account and `R` to the verified release checkout. Run as the application user using the station environment.

   ```bash
   (
       set -euo pipefail
       umask 077
       cd "$E"
       sudo systemd-run --quiet --wait --pipe --uid="$APP_USER" --gid="$APP_USER" -p WorkingDirectory="$R" \
           -p EnvironmentFile=/opt/isadoraair/.env \
           /opt/isadoraair/venv/bin/python manage.py export_legacy_aircheck_provenance --hash-files \
           > records/provenance.json
       sha256sum records/provenance.json >> SOURCES.sha256
   )
   ```

   Confirm that the export lists both published recordings with the same digests as the matching paths in `SOURCES.sha256`.

4. **Verify, then write COMPLETE.** Verify the originals again, each copied payload at its expected path and the exact inventory. An error leaves the bundle incomplete. For a retry, use a fresh directory and repeat the steps from the beginning.

   ```bash
   (
       set -euo pipefail
       umask 077
       sha256sum --check --strict "$W/originals.sha256"
       cd "$E"
       { cut -d '|' -f 1 "$W/source-map"; printf '%s\n' records/provenance.json; } \
           | LC_ALL=C sort > "$W/payload.list"
       test "$(wc -l < "$W/payload.list")" -eq 21
       cut -c 67- SOURCES.sha256 | LC_ALL=C sort | diff "$W/payload.list" -
       sha256sum --check --strict SOURCES.sha256
       { cat "$W/payload.list"; printf '%s\n' SOURCES.sha256; } | LC_ALL=C sort > "$W/bundle.list"
       find . -mindepth 1 ! -type d -printf '%P\n' | LC_ALL=C sort | diff "$W/bundle.list" -
       test -z "$(find . -mindepth 1 ! -type d ! -type f -print -quit)"
       xargs -d '\n' -a "$W/bundle.list" sha256sum -- > SHA256SUMS
       sha256sum --check --strict SHA256SUMS
       completion=$(sha256sum SHA256SUMS)
       printf '%s\n' "$completion" > COMPLETE
       cat COMPLETE
   )
   ```

   Record the printed checksum-list digest outside the bundle. A bundle without a valid `COMPLETE` is incomplete.

### 5.3 Independent copy

Set `COPY` to the independent storage directory. Copy the whole bundle directory **and** `~/isadoraair-aircheck-37-investigation-evidence` to storage independent of the station (another host or removable media of the operator's choosing), then verify each copy there:

```bash
cd "$COPY/legacy-aircheck-2.1-a-KOGR" && sha256sum --check --strict COMPLETE \
  && sha256sum --check --strict SHA256SUMS \
  && test -z "$(find . -mindepth 1 ! -type d ! -type f -print -quit)" \
  && test "$(wc -l < SHA256SUMS)" -eq 22 \
  && diff <(cut -c 67- SHA256SUMS | LC_ALL=C sort) \
          <(find . -type f -printf '%P\n' | sed '/^SHA256SUMS$/d; /^COMPLETE$/d' | LC_ALL=C sort)
```

```bash
cd "$COPY/isadoraair-aircheck-37-investigation-evidence" && sha256sum --check --strict SHA256SUMS \
  && sha256sum SHA256SUMS
```

Both digests must equal the recorded ones: the bundle's `SHA256SUMS` digest from 5.2, and the investigation `SHA256SUMS` digest (which begins `0d58d57e`; record it in full from the station first). A copy that lost a file fails the first check; one whose checksum list was edited fails the `COMPLETE` check.

### 5.4 Acceptance

The operator records: the station bundle path, the independent location, both `SHA256SUMS` digests, the file counts (22 and 118), the verification output from both locations, and the explicit statement **"Session 37 evidence bundle complete and independently verified."** Section 6 may not start without it. The station bundle stays where it is; nothing in the Library or the staging directory is moved or deleted. The backup policy is unchanged (it still excludes the music tree); the independent copy is the preservation.

Diagnostics stay credential-safe throughout: nothing here prints a script line, a destination credential or an LKG script.

## 6. Station transition (KOGR)

Every step is an **operator action on the station**; the release does none of it. Do not run it as part of the engineering review.

The only supported starting point for this qualification and station transition is the published r0152 commit `2100a461333bfc12b14d983c1aff0ec5df9b813e`.

Gates run from a verified checkout `R` of the release commit (a separate clone, never a linked worktree of `/opt/isadoraair`), with the station environment, as the application user. Set `APP_USER` to that account:

```bash
gate() { sudo systemd-run --quiet --wait --pipe --uid="$APP_USER" --gid="$APP_USER" -p WorkingDirectory="$R" \
    -p EnvironmentFile=/opt/isadoraair/.env \
    /opt/isadoraair/venv/bin/python manage.py check_encoder_retirement_readiness "$@"; }
```

Updater facts used below come from the job's own durable state, `/var/lib/isadoraair-updater/jobs/<job-id>.json` (`state`, `failure_classification`, `milestones`; read it with `sudo python3 -m json.tool`), and from `systemctl show`, never from what the job was expected to do.

1. **Baseline.** `git -C /opt/isadoraair rev-parse HEAD` is the r0152 commit and `git -C /opt/isadoraair status --porcelain` is empty; protected generation 16; no Update Center job in `accepted` or `running`; last backup succeeded; `systemctl is-enabled isadoraair-encoders` is `enabled` and `isadoraair-aircheck-buffer.timer` is active. Record the encoder and destination status and the independent recorder's state.
2. **No recording in progress**, on either recorder.
3. **KOGR: section 5 accepted.**
4. **Confirm the release manifest** declares `isadoraair-gunicorn`, `isadoraair-monitoring` and `isadoraair-encoders` in `services_requiring_restart` (section 8). If not, stop: the install would not start the encoders.
5. **Ready to stop** (encoders still running):

   ```bash
   gate
   ```

   It must end `READY to stop the encoders`: `shared capture: ready` (the existing `check_airtap_admission` gate), and for every enabled group no validation problem, `rendered legacy markers: 0` and `preflight: ok`. Anything else: stop here; nothing has changed.
6. **Disable, then stop** (listener interruption begins; note the time):

   ```bash
   sudo systemctl disable isadoraair-encoders
   ```

   ```bash
   sudo systemctl stop isadoraair-encoders
   ```

7. **Ready to install:**

   ```bash
   gate --encoders-stopped
   ```

   It must print `encoder service: STOPPED`. `NOT STOPPED` or `INDETERMINATE` means **do not install**: read the reasons, fix them through systemd (never `kill`/`rm` of arbitrary pids or files), and re-run. Run it again immediately before starting the install.
8. **Install** through the Update Center from r0152. It advances the source, reconciles the four inert units (nothing enabled or started for them), restarts the declared services in order, starts `isadoraair-encoders` on the new code, then runs postflight.
9. **Converged.** After installation or verified recovery and before any test Start, record a UTC boundary. Keep it for repeated checks of this recording.

   ```bash
   RECORDED_AFTER=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)
   ```

   Make one short recording on the independent recorder and let it finish. Then run:

   ```bash
   gate --converged --recorded-after "$RECORDED_AFTER"
   ```

   Require `CONVERGED`. Every enabled group must have the desired v6 fingerprint persisted and running in the currently accepted generation, with `live script legacy markers: 0` and `stream health: ok`. Require zero legacy telnet listeners and `ready for Start: yes` on the recorder line. A display state of `staged` retains the last recording result after Stop. Current readiness comes from the recorder's separate `ready` flag. Continue on the same recorder invocation. The gate reports the recording ID and requires exactly one finished test requested after the boundary, published and registered according to `register_library`. If another recording started after the boundary, record a new boundary and repeat the single test. Record each destination's reconnection time. Wait for any active probation or publication before re-running the gate.
10. **Restore boot enablement:**

    ```bash
    sudo systemctl enable isadoraair-encoders
    ```

    and confirm `systemctl is-enabled isadoraair-encoders` prints `enabled`.
11. **Disable the inert timers:** `sudo systemctl disable --now isadoraair-aircheck-buffer.timer isadoraair-aircheck-recovery.timer`.
12. **Remove obsolete `/run` files**, only now: `/run/isadoraair/aircheck-current.audio`, `/run/isadoraair/aircheck.lock`, `/run/isadoraair/aircheck_buffer_state.json` (exact names, no globs).
13. **Fresh backup.** Confirm success and record the result of the existing backup verification procedure against that backup. Protected-runtime generation 16 remains current.

### 6.1 Failures, by recorded state

**Emergency H comes first.** If installation began with encoders still running, immediately disable and stop them and prove termination with `gate --encoders-stopped`, without waiting for the updater. Keep the old writer stopped while resolving any queued work through systemd. Then wait until no conflicting job is `accepted` or `running` and recheck the actual unit, cgroup and listener state. An updater that completed meanwhile may have started the verified new release. If a legacy or unidentified process is running, stop it and prove termination again.

For any start or restart, first require no conflicting active updater job and verify the applicable checkout and runtime. A verified checkout has the exact r0152 or target release commit and empty `git status --porcelain`. Require a compatible database and effective units appropriate to that checkout. For the target, verify the job's database, source and systemd reconciliation milestones and the effective inert units. After a reboot, inspect the unit's current `ActiveState`, `SubState`, `MainPID` and `Job` before acting. A historic restart milestone describes an earlier event. While the encoder unit is disabled, a reboot leaves it down until the trusted updater or an authorized operator starts it.

| State | How it is recognised | Safe action |
|---|---|---|
| **A. Before step 6** | No stop or install was attempted | Abort freely. |
| **B. Safe pre-install abort** | Step 7 passed, and no job was started or it is terminal with none of `migration_started`, `database_verified`, `source_advanced` | Resume r0152 only under the checks below. |
| **C. Mutation crossed, encoder restart not begun** | Mutation milestone present and no `service_restart_started_isadoraair_encoders` | Confirm STOPPED. If the job can resume, let the Update Center finish its declared restart on the verified target. For a terminal `manual_intervention_required` job with no confirmable plan, use the state C manual-start checks below. Do not start r0152 or roll back the checkout. |
| **D. Encoder restart ambiguous** | Restart started marker without the encoder restart completion marker | With verified target runtime and no conflicting job, keep an active target running. If inactive or failed and no job is queued, start it on the verified target. Resolve the updater job through Update Center and run step 9. |
| **E. Failure after the encoder restart** | Completion marker present and the job failed later | Verify actual current state. An active verified target can continue and run step 9. If the disabled unit stayed inactive after reboot or is failed, start it only after the same target/runtime checks and with no queued job. Resolve postflight separately. |
| **F. First v6 candidate failed** | The target is installed, but a group remains unaccepted or unhealthy after probation | Correct the cause, verify the target runtime and updater state, then restart to qualify again. There is no legacy fallback. Preserve quarantined and unclassifiable versions. |
| **G. Converged** | The step 9 gate ends CONVERGED | Complete steps 10-13. |
| **H. Out of procedure** | Installation began with encoders running | Follow the immediate containment above before waiting. After rechecking actual state, follow B only if all of its checks hold, otherwise follow C, D or E. |

**State B checks and supervised resumption.**

1. With the encoder unit still disabled and stopped, verify exact clean r0152 and compatible database state. Use the Update Center's read-only schema check against that checkout and require `schema_current`. The station-environment `manage.py updatecenter_probe --skip-checks` on installed r0152 must also succeed with empty `conflicts`, `replacements` and `plan`. Keep encoders stopped if checkout, updater or database identity cannot be established.
2. Inspect effective unit settings, including drop-ins. The buffer timer must target the legacy buffer service and have a real future trigger. Check `ActiveState`, `SubState`, `Unit`, `NextElapseUSecMonotonic` and `NextElapseUSecRealtime` with `systemctl show` and cross-check its next firing with `systemctl list-timers`. Verify the service's effective `ExecStart` invokes the r0152 `manage.py maintain_aircheck_buffer` using the station venv and checkout. A timer marked active/elapsed or a service invoking `/bin/true` cannot authorize a return to r0152.
3. With no legacy session active, start encoders on verified r0152 while keeping boot enablement disabled. Confirm the old writer's buffer appears and the timer produces a fresh maintenance heartbeat in `/run/isadoraair/aircheck_buffer_state.json`. Confirm an actual rollover using a new `last_rollover_at`, an `idle_rolled` result and the reset working-file size. If a normal tick leaves the file below the threshold, exercise the existing r0152 `maintain_aircheck_buffer --max-bytes 1` once in the station environment as the application account, after confirming the idle file contains audio. The old command's `Result=success` only proves its process returned. Both `missing` and `idle_error` can exit successfully.
4. Restore enablement only after both the future timer trigger and effective maintenance are proven. If proof fails or cannot be obtained in the supervised window, stop encoders, confirm STOPPED and escalate.

**State C manual start after a terminal job with an empty plan.** An interrupted Gunicorn or Monitoring restart can leave a terminal `manual_intervention_required` job after unit reconciliation and before the encoder restart. The Update Center can show no target and no confirmable plan because source already advanced. Preserve the failed job record and require all of the following before an authorized manual start:

1. Verify the recorded job is terminal and no updater operation remains accepted or running. Confirm the exact intended target commit and clean checkout, and the job's `database_verified`, `source_advanced` and `systemd_reconciled` milestones. Confirm any required asset collection completed.
2. Verify the target database is compatible with the verified checkout. Run the station-environment `manage.py updatecenter_probe --skip-checks` on that checkout and require empty `conflicts`, `replacements` and `plan`. Verify the effective systemd units and drop-ins match the target, including the four inert compatibility units and the encoder service's application path. Establish the current state of services affected by the failed restart before proceeding.
3. Require `gate --encoders-stopped` to report STOPPED, including no queued encoder job. Then run `sudo systemctl start isadoraair-encoders` on the verified target. Keep boot enablement disabled until step 9 passes and step 10 restores it. Use Option A fix-forward if the first v6 candidate fails. If any prerequisite is unverified, keep encoders stopped and escalate.

**Cumulative updater behavior.** A changed managed unit is installed and reloaded. Only a unit declared newly required with `ENABLE_NOW` can be enabled and started during reconciliation, which follows source advancement. This qualification covers r0152 only. An older station must first reach and verify r0152 in a separately authorized installation, with effective legacy maintenance intact, then follow this procedure. For release preparation, verify that the trusted planner enforces a `minimum_supported_release_id` of r0152 for retirement. Stage any authorized upgrades to r0152 before retirement becomes the latest trusted target. The updater normally selects the latest target. A supported way for an older station to reach r0152 after publication would need separate verification if required. Release notes alone do not enforce the starting point. A direct cumulative retirement path from older releases remains unsupported.

If the stop in step 6 is not acceptable for the station's schedule, do not install; there is no supported in-place alternative.

## 7. WRJE

The same procedure without the Session 37 bundle. First, **inventory only**: `export_legacy_aircheck_provenance --hash-files`, and an `ls -la` of `/srv/isadoraair/music/Aircheck`, its `.isadoraair-aircheck-staging` and `/srv/isadoraair/aircheck`. Any legacy session evidence found there gets the same treatment as section 5 (exact names, hashes before and after, a `COMPLETE` marker, an independent verified copy, explicit acceptance) before anything is stopped. WRJE runs at 48 kHz (KOGR 44.1 kHz); the gates report its own groups.

## 8. Release preparation requirements (for the later release work)

* Protected-runtime generation 16 unchanged; no signed-policy change.
* All four inert compatibility units (`isadoraair-aircheck-{buffer,recovery}.{service,timer}`) in `systemd_units_changed`; the managed-unit removal list empty.
* `services_requiring_restart` includes `isadoraair-gunicorn` (the removed routes), `isadoraair-monitoring` (it seeds the retained `/run` check at startup) and `isadoraair-encoders`.
* The release notes carry section 6 as a mandatory pre-install procedure, including disable/stop, the `--encoders-stopped` gate and the failure table. Set `minimum_supported_release_id: r0152` and validate starting-release enforcement with the actual release manifest before publication.
* KOGR: section 5 accepted before installation. Both stations: verify the accepted live fingerprint and new test recording with `gate --converged --recorded-after`, then complete steps 10-13.
* A general signed unit-retirement capability (to delete the four unit names) remains the deployment/updater project's.

## 9. Residual limitations and native qualification

* Real Liquidsoap, systemd and the trusted updater were not exercised by this change's tests: scripts are rendered and statically validated, `Popen` and `systemctl` are mocked, cgroup trees are synthetic (with one real-kernel positive control of the cgroup read and one of the socket table).
* `--encoders-stopped` relies on cgroup v2 and on the encoder unit having no `Delegate=`; both are checked natively below. It reads the socket table of its own network namespace; the encoder unit has no `PrivateNetwork=`.
* The guard is lexical: a hand-edited custom script that builds the markers at runtime from string concatenation would not be recognised (no supported path to the legacy recorder exists in this codebase).
* The operator stop depends on the operator following section 6; the updater cannot enforce it (state H documents the recovery).
* The unmaintained-writer growth rate and the real interruption duration were not measured.
* `systemd-analyze verify` cannot run inside the kernel test sandbox; it was run outside the sandbox on rendered copies.
* A Shoutcast destination password was exposed in an earlier investigation transcript (not by this change). Consider rotating it; this work did not.

Bounded native qualification (separately authorised), on a disposable station image:

| Session | Minimum evidence |
|---|---|
| **A. Streaming and LKG** | At 44.1 kHz and WRJE-like 48 kHz: real Liquidsoap syntax, shared producer attachment, diagnostics file and Engine reader. A representative destination (custom input, metadata, silence feedback). A seeded v5 LKG with synthetic credentials plus unclassifiable regular and nonregular entries: guard rejection, private quarantine with hashes, unclassifiable versions kept, clean v6 qualified and promoted. Destination disconnect/reconnect measured separately from startup and probation. |
| **B. Transition and recovery** | Real systemd and the unchanged protected updater from r0152. Steps 5-13 end to end; `--encoders-stopped` NOT STOPPED with a real legacy child running (cgroup populated, `:1234` listening) and STOPPED after disable/stop. One failure before `source_advanced` (state B, including the maintenance check), one after it before the encoder restart (C), and one ambiguous restart or postflight failure (D/E). One reboot during the transition: encoders stay down. Effective unit state and drop-ins, no next or catch-up elapse of the inert timers, no old listener. The live desired v6 fingerprint is accepted, and a new manual recording requested after the recorded boundary is published and registered as configured. |
