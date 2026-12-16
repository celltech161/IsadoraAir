# r0163 installation, acceptance and recovery

Use the protected Update Center job from a clean, accepted r0162 installation at commit `87dd1f3d38138ea9bff9f6ec2af7b8b4ed40b492`. r0162 is the minimum supported release. Install one station at a time, KOGR first and WRJE afterward, each under its own authorization. See the [release notes](r0163.md).

## Preflight

1. Confirm the r0162 identity and a clean installed checkout, the station's standard Update Center recovery coverage and a usable consistent restore checkpoint for source, database and relevant runtime state. Review [Update Center failure, retry and rollback](../UPDATE_CENTER.md#failure-retry-and-rollback).
2. Record the installed static generation (`51e5be48e614a42e6910` at r0162), the encoder group fingerprints and states, the Manual Aircheck recorder's process identity and start time, and the TuneIn configuration state (enabled, the stored endpoint, without any credential).
3. Schedule outside an active Remote DJ broadcast. Follow the existing engine restart-safety gate in Update Center; resolve a blocked or unknown result before proceeding.
4. Plan for a short interruption to program delivery during the engine handoff and a brief interruption to each encoder stream while the encoder manager restarts. Have an operator available to verify playout and listener output.

## Install and verify

The plan has two additive migrations and no manual operation or migration companion, one static collection and three managed restarts, in this order: `isadoraair-gunicorn`, `isadoraair-engine`, `isadoraair-encoders`. The Manual Aircheck recorder, Monitoring, RBDS, the spoken render worker, the Active Message Worker, PostgreSQL and every other service are not restarted, and the update must not be given a recorder restart. No dependency, systemd unit, nginx or protected runtime change is involved; protected runtime generation 16 stays in force.

## Acceptance checklist

### Update Center

- [ ] The update plan from r0162 shows exactly the two migrations, both additive, with no manual approval.
- [ ] Static collection completed; pages use the new versioned static path.
- [ ] Exactly three service restarts, in the order above.
- [ ] The UpdateJob completed successfully.
- [ ] The installed `HEAD` is exactly the published r0163 commit; the checkout is clean and the schema is current.

### Broadcast operation

- [ ] Engine transport and both decks are healthy; scheduling and playout continue normally.
- [ ] Transmitter programming and every internet stream are audible.
- [ ] Expected encoder destinations are connected.
- [ ] Monitoring is healthy.

### Renderer format 8 activation

For every applicable encoder group confirm all of the following. A group streaming through a format 7 last-known-good fallback is not accepted merely because it streams.

- [ ] The desired renderer fingerprint corresponds to format 8.
- [ ] Desired, running and accepted fingerprints agree.
- [ ] `launch_kind=accepted`.
- [ ] `reconcile_status=in_sync`.
- [ ] A fresh PID and generation.
- [ ] A fresh audio status with `audio_observed=true`.
- [ ] `audio_ok` during valid programming.
- [ ] The expected destination connections.

Use the established encoder readiness diagnostics, including `check_encoder_retirement_readiness` where applicable.

### Operator functionality

Do not manufacture a production error, force a recording failure, start a large Library scan or send an authenticated TuneIn request solely for acceptance without separate authorization.

- [ ] TuneIn: the Admin page shows the effective endpoint (the secure default unless an operator set another) and a safe status, with no credential visible.
- [ ] Aircheck: Recording History offers the four views, with the default view unchanged; storage status presentation is sensible.
- [ ] If a suitable historical issue exists, Monitoring offers acknowledgment to an authorized operator and the acknowledgment holds. After any PostgreSQL restart, expect to acknowledge again.
- [ ] An existing recording is still accessible.
- [ ] The Manual Aircheck recorder has the same process identity and start time as in preflight, with no unauthorized restart.
- [ ] Run Reconciliation offers 20, 40, 80 and 160 GiB with 20 GiB selected; Track Detail shows the waveform trust description.

After acceptance: rotate the previously exposed TuneIn partner key, and separately authorize an authenticated HTTPS field check.

## Recovery

The migrations only add a table and a nullable column; r0162 ignores both, and an r0162 process that inserts a TuneIn row simply leaves the column NULL. For a stopped Update Center job, start with the [established retry and recovery procedure](../UPDATE_CENTER.md#failure-retry-and-rollback). To return to r0162, use the [consistent restore procedure](../DISASTER_RECOVERY_RESTORE.md) so source, database and runtime state belong together. Returning to r0162 restores renderer format 7: the encoder groups will render and validate their scripts again, and the false-silence startup condition returns.
