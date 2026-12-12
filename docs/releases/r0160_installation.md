# r0160 installation and recovery

Use the protected Update Center job from a clean, accepted r0159 installation at commit `e38445eab716416e1411fc015f86be681104d9ce`. See the [release notes](r0160.md).

## Preflight

1. Confirm r0159 identity and a clean installed checkout. Confirm the station's standard Update Center recovery coverage and a usable consistent restore checkpoint for source, database and relevant runtime state. Review [Update Center failure, retry and rollback](../UPDATE_CENTER.md#failure-retry-and-rollback).
2. Confirm the existing static generation `51e5be48e614a42e6910` is healthy. Use the [read-only static generation checks](r0157_installation.md#4-read-only-post-install-check).
3. Record the current RBDS Dynamic PS mode, the saved dwell and the Station PS or Dynamic PS text. Preserve them. Nothing is migrated.
4. Schedule the job outside an active Remote DJ broadcast. Confirm Studio and Remote Mic are off, with no Remote DJ session, connection attempt, reconnect or outstanding slot cleanup. Follow the existing engine restart-safety checks in Update Center. If the gate reports blocked or unknown, resolve the cause before proceeding.
5. Plan for an interruption to program delivery during the engine handoff. An engine restart ends existing Remote DJ connections. Plan a short interruption to PS, RadioText and clock updates while RBDS restarts. Record the pre-install service identities and confirm an operator is available to verify playout and listener output afterward.

## Install and verify

There are no migrations, so the plan has no migration step, no manual operation and no migration companion. The release adds no dependency, systemd unit or nginx change and does not rotate the protected runtime.

The managed restart order is `isadoraair-gunicorn`, `isadoraair-engine`, then `isadoraair-rbds`. The job reuses the published static generation and protected runtime generation 16. The encoders, Manual Aircheck recorder, Monitoring, spoken render worker, Active Message Worker and other unrelated services stay running. The engine restart-safety gate in Update Center still applies.

Either order of the Gunicorn and engine restarts is safe during the handoff. The engine adds an `is_dedication_announcement` flag to queue rows only when it is true, and the Console treats a missing flag as false. A page served before the engine restarts simply shows no announcement label until the new engine is running.

1. Verify a successful protected Update Center job and the exact installed r0160 release commit recorded in its accepted plan. Confirm no migration ran. Confirm Gunicorn, the engine and RBDS are active with replacement processes. Compare the encoders, recorder, Monitoring and unrelated workers with their preflight identities.
2. Verify the recorded RBDS mode, dwell and text are unchanged. On the RBDS configuration page in Admin, read the Mode 4 help text: it should say every scrolling frame of a word longer than eight characters lasts 1 second, and ordinary packed-word frames use the configured dwell.
3. Open fresh, signed-in Studio Console, Remote DJ and Library Reconciliation pages and check that their versioned static URLs point to `/static/versions/51e5be48e614a42e6910/`. Use the installed generation as published. A persistent HTML revision or static fence is a recovery signal. Check the Gunicorn journal and rollout state using the existing Update Center procedure.
4. Verify ordinary playout, streams, downstream program audio, expected RBDS status and recorder health using the station's established checks. Then run the field acceptance below.

## Field acceptance

Record the station, operator, time, installed release commit, browser and device, and the observed outcome. Keep acceptance open at a station if a required outcome is missing. Qualification covered the frame timing, labels and measured queries with simulated data only. It did not observe RBDS reception or real dedication audio on air.

1. **Mode 4 timing.** In a separately authorized window, select Dynamic PS Mode 4 with text containing a word longer than eight characters, such as `BROADCASTING`, and a dwell of at least 2 seconds. Use a receiver or the station's RBDS monitor. Confirm that each scrolling frame stays for about one second, that the whole sequence takes one second per frame, and that an ordinary packed-word frame keeps the saved dwell. Restore the original mode afterward.
2. **Dedication and song.** Use an authorized test dedication with its requested song. In the engine journal, confirm separate preparation, queued-candidate and airing messages that name the announcement as **Request/dedication announcement** and the song by its own occurrence, each with its own `log_item` and `track` numbers. Confirm that the Studio Console queue, the Console **Show played items** list, Remote DJ and the hour log label only the announcement. Confirm that only the song creates the music play event and fulfills the request, and that the order and audio are normal.
3. **Reconciliation.** Open Library Reconciliation after a completed scan. Confirm the **Possible duplicate** chip equals the number of open duplicate groups for that report. On the retained KOGR scan `20261210T212745-378f465a` the expected value is 0, with the 16 Keep Both groups shown as **Reviewed — closed** after clearing **Open duplicate groups only**. Confirm other chips and filters are unchanged. A newly completed scan should update the counts and the displayed findings together.
4. **Health.** Confirm ordinary program, encoder streams, RBDS and the Manual Aircheck recorder stay healthy after the restarts.

## Recovery

The release changes no stored data or schema, and the one new queue key is ignored by r0159. For a stopped Update Center job, start with the [established retry and recovery procedure](../UPDATE_CENTER.md#failure-retry-and-rollback). To return to r0159, use the [consistent restore procedure](../DISASTER_RECOVERY_RESTORE.md) so the source, database and relevant runtime state belong together. After restoring, verify the r0159 identity, the healthy published static generation, ordinary playout, encoder streams, the saved RBDS mode and output, and recorder readiness. Returning to r0159 restores the earlier Mode 4 timing, in which the first and last scrolling frames of a long word use the configured dwell.
