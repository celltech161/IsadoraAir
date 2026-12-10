# Manual Aircheck station runbook

Aircheck in the Studio Console controls the dedicated recorder, which is the
station's only supported Aircheck system. The earlier Liquidsoap-hosted Legacy
Aircheck was retired in 2.1-A (see the
[retirement runbook](LEGACY_AIRCHECK_RETIREMENT.md)); its configuration and
session tables remain as read-only history. Fresh install and
disaster-recovery stage 90 render and install the new unit through their
existing unit-file loop. The default startup lists leave it disabled. A fresh
database or an upgraded database without a Manual Aircheck configuration
leaves the recorder disabled.

## Existing station delivery

r0151 applies the two additive Aircheck migrations, collects the assets and
restarts Gunicorn. It reports the recorder unit as optional and installs
nothing.

r0152 installs it. Under its signed protected policy, the Update Center renders
`isadoraair-manual-aircheck.service` with the station's application account and
root, writes it as `root:root` mode 0644 in the systemd unit directory, reloads
systemd and checks that systemd loaded it. The unit is install-only: no update
enables, starts or restarts it. An update from r0150 or r0151 does the same. A
unit that was installed by hand is replaced only if its bytes differ, and its
enabled and active state is left as it was. The Django Aircheck configuration
is not changed. If a recorder is running during an update, it keeps the
previous code until an OS operator restarts it, so stop any recording and the
recorder before installing.

After the protected job succeeds, confirm the delivered unit:

```bash
systemctl show isadoraair-manual-aircheck.service -p LoadState -p ActiveState -p UnitFileState -p User -p Group -p PrivateIPC
```

On first delivery expect an inactive, disabled unit. Its runtime directory is
created by systemd as the service UID with mode 0700, and the recorder creates
its Unix socket in that directory with mode 0600. Gunicorn runs as the same UID.
The service joins the station's existing ALSA IPC namespace. Keep the
existing audio-group access and verify the active producer and recorder use
the expected UID and dsnoop IPC key and permissions. Verify the station's
existing linger, or its approved `RemoveIPC=no` setting.

## Configure before activation

- Verify the station's actual producer, native stereo rate, intended source
  routing, PostgreSQL and service identity. The intended KOGR source is
  post-StereoTool at 44.1 kHz. The intended WRJE source is Studio Monitor
  before StereoTool at 48 kHz. Read the live producer parameters at each
  station. Keep its existing physical routing.
