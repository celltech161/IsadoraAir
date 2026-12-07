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
time beside it. The icon's colour shows the state, and the same state is
always available as text to assistive technology (the button's accessible
name) and in the caption below the controls:

| Icon | State |
| --- | --- |
| Gray | Ready: no recording is open |
| Red | Recording (red wins whenever a recording is open, even while an earlier file is still finalizing) |
| Yellow | Finalizing: post-roll, draining or publication of the last recording is still in progress |

* The tooltip is "Toggle Aircheck recording.". The Auto/Manual button's
  tooltip is "Manual stops automatic playlist advancement.". On the Remote DJ
  page, a disconnected Remote Mic button says "Click to calibrate your mic
  level before connecting.".
* Short confirmations (ready, started, saved, cancelled, "scheduled
  recording continues") clear after about 4 seconds. The elapsed time,
  finalizing, waiting and error messages stay until the state changes.
  Status polling does not restart the 4-second timer for a message that has
  not changed.
* The Remote DJ page has no Aircheck control. Internal state names and the
  status/command APIs are unchanged.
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
