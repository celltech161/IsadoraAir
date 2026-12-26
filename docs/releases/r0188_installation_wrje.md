# r0188 installation and qualification: WRJE

This guide is for **WRJE only**. KOGR has [its own](r0188_installation_kogr.md) and needs its own authorization.

r0188 adds a Python package, so **the operator installs it by hand**; an Update Center job refuses it. The program on the air is not interrupted: only Gunicorn
restarts, and pages are unavailable for some seconds. There is no migration.

The authorization gives four values: the **commit**, its **tree**, the SHA-256 of the **manifest** and the **fingerprint** of the plan. Without all four, stop.

Run everything as the station's own user, in one terminal, with no upload, CD rip or Remote DJ session. Choose a quiet hour: the scan at the end keeps the hard disk busy.

## 1. Prepare

1. A current backup of r0187. The nightly one will do if r0187 was installed before it. To make one now:

```bash
sudo systemctl start isadoraair-backup.service
```

   The program looks for the receipt of a backup of r0187 that is less than 30 hours old. **If the backup of WRJE writes no such receipt,** make sure in another way that the database, the checkout and the venv can be restored, and name that when you start part 2: put `CHECKPOINT='what and where'` in front of `bash`, in each step.

2. Hold the background analyzer. Requests made meanwhile wait:

```bash
sudo systemctl stop isadoraair-analyze.path isadoraair-analyze.timer
```

3. **This does not stop an analysis that is running.** Go on when this prints `inactive`; `activating` means that it is still at work and ends by itself:

```bash
systemctl is-active isadoraair-analyze.service
```

4. Get the published release. This changes no file of the station:

```bash
git -C /opt/isadoraair fetch --no-tags origin refs/heads/main:refs/remotes/origin/main
```

5. Take the installation program out of it. Put the authorized commit in place of `COMMIT`:

```bash
git -C /opt/isadoraair show COMMIT:docs/releases/r0188_manual_install.sh > ~/r0188_manual_install.sh
```

**From here on, whatever happens, finish with part 4.**

## 2. Install

Every step ends with `ok:` or with `STOPPED:` and the reason. **After STOPPED do not try to help it along; report it.**

1. Check. Put the four authorized values in place of the words. This checks the interpreter and platform (Python 3.14, x86_64), the release, its chain and plan, the
   backup, and that no update job is running:

```bash
bash ~/r0188_manual_install.sh begin ~/r0188-record COMMIT TREE MANIFEST_SHA256 PLAN_FINGERPRINT
```

2. The package. It must say `no other package changed and there is no new dependency finding`, or that the same files are already installed:

```bash
bash ~/r0188_manual_install.sh package ~/r0188-record
```

   The lists of packages before and after are in `~/r0188-record`. If it finds **another Jiter**, it stops and changes nothing. Do not uninstall that one.

3. The release. It asks for the sudo password, moves the checkout and restarts Gunicorn at once:

```bash
bash ~/r0188_manual_install.sh advance ~/r0188-record
```

   It prints how long pages were unavailable, and the PIDs and InvocationIDs that changed. **Only `isadoraair-gunicorn` may appear there.** The full lists are
   `services-before.txt` and `services-after.txt` in the record.

4. What the Update Center thinks. It must say `the Update Center recognizes r0188`:

```bash
bash ~/r0188_manual_install.sh confirm ~/r0188-record
```

5. Open the console and *Updates*: r0188 is installed, and nothing is to be done. The program is still on the air. This prints nothing:

```bash
systemctl --failed --no-legend
```

## 3. Qualification

The analyzer is still held, so that nothing else changes what is compared.

**First, the hard disk.** This reads 300 random waveform files and changes nothing. Its first pass shows the disk; send its output:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' nice -n 19 ionice -c3 ./venv/bin/python -B manage.py shell -v 0 -c "exec(open('docs/hidden_track_detection/station_benchmark.py').read(), globals())"
```

1. Record the Library as it is. It only reads, and writes to `~/r0188-record/state`:

```bash
cd /opt/isadoraair && RECORD=~/r0188-record PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c "exec(open('docs/releases/r0188_station_state.py').read(), globals())"
```

2. Reports > **Hidden Track Detection**. Hard-reload the page once (Ctrl+Shift+R), leave the settings as they are (Ready to Air *Yes*, all music-appropriate
   categories) and click **Scan for hidden tracks**.
3. Run the command of step 1 again. It must say **`0 changed`** for Tracks, cue points, analysis jobs, review decisions and waveform files. An edit or a delivery made
   meanwhile is listed with its Track ID; repeat steps 1 to 3 then.
4. Scan once more, and write down both scans:

| | First scan | Second scan |
|---|---|---|
| Elapsed | | |
| Tracks considered / scanned | | |
| Skipped, with the reasons | | |
| Unverified | | |
| Suspects | | |

| Accept when | Done |
|---|---|
| Both scans finish without an error. **No duration is required of WRJE:** the first scan shows the disk, the second mostly the processor | |
| The numbers of both scans are the same. There is no earlier value to compare with; WRJE has damaged files, so skipped and unverified Tracks are expected | |
| The Tracks under "not covered reliably" have a plausible reason; one of them opens on Track Detail | |
| Nothing changed (step 3) | |
| The program went on normally during the scans, and the engine has the same PID and InvocationID as in `services-before.txt` | |

If a request takes longer than 30 seconds, the web server stops it and the page shows an error. Then stop scanning, send the output of the measurement, and leave the release installed.

This shows the engine's identity:

```bash
systemctl show isadoraair-engine -p MainPID -p InvocationID
```

**Start no analysis of the whole Library,** also if Tracks are listed as unverified.

## 4. Start the analyzer again

Always:

```bash
sudo systemctl start isadoraair-analyze.path isadoraair-analyze.timer
```

Both must print `active`:

```bash
systemctl is-active isadoraair-analyze.path isadoraair-analyze.timer
```

## 5. Recovery

**Releases go forward only.** Do not check out r0187 by hand, and do not uninstall Jiter.

- **STOPPED in `begin` or `package`:** the station is still r0187 and works as before, also if Jiter is installed already: r0187 does not use it. Do part 4 and report.
- **STOPPED in `advance`, before "sudo is needed":** the same.
- **Pages answer "IsadoraAir pages are temporarily unavailable":** the checkout is r0188 and Gunicorn still runs r0187. The program on the air is not concerned. Run

```bash
sudo systemctl restart isadoraair-gunicorn
```

  and then step 4 of part 2.
- **The connection broke during `advance`:** log in, run `git -C /opt/isadoraair rev-parse HEAD`. If it is the authorized commit, restart Gunicorn as above and go on with step 4.
- **A fault in the release itself** is corrected by a following numbered release, through the Update Center.
