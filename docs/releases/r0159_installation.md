# r0159 installation and recovery

Use the protected Update Center job from a clean, accepted r0158 installation at commit `b0f6e82fdfc832b58f7853f4c1e416cbb685b679`. See the [release notes](r0159.md).

## Preflight

1. Confirm r0158 identity and a clean installed checkout. Confirm the station's standard Update Center recovery coverage and a usable consistent restore checkpoint for source, database and relevant runtime state. Review [Update Center failure, retry and rollback](../UPDATE_CENTER.md#failure-retry-and-rollback).
2. Confirm the existing static generation `51e5be48e614a42e6910` is healthy. Use the [read-only static generation checks](r0157_installation.md#4-read-only-post-install-check).
3. Record the saved transport fade duration, Start Next Manual-release preference and RBDS Dynamic PS mode. Preserve each selection. The engine restarts with the saved fade duration, including a station's existing 3,000 ms setting.
4. Schedule the job outside an active Remote DJ broadcast. Confirm Studio and Remote Mic are off, with no Remote DJ session, connection attempt, reconnect or outstanding slot cleanup. Follow the existing engine restart-safety checks in Update Center. If the gate reports blocked or unknown, resolve the cause before proceeding.
5. Plan for an interruption to program delivery during the engine handoff. An engine restart ends existing Remote DJ connections. Record the pre-install service identities and confirm an operator is available to verify playout and listener output afterward.

## Install and verify

Expected migrations, in order

1. `library.0106_playouttransportconfig_fade_stop_recovery` adds the three recovery settings. The Admin form supplies the shared fade-duration label.
2. `rbds.0016_rename_dynamic_ps_mode_4` clarifies the choices label and preserves the stored integer.

The plan classifies both migrations as additive. The protected probe accepts all four operations, and no migration companion is needed.

The managed restart order is `isadoraair-gunicorn`, then `isadoraair-engine`. The job reuses the published static generation and protected runtime generation 16. The encoder, RBDS, Monitoring, spoken render, Active Message Worker and other unrelated services stay running. The track-analysis correction takes effect at the next normal one-shot invocation.

During the Gunicorn-to-engine handoff, the old engine lacks Fade to Stop support. The fresh Console keeps it unavailable and the command endpoint refuses unsupported requests. Ordinary Start Next uses its existing binding and compatibility path. The restarted engine rejects commands bound to an earlier engine instance.

1. Verify a successful protected Update Center job and the exact installed r0159 release commit recorded in its accepted plan. Confirm both migrations were applied. Confirm Gunicorn and the engine are active with replacement processes. Compare the encoder, RBDS, Monitoring, recorder and unrelated workers with their preflight identities.
2. Verify the recorded fade duration, Manual-release preference and RBDS mode. In **Admin → Playout Transport Config**, verify the shared label, the checked mandatory session-loss control, and the new default settings of enabled, 30 seconds and −55 dBFS. When separately changed, a recovery setting applies to the next accepted hold.
3. Open fresh, signed-in Studio Console and Remote DJ pages and check that their versioned static URLs point to `/static/versions/51e5be48e614a42e6910/`. Use the installed generation as published. A persistent HTML revision or static fence is a recovery signal. Check the Gunicorn journal and rollout state using the existing Update Center procedure.
4. Verify ordinary playout, streams, downstream program audio, expected RBDS status and recorder health using the station's established checks. Then run the separately scheduled field acceptance.

## Mandatory Fade to Stop field acceptance

Run and record this checklist independently at **KOGR** and **WRJE**, in a separately authorized, operator-controlled operational test window. Use the station's approved test arrangement for periods of intentional silence. Keep normal public programming out of the silence test. Confirm the expected fail-safe recovery path and assign an operator to monitor downstream output throughout.

For each station record the station and operator, time, installed release commit, saved settings, browser and device, observed outcome, and relevant transport and gate events. If using a shorter supported silence timeout for qualification, record the original values, verify the temporary values, and restore and recheck the originals after the test.

1. Compare the actual Studio Console and Remote DJ appearance on desktop and mobile. Confirm Fade to Stop is below Start Next, and the controls and status are readable.
2. Establish a genuine Remote DJ WebRTC session with the approved account and verify actual microphone audio in the station's monitored program path.
3. From ordinary music playout, press Fade to Stop and witness the configured deck fade and confirmed Manual hold. Repeat with two ordinary audible decks where the test setup permits it.
4. During a controlled run, keep a live mic audible through the deck fade. Verify the fade preserves that voice in program output.
5. Record the next queued occurrence before Fade to Stop and confirm the hold preserves it. Confirm that a release starts the appropriate queued item once.
6. In separate holds, check Start Next with the saved Manual-release behavior and explicit Studio or exact owning Remote DJ Auto when the live-authority checks permit it.
7. Use Keep Manual on a separate hold. Confirm ordinary Manual remains and the ended interruption's automatic recovery is disarmed. Return to normal operation through the regular controls.
8. End the exact owning Remote DJ session after confirmation of the hold. Witness Auto and the one next start after definitive termination. Temporary reconnect grace must preserve the hold.
9. In a controlled silent hold, witness successful continuous-silence recovery after the selected timeout, including a confirmed release and one appropriate next-item start. Record the result at **each** station. A quiet event log alone is insufficient evidence. Mixer latency contributes to meter sample age, so rehearsal coverage cannot substitute for this witness.
10. In a separate controlled hold with the exact owning Remote Mic keyed but silent, witness its gate close and desired-On intent clear before automatic playback. Verify it stays off until deliberately keyed again and that the session remains connected.
11. Where safely testable, verify independent live authority is preserved and an unrelated microphone remains under its operator's control.
12. With the genuine connection, exercise actual background-tab and mobile suspension behavior. Confirm navigation protection, current session ownership on return, reconnect grace and safe settlement if the session ends.

Record each station's outcomes separately. Simulated browser media and timing qualify the interface only. Keep field acceptance open if a required outcome is missing, and preserve the transport and Monitoring evidence for the coordinator.

## Recover an unconfirmed fade

An ordinary Manual hold is an operator-selected transport mode. A confirmed Fade to Stop hold is tied to a specific interruption and may have automatic recovery available. **Fade outcome unconfirmed — Manual hold** means retirement or another boundary could not be confirmed. Automatic session-loss and silence recovery exclude that outcome.

1. An authorized Studio operator inspects current transport, deck and mic state, live program output and recent engine events.
2. When live authority and settlement checks permit it, use authorized Studio **Auto** for the current interruption. Confirm the resulting engine state and the correct next item.
3. If Auto is refused because retirement or deck isolation remains unconfirmed, use the existing controlled engine restart and recovery procedure in an authorized window. Keep the isolation safeguard in force. Clear mic, Remote DJ and cleanup preflight conditions and follow the restart-safety gate.
4. After recovery, verify normal playout, correct queue behavior and downstream program audio.

## Manual Aircheck

Manual Aircheck remains `INSTALL_ONLY`. The database-startup correction activates the next time the recorder ordinarily starts. To activate sooner, use a separately authorized quiet-window restart and the established [r0156 recorder quiescence and readiness checks](r0156_installation.md) and [Manual Aircheck runbook](../MANUAL_AIRCHECK.md). Verify no active or imminent recording, pending continuation, outstanding finalization or scheduler fault, then check the replacement process, PCM capture, scheduler and readiness after restart.

Both current production stations use PostgreSQL over TCP. Missing Unix-domain socket `ENOENT` remains outside the startup retry policy. Use the sanitized startup status and the normal service recovery procedure.

## Consistent rollback to r0158

Use the [consistent checkpoint restore procedure](../DISASTER_RECOVERY_RESTORE.md) to restore r0158 source, its matching database, and the relevant runtime state together. A source-only checkout reversal is unsafe. Dynamic PS Mode 4 already exists in r0158, so the label change requires no mode conversion.

After restore, verify r0158 identity and schema, the healthy published static generation, program audio and ordinary playout, encoder streams, the saved RBDS mode and output, and Manual Aircheck PCM, scheduler and registration readiness. Follow [Update Center retry and recovery guidance](../UPDATE_CENTER.md#failure-retry-and-rollback) for an interrupted update job.
