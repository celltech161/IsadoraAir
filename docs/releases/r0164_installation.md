# r0164 installation, acceptance and recovery

Use the protected Update Center job from a clean, accepted r0163 installation at commit `8ca1cfc32b47c7e726ace4c1c59b3e6aa47e9421`. r0163 is the minimum supported release. Install one station at a time, each under its own authorization. WRJE needs its own publisher inventory and its own companion integration. See the [release notes](r0164.md).

Updating the core does not protect an existing publisher. Complete step 1 and verify it (step 2) before changing any companion.

## Deployment sequence

1. **Install r0164 core through Update Center.** The plan has one additive migration, `library.0109_mediapublicationreceipt`, no manual operation or migration companion, no static collection and two managed restarts in this order: `isadoraair-gunicorn`, `isadoraair-engine`. No dependency, systemd unit, nginx or protected runtime change is involved.
2. **Verify the core** (see the checklist): the migration, fresh Gunicorn and engine processes, PID-correlated guard evidence from the running engine, actual downstream audio, analyzer recovery readiness and the journal inventory.
3. **Install the accepted syndicated-ingest companion separately**, at `9ef6be544cfc8b08eba2f737f117334357243e61`, in its idle window, under its own authorization. It refuses an older core.
4. **Verify a natural delivery**: the expected edition, segments, trusted waveform, cue authority, readiness and an empty journal inventory.
5. **Retain the installed OGRemote revision** (`4664a2897df65f79c44f2d68ae55c8bd14182da6`) and verify compatibility: natural upload, immediate urgent insert, scheduled replay and explicit recall. It is not guarded.
6. **Obtain separate operator authorization before global D4-P activation.** Without it, the Enhanced Sessions Friday timer and its scoped D4-P override are unchanged and the global analysis backend stays `legacy`.

## Preflight

1. Confirm the r0163 identity and a clean installed checkout, the station's standard Update Center recovery coverage and a consistent restore checkpoint for source, database and relevant runtime state. Review [Update Center failure, retry and rollback](../UPDATE_CENTER.md#failure-retry-and-rollback).
2. Confirm the publication journal directory is empty or absent before installing. On KOGR:

   ```bash
   find /srv/isadoraair/music/.media-publication -maxdepth 1 -name '*.json' -print
   ```

3. Inventory resident Library writers (the Manual Aircheck recorder, workers and any ingest process). The recorder is not restarted by the update and keeps running r0163 code. It may continue while capturing if it stays confined to its own unique recordings; restart it only in an idle window under separate authorization. Confirm every other resident writer either loads the approved core or works only on distinct paths.
4. Schedule outside an active Remote DJ broadcast and follow the engine restart-safety gate in Update Center. Expect a short interruption to program delivery during the engine handoff.

## Acceptance checklist

### Update Center

- [ ] The plan from r0163 shows exactly `library.0109_mediapublicationreceipt`, additive, with no manual approval and no static collection.
- [ ] Exactly two service restarts, in order: Gunicorn, then engine.
- [ ] The UpdateJob completed successfully; the installed `HEAD` is exactly the published r0164 commit, the checkout is clean and the schema is current.
- [ ] Fresh Gunicorn and engine processes; the recorder, Monitoring, RBDS, the encoder manager and the workers kept their process identities.

### Running-engine evidence

After an ordinary Track transition on the post-install engine, run on KOGR under the approved acceptance procedure:

```bash
pid=$(systemctl show isadoraair-engine.service -p MainPID --value)
invocation=$(systemctl show isadoraair-engine.service -p InvocationID --value)
systemctl show isadoraair-engine.service -p MainPID -p InvocationID -p ActiveEnterTimestamp
journalctl -u isadoraair-engine.service "_SYSTEMD_INVOCATION_ID=$invocation" "_PID=$pid" --no-pager -o cat |
  grep -F "Media publication admission fence exercised on a normal deck open (pid=$pid)"
```

- [ ] The PID is nonzero and the invocation is the post-install one; the line appears once for that process.
- [ ] Normal Track progression and independent downstream audio (transmitter programming and internet streams) are confirmed. Scheduled media does not need to be fenced for this check.
- [ ] One analyzer timer pass completed, and `publish_media --recover` under the station account returns without error. An empty result can mean a live owner was skipped.
- [ ] The journal directory inventory is empty (the `find` command above).

Do not manufacture a publication failure, interrupt a delivery, or start a large Library scan solely for acceptance.

### Companion and OGRemote (steps 3 to 5)

- [ ] After the companion is installed, a natural delivery has the expected edition, segments, trusted waveform, cue authority and readiness, and the journal inventory is empty.
- [ ] The installed OGRemote revision is unchanged and its natural upload, urgent insert, scheduled replay and explicit recall behave as before.

### Global D4-P (step 6)

Not part of this installation. The recommended minimum treatment is to keep the legacy OGRemote publisher on the `legacy` analysis backend (for example `TRACK_ANALYSIS_BACKEND=legacy` on its service and manual publishing invocations) while guarded publishers adopt D4-P, verified in the real sync child. If that cannot be verified, keep global D4-P on hold pending explicit operator acceptance of the exposure.

## Recovery and rollback

- The migration adds one table. Older code ignores it. **Keep the table on every rollback.** It is recovery evidence while journals exist. Do not reverse the migration or drop the table as an emergency measure.
- Keep the guarded core and engine running while settling publications. Quiesce and restore the syndicated companion first through its approved rollback. Confirm no guarded publisher or recovery invocation remains, run `publish_media --recover`, inspect the actual journal inventory and verify media, Track timing and waveform trust at affected paths. **Resolve every outstanding publication journal before rolling back the guarded core.** Preserve any unresolved journal, receipt and media until a separately authorized recovery can establish the correct outcome.
- Keep installed OGRemote on its existing revision. If a later change modified its state or configuration, reconcile the active mix and replay authority before resuming an older replay process.
- For a stopped Update Center job, use the [established retry and recovery procedure](../UPDATE_CENTER.md#failure-retry-and-rollback). To return to r0163, use the [consistent restore procedure](../DISASTER_RECOVERY_RESTORE.md) so source, database and runtime state belong together, and verify the restored engine and ordinary playout afterwards.
- WRJE's media remediation and publisher inventory remain separate; this release neither covers nor changes WRJE.