- Verify FFmpeg with FFprobe and the selected FLAC or libmp3lame encoder when
  applicable. For either AAC preset, use the trusted fdkaac/libfdk-aac
  component and its real HE-AAC/AAC-LC validation. Use the established E4
  provisioning procedure for a missing or unverified dependency.
  `python manage.py validate_runtime_components` reports selected native
  component requirements after the configuration has been applied. The
  enabled AAC presets select that requirement even without a streaming
  encoder. [Native provisioning](RUNTIME_PROVISIONING.md#e4-native-fdkaac-adapter)
- In Django Admin, open **Manual Aircheck configuration**. Set persistent
  staging and destination directories writable by the station account, using
  normalized absolute paths. Then choose **Staging mount** from the list of
  mounted persistent filesystems. The list shows each mount point, type and
  free space and marks the one that holds the entered directory. A new
  configuration preselects that one; check it before saving. The stored value
  is the filesystem's `UUID=`, otherwise its `PARTUUID=`, otherwise its mount
  source. After changing a directory, save and reopen the form to refresh the
  marks. **Destination mount** defaults to **Same filesystem as staging**. A
  previously saved mount stays selected exactly as written, including while
  it is not mounted. Memory, kernel, boot and read-only filesystems are not
  listed. Use private station-owned directories. The recorder creates separate private
  working directories and checks both mount identities and available space.
  Allow at least its 5 GiB reserve plus scratch and expected growth. The
  resume hysteresis adds 2 GiB after low space. Supply a Library category
  only if Library registration is needed. Any registered output begins
  without Ready-to-Air approval. Protect recordings and their recovery
  staging in the station's retention and backup plan.
- Choose the preset and handles. HE-AACv2 64 kbps is the default at a
  validated native 44.1 or 48 kHz. Preset and handle changes apply to
  future sessions. A changed encoder preset is verified apart from the
  recording and command workers. Until that completes, the previous
  settings stay applied and a new Start is refused while the
  configuration is reconciling. Changes to native rate or either storage binding
  require a controlled service stop and restart with the new verified values.
- Studio commands use the existing `aircheck.control` capability with
  authenticated requests and CSRF protection. Admin configuration still
  requires the existing station administration permission. No web role
  is granted OS service authority.

## Studio cassette control (Release D)

The Console's Aircheck control is a single cassette icon with the elapsed
time beside it. Since the Release D corrections the Remote DJ page shows the
same control (see "Remote DJ Aircheck access" below). The icon's colour shows the state, and the same state is
always available as text to assistive technology (the button's accessible
name) and in the caption below the controls:

| Icon | State |
| --- | --- |
| Gray | Ready: no recording is open |
| Red | Recording (red wins whenever a recording is open, even while an earlier file is still finalizing) |
| Yellow | Finalizing: post-roll, draining or publication of the last recording is still in progress |

* **Turning spindles.** While audio is actually being captured (recording,
  and post-roll capture) the cassette's two spindles turn counter-clockwise,
  at slightly different speeds; the cassette body stays still. They stop as
  soon as capture ends, even while the file is still finalizing, and stay
  still whenever the recorder's status is not current. They also turn when
  this account may not stop the recording. Status polling never restarts the
  turn. With the operating system's "reduce motion" setting the spindles do
  not move. Colors and the red-over-yellow rule are unchanged.
* The tooltip is "Toggle Aircheck recording.". The Auto/Manual button's
  tooltip is "Manual stops automatic playlist advancement.". On the Remote DJ
  page, a disconnected Remote Mic button says "Click to calibrate your mic
  level before connecting.".
* Short confirmations (ready, started, saved, cancelled, "scheduled
  recording continues", "recording continues") clear after about 4 seconds.
  The elapsed time, finalizing, waiting and error messages stay until the
  state changes. Status polling does not restart the 4-second timer for a
  message that has not changed. (Corrections D2.1) A new event gets its own
  full display even when its text repeats: each published file of the same
  recording ("Recording saved" for part 2), each Start (by the recording it
  started) and each declined confirmation.
* Internal state names are unchanged. The status reply gains a per-viewer
  `control` object (`can_start`, `can_stop`, `override`, `reason`, `root`).

### Recording ownership (Release D corrections, D7)

A manual recording belongs to the account that started it (the recording's
`authority`, `user:<id>`, stored by the recorder when the Start is admitted);
a scheduled recording belongs to its occurrence (`scheduler:<occurrence>`).
Ownership follows the logical recording, not a file, browser tab or Remote DJ
connection, so continuation files, rollovers and recovered files keep it, and
a refresh, a new sign-in or a reconnect as the same account keeps the right to
stop. The browser never supplies or proves the owner: the web application
names the signed-in account to the recorder in the signed command, and the
recorder decides under its own authority lock before it cuts audio, cancels
anything or writes a witness.

| Who | May stop |
| --- | --- |
| The account that started a manual recording | That recording, without confirmation, while it carries no scheduled coverage |
| Any other `aircheck.control` account | Nothing it did not start: "Recording initiated by another user. You are not authorized to stop this recording." |
| Anyone without the override, for a scheduled recording | Nothing: "Scheduled recording in progress. You are not authorized to stop this recording." |
| The owner, while their manual recording carries scheduled coverage | Nothing until that coverage ends: "Your recording is carrying scheduled program coverage. Stopping is currently unavailable." |
| A holder of `aircheck.stop_any` (station override) | Any recording, after an explicit confirmation |

* **Carried programs.** A program joins a manual recording when it airs while
  that recording is open; Stop is then unavailable to the owner. Each carried
  program's protection ends on its own once it no longer needs capture: Follow
  Program after its established actual-air end (or the grace boundary when no
  end was observed) plus the closing handle, Follow Clock after its window plus
  post-roll, then at most the bounded successor handoff wait. Stop becomes
  available again while the recording simply continues; a program that airs
  later joins it and protects it again. Nothing is released while the end is
  unknown, the program is still on air, or the recording is interrupted and
  waiting for its continuation. The program's History outcome is decided from
  the finished file, as before.
* **Station clock jumps.** A carried program releases the recording only when the recorder can place that
  program's closing boundary in the audio it has captured. If the station's clock jumps while such a program
  is being carried, the recorder may be unable to place the boundary. This applies to a forward jump past the
  program's close, or a jump followed by a long scheduling delay. The program's protection then stays in force,
  and the owner's Stop remains unavailable ("Your recording is carrying scheduled program coverage. Stopping is
  currently unavailable.") until the recording reaches its duration limit. Nothing is lost: the recording keeps
  capturing. A Station Administrator, or another account holding `aircheck.stop_any`, can end it at any time
  with the station override. The override asks for confirmation and is audited like every override Stop.
  Restarting the recorder is not part of this procedure and is not needed. Clock jumps of this kind are rare on
  a station whose clock is kept by network time. Ordinary small corrections are applied gradually and do not
  cause it. (Known limitation; the clock-discontinuity correction is deferred to the Release B F2 follow-up.)
* When Stop is unavailable the cassette stays red with the elapsed time and
  turning spindles, the caption gives the reason, and the button's accessible
  name says "Aircheck recording in progress · Stop unavailable". It stays
  reachable with the keyboard but does nothing when pressed. The page never
  shows who started the recording.
* **Station override.** `aircheck.stop_any` is seeded for Station
  Administrator only (`authz.0011`). Like the Remote DJ emergency controls it
  needs an explicit role binding for ordinary Django staff; superusers keep
  break-glass access. It is not granted by `schedule.edit`, the Remote DJ
  role or microphone authority. Every override Stop asks for confirmation
  ("This recording was started by another user. Stop it with station
  override?", or the scheduled-recording text), is checked against a fresh
  authorization, and is audited as an `authz` warning event naming the
  account, the recording, the occurrence, what was overridden and the
  optional reason.
* **Start.** Unchanged: an account with `aircheck.control` starts a manual
  recording when the recorder is ready. A second Start while a recording is
  open is answered busy.
* **When ownership cannot be confirmed** (a database error before the
  decision), nothing is stopped or cancelled and the page reports that the
  status is unavailable (503); the recorder does not enter a fault for it.
* **Different releases.** The web application and the recorder agree on a
  command contract (`command_contract` 2 in the recorder status). While they
  run different releases, recording commands are refused with "The recorder
  is not running the same release as this page. Recording commands are held
  until the update is complete." This also applies to override Stops and to
  workspace cancellations that would stop a recording.

### Remote DJ Aircheck access (Release D corrections, D7)

The Remote DJ page shows the cassette only for an account that holds
`aircheck.control` (through a role binding) **and** can reach both Aircheck
API routes, `/api/aircheck/manual/status/` and `/api/aircheck/manual/command/`
(a GroupAccess allowed prefix of `/api/aircheck/` on one of its groups). The
default `remote_dj` group has neither, so no Remote DJ gains the control by
upgrading. To give one Remote DJ Aircheck:

1. Create a group (for example "Aircheck talent") with GroupAccess allowed
   prefix `/api/aircheck/` and add the account to it. `/remote-dj/` itself is
   already allowed for Remote DJs.
2. Bind a role holding `aircheck.control` to that group.

That Remote DJ may then start a recording and stop the recordings they
started; ownership rules above apply exactly as on the Console. Do not grant
`aircheck.stop_any` for this. Removing the role or the route removes the
control at the next page load, and the server refuses commands immediately.
The Studio Mic, Line In, Remote DJ microphone, calibration and connection
controls are unchanged.

### Installing the Release D corrections

The corrections change the recorder's command contract and add a data-only
authorization migration (`authz.0011_aircheck_stop_any_capability`), so the
web application and the recorder must not run different releases while
recordings can be commanded. Aircheck stays install-only: no update starts,
restarts or enables the recorder, and it is not added to the automatic core
restart set. The protected Update Center lifecycle applies (collect static
assets, apply 0011 under its trusted migration authorization, restart
Gunicorn). Apply the additive `library.0105_logitem_playback_reclaimed_at`
migration before refreshing the engine. The signed restart plan must refresh
Gunicorn and the engine and pass the engine restart safety gate. An OS
operator restarts the recorder afterwards. Registered recording deletion
requires the refreshed engine's LogItem claim and reopen checks.

Before the source advances, confirm quiescence, against the real upcoming
schedule and not only materialized occurrences:

* no open recording intent, and no waiting, active or ending scheduled
  occurrence;
* no active or pending finalization and no unsettled file;
* no Library registration claimed or pending, no due or backoff work, and no
  unfinished file deletion;
* no scheduled recording due within the 30-minute arm window.

Hold recording commands, rule and occurrence changes, workspace file actions,
Aircheck Admin configuration and requeue/retry, and new Remote DJ Aircheck
grants from before the source advances. Drain in-flight requests before the
update. Confirm the old web workers have exited and the engine is running the
candidate with fresh queue and deck state. Check quiescence again immediately
before restarting the recorder. Restore Aircheck access after verifying all
three components and recorder readiness.

After `sudo systemctl restart isadoraair-manual-aircheck.service`, verify in
Monitoring and the status API: the candidate code and `command_contract` 2; a
clean stop and start; fresh scheduler ticks with no scheduler or authority
fault and no transport uncertainty; `ready` and `capture_ready`; the expected
verified capture source and stereo geometry; the effective preset, handles
and duration limit; resolved storage with its free-space reserve; no
configuration issue; and that the next eligible occurrence arms with the
intended handle snapshot. The updater remains forward-only; never roll back
code alone with Git.
* Pre-roll and post-roll ("handles") apply to manual, Follow Clock and,
  since Release D, Follow Program recordings. See
  [scheduled recording](SCHEDULED_RECORDING.md#follow-program-actual-air).

## Maximum recording duration

**Maximum recording duration** in the same Admin page is 240 minutes by default
and can be set from 30 minutes to 24 hours in half hours. The recorder ends a
recording that reaches it and publishes it normally. The length includes
handles, interruption gaps and continuation files. A change applies to the next
recording, never to one in progress. After a reboot the recorder counts up to a
few seconds against the limit that it cannot measure exactly, so a continued
recording usually ends slightly early rather than late. If the computer's
battery-backed clock ran slow while it was off, a continued recording can run
past the limit by that error, normally seconds. The limit protects disk space
and is not an exact cut: record the handles you need and trim afterwards.

After a power outage or abrupt reboot the recorder continues an interrupted
recording as soon as it can, using the computer's own clock. It does not wait
for network time synchronization. Times recorded before synchronization are
marked unverified in the recording's evidence, not shown as verified. If the
clock is clearly wrong (earlier than the interruption, or so far ahead that more
than 30 minutes seem to have passed), the recording is not continued, and what
was already recorded is published as recovered.

The page shows what the running recorder enforces. After an update, a recorder
that has not been restarted enforces no limit and the page says so. For this
update, follow the order in the
[recorder foundation](AIRCHECK_RECORDER_FOUNDATION.md#deployment): confirm no
recording is active, stop the recorder, update, then start it and check the
reported limit. The storage figure beside the slider is an
estimate for one recording. FLAC has no fixed size; the uncompressed figure
shown for it is a reference only. The free-space reserve applies as before.

The recorder now keeps the last 120 seconds of audio in memory (about 21 MB at
44.1 kHz, 23 MB at 48 kHz). This does not change manual pre-roll or write
anything to disk. [Engineering contract](AIRCHECK_RECORDER_FOUNDATION.md)

## Enable or disable

Production activation requires the accepted
[1.26-A shared source admission](ENCODER_SOURCE_ADMISSION.md) to be installed
and running in the encoder manager, with station-specific readiness and
operator approval. After those
gates, save **Enabled** in Admin. Start the unit as an OS operator with
`sudo systemctl start isadoraair-manual-aircheck.service`. In Monitoring,
verify the selected preset, verified producer, native stereo capture, storage
readiness, and idle status before approving an operator recording. Once the
station has completed its authorized acceptance, use
`sudo systemctl enable isadoraair-manual-aircheck.service` if it should run at
boot. The Admin setting alone does not start a stopped OS unit.

For routine disablement, clear **Enabled** in Admin under the normal station
workflow. That cancellation fences new admissions and prevents automatic
continuation where the cancellation is durable. Observe terminal state and
preserve any pending source. Then run
`sudo systemctl disable --now isadoraair-manual-aircheck.service` if stopping
the service or removing boot startup is required. Disabling an active intent
can leave recoverable incomplete audio. For a planned maintenance stop with
a complete output, use the Studio Stop and allow publication to settle first.

## Failure and recovery

Check the unit journal and Monitoring's expanded Aircheck detail when
readiness fails. A valid cold FFmpeg executable has up to 15 seconds per
startup check. An unavailable, invalid or timed-out dependency is reported
and fences new Start. Correct the dependency and restart the isolated
recorder through the OS workflow. Preserve its bound staging, durable
PostgreSQL intent and permanent recordings for reconciliation.

**Database errors.** A recorder database error leaves its command authority
unconfirmed. This includes a PostgreSQL restart or upgrade while the recorder
is idle. The recorder then refuses new Start until an OS operator restarts the
service with `sudo systemctl restart isadoraair-manual-aircheck.service`. The
unit does not restart itself for this. An active recording ends without
automatic continuation, and its source is retained. A Start whose database
commit could not be confirmed is marked so that it does not resume after the
restart. That mark is written to staging. If Monitoring still shows a recording
intent that should not resume, or reports a cancellation witness problem,
first clear **Enabled** in Admin, which durably cancels the open intent. Then
enable it again and restart the unit.

**Database credential rotation.** The
[credential rotation procedure](DATABASE_CREDENTIAL_ROTATION.md) does not
check the recorder unit, and a running recorder keeps the previous password.
Before rotating, stop any recording in Studio, let publication settle, and run
`sudo systemctl stop isadoraair-manual-aircheck.service`. After rotation
completes, start the unit again if it was running.

Recovery from an unexpected interruption can produce a separate linked
`-contN` file, with a recorded gap. If the recorder exits uncleanly a
second time within ten minutes of continuing, the recording is not continued
again. Restarts while it only holds the recording, before it starts continuing,
do not count.
Check staging storage and review the recovered files in the Library. An
interrupted attempt can leave an empty staging directory. It is listed as an
orphan and is not removed automatically. A
committed Stop ends the intent even when source finalization is still
pending. The qualified limits are 30 minutes and ten continuations per
rolling 24 hours. Source completeness can remain uncertain after a
failure. Preserve the stage and evidence in that case.

For a missing or quarantined recording, Admin's **Retry finalization** resumes
from the stage that failed. A source left by an interrupted recorder is checked
again from its staged evidence. It is published as normally completed only if
that evidence proves an operator Stop and a successful encoder finish;
otherwise it is published as recovered. All source checks still apply.

Before application source advance, keep Manual Aircheck inactive and use
the protected job's plan, durable milestones and checkpoint rules. After
source advance, prefer an ordinary protected fix-forward release. As an
operator rollback of **activation**, disable the affected recorder (Manual
Aircheck configuration, then stop `isadoraair-manual-aircheck.service`) and
repair it; streaming is unaffected and there is no other Aircheck system to
switch to (Legacy Aircheck was retired in 2.1-A). Preserve the database schema
and all stages, recordings, rendered units and local configuration. A release rollback
requires separately authorized whole-station disaster recovery from a
compatible backup and payload. The protected updater is forward-only.
[Update Center recovery rules](UPDATE_CENTER.md#failure-retry-and-rollback) ·
[Disaster-recovery runbook](DISASTER_RECOVERY_RESTORE.md)
