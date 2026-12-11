# r0158 installation and recovery

r0158 installs through Update Center from r0157, commit `729ed67f849389e52280978d6640cc50825d71b4`. This guide covers the normal install and an authorized consistent recovery. See the [release notes](r0158.md) for feature details.

## Before installing

1. Confirm the station has a clean, accepted r0157 installation. Review the Update Center plan and the station's established recovery coverage.
2. Schedule the work outside an active Remote DJ broadcast. Ordinary playout and stream continuity are expected because the engine and encoders stay up. Live Remote DJ audio continuity across Gunicorn restart has no direct qualification.
3. Record the current Dynamic PS mode. Keep that mode through the install. **Only choose Mode 4 after the complete r0158 job has succeeded and the new RBDS service is running.**
4. Confirm the r0157 static generation `51e5be48e614a42e6910` is published and healthy using the existing [static generation inspection](r0157_installation.md#4-read-only-post-install-check). Both releases use byte-identical collected asset sources and finder settings.
5. Confirm the recorder's database transport locally before expecting startup retries. KOGR uses TCP localhost. WRJE's operator must confirm its local transport during preflight. For an absent Unix-domain socket, normal service failure and restart policy apply. A mixed transient and permanent libpq result across several addresses can use the full 60-second readiness window. Use the sanitized startup message and local PostgreSQL and service configuration checks to diagnose a failed start.

## Install and accept

Use the standard Update Center protected job. The expected plan declares `rbds.0015_alter_rbdsconfig_dynamic_ps_mode` additive. It changes Django field choices and descriptive metadata. PostgreSQL has no DDL or data SQL for the change. Django still applies and records it. The protected target probe requires zero manual operations and no separate migration companion.

After the source and migration checks, the protected job restarts these services in order.

1. `isadoraair-gunicorn`
2. `isadoraair-spoken-render-worker`
3. `isadoraair-rbds`

The job reuses the verified static generation. `collectstatic` is false in the plan. Normal acceptance uses the existing asset paths without manual static publication, permission repair, a cache purge or an nginx workaround. Engine, encoders, Monitoring, Active Message Worker and the install-only recorder stay running. The engine restart gate does not apply. Dependencies, systemd units, nginx, signing keys, updater protocol and protected generation 16 retain their existing configuration.

Confirm the job has completed, the migration is recorded, all three managed services are active, and the RBDS mode still matches the preflight setting. Verify ordinary playout and stream output by the station's normal checks. Open fresh signed-in Console, Track Detail and Remote DJ pages and confirm they render. Check that the HTML refers to `/static/versions/51e5be48e614a42e6910/`. Existing pages need an ordinary reload to receive the inline UI. Wait for a connected Remote DJ owner to finish the session before reloading that page for the new features.

Rendered HTML can return a brief 503 with `Retry-After: 10` around source advance and Gunicorn restart. For a persistent failure, check the Gunicorn journal and Update Center job. `Cannot establish initial source revision` describes a worker fenced at initial Git identity establishment. Compare the checkout and the job's rollout state before applying the established recovery procedure. An answering JSON API or `/healthz/` is compatible with an HTML fence.

## iPortal projection reconciliation

The spoken render worker runs reconciliation when it starts. An abandoned barrier can keep a particular item deferred until the existing reconciliation restores authoritative state. The expiry sweep does not perform that repair.

Authorized station operators can inspect from the installed checkout as the application account, using the station venv and normal application configuration, with the application database and configured media/library storage available.

```bash
venv/bin/python manage.py spoken_projection status
venv/bin/python manage.py spoken_projection reconcile --dry-run
```

Review the findings and the existing `spoken_projection` operator attention events. If the report supports reconciliation and the operator authorizes the database and library changes, run `venv/bin/python manage.py spoken_projection reconcile` in that same environment. The command skips projections held by an active operation. For unresolved authority or missing media, keep the existing attention case open. The next normal expiry pass can reconsider a released barrier. See [Spoken Content](../SPOKEN_CONTENT.md) for reconciliation behavior.

## Optional operator-controlled Aircheck restart

The startup change takes effect at the next ordinary recorder start, including the next station boot. The unit remains `INSTALL_ONLY`. An operator who wants immediate activation can schedule a separately authorized restart after the protected job succeeds.

- Before restarting, use the [r0156 quiescence checks](r0156_installation.md) and [Manual Aircheck runbook](../MANUAL_AIRCHECK.md). Confirm the recorder is ready and idle and keep manual starts paused during the window. Check for open manual recording intent, waiting continuations, active or ending scheduler occurrences, and any planned or eligible recording inside the restart window and its arm horizon. Confirm finalization, publication, registrations and outstanding deletion work are settled and the scheduler is healthy. Wait for quiescence if any of those checks fail.
- After the authorized restart, confirm the service is active with a new PID. Verify actual PCM receive and advancing capture at the station's configured native stereo rate, a ready recorder matching Admin configuration, good staging and reserve status, and no encoder or authority fault. An absent or null `authority_uncertain` is valid under the full status contract. Check that scheduler ticks advance, with no fault or recorder-unreachable indication, and confirm the next eligible scheduled occurrence can arm. Use the complete r0156 post-restart readiness checks before returning the recorder to operators.

## Consistent recovery to r0157

**Mode 4 is incompatible with r0157.** Before an authorized recovery, set Dynamic PS to a mode supported by r0157 (0–3) while the newer installation is usable. As part of the consistent recovery, verify that the configuration in the database being restored also uses 0–3 before starting the older RBDS service. This includes a database restored from a snapshot taken after Mode 4 was selected. r0157 rejects Mode 4 and may consequently fail to update PS, RT and CT.

For a stopped Update Center job, start with the [established retry and recovery procedure](../UPDATE_CENTER.md#failure-retry-and-rollback). For a return to r0157 use the [consistent restore procedure](../DISASTER_RECOVERY_RESTORE.md) so the source, database and relevant runtime state belong together. After restoring, confirm r0157 identity, RBDS status and supported mode, the verified static generation, playout and streams, and recorder and scheduler health if they were part of the recovery window.
