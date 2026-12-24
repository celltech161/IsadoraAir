# r0183 installation and qualification

Use the protected Update Center job from a clean, accepted r0182 at `60b8b4ec0bd422f530a8e5631a0b0c26535cb7e6`. Obtain the published
r0183 SHA and manifest digest from the authorized release record. The operator performs the install. **Each station needs its
own authorization**, and so does the recorder restart in part 4.

There is no migration. The job restarts Gunicorn and the Active Message worker and **does not restart the audio engine**.

Run every command as the station's own user, away from the top of the hour, with no upload, CD rip or Remote DJ session and
no Active Message being prepared. The web console drops for a few seconds.

## 1. Before

1. r0182, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. The Update Center must show one release, r0182 to r0183, no migration, and the restarts of Gunicorn and the Active Message
   worker, and nothing else. If it shows anything else, stop.

4. Hold the background analyzer. Requests made meanwhile wait:

```bash
sudo systemctl stop isadoraair-analyze.path isadoraair-analyze.timer
```

5. **This does not stop an analysis that is running.** An analyzer that goes on through the update keeps using the older code. Do not
   start the Update Center job until this prints `inactive`:

```bash
systemctl is-active isadoraair-analyze.service
```

   `activating` means that it is still running. With a long queue it finishes its file after about 10 minutes and ends; repeat the
   command until then. That is the best way.

6. **Only if it must be interrupted:**

```bash
sudo systemctl stop isadoraair-analyze.service
```

   Then repeat command 5. If it prints `failed`, the analyzer was stopped, too; clear that and look again:

```bash
sudo systemctl reset-failed isadoraair-analyze.service
```

   Nothing is lost: the queue is in the database, a waveform is replaced only when it is complete, and earlier ones stay. The one
   Track that was being analyzed stays `running` in the count below until the analyzer starts again.

7. With the analyzer inactive, count the jobs. This only reads. **Keep the output:**

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from collections import Counter; from library.models import TrackAnalysisJob as J; print(sorted(Counter(J.objects.values_list("state", flat=True)).items()))'
```

**From here on, whatever happens, finish with both started again (part 3).**

## 2. Install and verify

Immediately before starting the job, command 5 must still print `inactive`. Start the job in the Update Center. Then check:

1. The checkout is the published r0183 commit and clean (command 1 above).
2. Command 2 of part 1 again: **only Gunicorn and the Active Message worker** have a new PID and InvocationID.
3. The count of part 1 again: the same numbers. The update queues nothing and reopens no failed job. (Requests that operators or
   deliveries made meanwhile may add to `pending`.)
4. The web console opens, playout is normal, the Update Center reports the protected updater as ready, and this prints nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 3. Start the watcher and the timer again

Always:

```bash
sudo systemctl start isadoraair-analyze.path isadoraair-analyze.timer
```

Both must print `active`:

```bash
systemctl is-active isadoraair-analyze.path isadoraair-analyze.timer
```

The 30-minute fallback timer's drop-in stays in force. This must still print `RandomizedDelayUSec=1min` and name `20-fallback.conf`:

```bash
systemctl show isadoraair-analyze.timer -p RandomizedDelayUSec -p DropInPaths
```

**If jobs were pending or running**, the queue must go on. Click **Reanalyze Track** on any healthy Track: that wakes the analyzer, which
then continues with the rest. Without it the timer does so within about 30 minutes. A Track that was interrupted is taken up again by
itself, and its attempt is counted once. After a few minutes run the count again: `running` belongs to a new Track, `pending` falls
and `completed` rises.

## 4. Later: the Aircheck recorder

Separately authorized, at any later time. The conditions are those of
[MANUAL_AIRCHECK.md](../MANUAL_AIRCHECK.md#installing-the-release-d-corrections): no recording, no finalization or registration pending, and none scheduled to
start within 30 minutes. The Aircheck page must show it ready and idle immediately before:

```bash
sudo systemctl restart isadoraair-manual-aircheck.service
```

Afterwards the Aircheck page and Monitoring must show the recorder ready. Do not restart it to complete the installation.

## 5. Qualification

The answers are in Track Detail > File Info > **FLAC Verification**.

| # | Do | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 1 | Open a FLAC song that was not analyzed since the update | Checksum and Sample count: *Not verified*; its waveform is there and trusted as before | | |
| 2 | Click **Reanalyze Track** on one ordinary stereo FLAC | completed with D4-P; Checksum *Verified*, Sample count *Matches*; the same waveform and cue points | | |
| 3 | The same with one mono FLAC, if one is known | the same two answers | | |
| 4 | Open an MP3 or another Track that is no FLAC | there is no FLAC Verification | | |
| 5 | The next natural Weather or other FLAC delivery | published and Ready to Air as before, with both answers | | |
| 6 | The next natural Active Message | aired as before | | |
| 7 | The count of part 1, right after the update | nothing was queued by the update and no failed job was reopened | | |
| 8 | Part 4 | recorder ready after its restart | | |
| 9 | At the end | no failed service, Monitoring OK, the engine's PID and InvocationID unchanged, playout normal | | |

- **At KOGR:** Track 37266 is a mono FLAC for test 3, and Track 37550 is an MP2 for test 4. If a mono Track was last analyzed before
  r0181, its cue points may move a little; that is the correction of r0181.
- *Unavailable* is a good answer, too: the file has no checksum or states no length.
- Dedication intros are 24 kHz mono: their checksum stays *Not verified*, and their sample count matches.
- **If a song shows a mismatch,** the update has not harmed it, and it goes on playing. Note the Track, click **Check Media Integrity**
  and report both answers. Do not replace the file for this alone.

Tests 5 and 6 need no artificial messages, and the release can be accepted before they occur.

**Do not reanalyze a whole category or library for this release, and do not request the failed Tracks again.**

## 6. Recovery

**Updates go forward only.** If the job stops, do part 3 and follow what the Update Center reports. Do not check out r0182 by
hand. r0182 can read the waveforms written by r0183; it ignores the new findings. If findings turn out to be wrong, nothing has to be
undone, because nothing uses them.
