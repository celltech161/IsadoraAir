# Media Upload History and import qualification

**Reports → Media Upload History** (`/reports/uploads/`) lists what was imported into the Library, what each file was
found to be, and what still wants an operator. It answers "which of these 350 songs do I need to listen to?".

Upload → Analyze → Verify → Detect → Review → Approve

It is a report over the existing analysis, integrity, media-review and deletion machinery. It adds no checker, no queue,
no worker, and it approves nothing: **Ready to Air is set the way it always was.**

## What is recorded

| Recorded | Not recorded |
|---|---|
| Browser uploads (`/library/import/`) | Recurring syndicated deliveries and weather, ID and forecast refreshes |
| CD rips started from the import page | OGRemote and Remote DJ material |
| New files taken in by `import_songs` | Replacement or repair of an existing Track, reanalysis, reconciliation scans |
| Files imported from Library Reconciliation | |

History starts with the release that introduced it. Nothing earlier is reconstructed.

One **upload session** is one selection of files, however many requests the browser needs to send it. Every selected file has
an entry, including one that was refused or never arrived.

| Session state | Meaning |
|---|---|
| Uploading | files are still expected |
| Interrupted | files are still listed as expected, but nothing has arrived for an hour, or the upload was stopped |
| Analyzing | everything arrived; analysis or verification is not finished |
| Incomplete | finished, but some selected files were never received |
| Complete | finished |

Sending the same selection again within the same session (the **Upload the N files** button after a failure) does not import
a file twice. Choosing the same files again later is a new session and imports them again, as before, and the report says
what else had that content:

| Shown | Meaning |
|---|---|
| Duplicate | this file and the named Track's file hold the same content **now**: both are still the files that were compared |
| Matched at import | an earlier import of the named Track had this content, but they are not known to be the same now: a file was replaced, repaired, converted or deleted since, or the match could not be confirmed when this one came in |

Nothing is read to show this; it compares the identity of each file (place on disk, size, modification time) with the one
recorded. So a copy that is later converted, such as a WAV that the analyzer turns into FLAC, reads *Matched at import*, and
so does a file that was moved to other storage. A replacement is not compared with the old content of the Track it replaced.

## Dates

The page opens with **From** seven days before today and **To** today, in the station's calendar. Both can be changed or cleared.
What you set stays through sorting, paging, other filters and a reload; **Clear** empties both. Opening the page from the menu
starts again with the last seven days. A link that names a date (also an empty one) or one upload session opens as it says, with
no dates of its own added. Both CSV exports follow the dates on screen.

A file is **dated when it was imported**. A file that was not imported (rejected, failed, never received or still awaited) is
dated when the upload that named it was listed, and is marked *(listed)*. The table, the From and To filters, sorting and the
counts all use that one date, and the Music Adds CSV's *Date added* is the import. An upload that is interrupted and finished
the next day has files on both days, and its session is listed under each. A session's heading gives when it was started.

## Qualification

After an import, the analyzer does what it did before. When it has finished a file, it also writes the result into that
file's history entry:

| Condition | Colour | Same meaning as on Track Detail |
|---|---|---|
| Excellent | green | nothing adverse was found |
| Needs Review | amber | something an operator should look at |
| Damaged | red | confirmed loss or refusal |
| Unknown | grey | the check could not conclude. **Not** damage |
| Analyzing | blue | not finished |

### The import check for missing audio

A file that ends early can decode without an error, so "it decoded" does not mean "it is all there". Once the analyzer has
verified a **newly imported** file, the file is read once more and its structure compared with what it says about itself:
for MP3 and MP2 the frame headers and the stated frame count, for other formats only what the container's layout says.
**Nothing is decoded.**

| What the reading finds | What happens | Condition shown |
|---|---|---|
| Nothing against the file | nothing | Excellent |
| The last frame is incomplete | the ordinary integrity check | Needs Review |
| Frames missing, cut short or damaged | the ordinary integrity check | Damaged, if the check confirms it |
| Audio may be missing, or the file could not be read, and the check cannot be completed | the check is recorded as failed | **Unknown** |

The integrity check is the existing one (the same as after a failed analysis, or a click on a status). It does decode, it
runs after all waiting analysis, and the file reads *Analyzing* until it has answered. Its answer replaces what the reading
saw. While it has no answer, the file is never shown as Excellent, on Track Detail or here; replacing the file removes the
doubt about the old one.

How it relates to the other checks:

- **D4-P analysis** decides whether the audio can be verified and measured, and finds an incomplete last frame or data
  around the audio when the whole file is refused. It does not count frames in a file that decodes. The reading covers that
  one gap and only runs when D4-P verified the file and no integrity check exists yet.
- **Integrity verification** is unchanged in what it does and what its answers mean. The only new thing is one more reason
  to ask for it.
- **FLAC** checksum and length mismatches are still found by D4-P, not by this reading.
- A file the analysis could not verify gets its check as before; the reading is not used.
- Files already in the Library are never read by it.

It is not proof of completeness: a WAV cut short, a file cut and then re-encoded, or an end lost before the file was made
cannot be seen.

### If a result cannot be written into the report

Writing the result is separate from the analysis, and a fault in it never stops or changes analysis. The analyzer tries
again after 1, 5, 15 and 60 minutes; meanwhile the file stays *Analyzing* (a file that already had a result keeps showing it).
After the fifth failure the file reads **Unknown**, with *Result not recorded in this report*: look at the Track in Track
Detail for its condition. The session counts as finished and its report can be deleted. Analyzing the Track again, or
anything else that happens to it, starts a new round of tries.

The findings and condition at first qualification are kept as **original**. What happens later (a repair, a replacement, a
decision, a deletion) changes what is shown as current and never rewrites the original. A deleted Track stays listed, without
media links.

Administrative disposition (Accepted as-is, On Hold, Replaced, Repaired, Track deleted) is shown separately from the technical
condition.

The history is brought up to date by the analysis worker (`isadoraair-analyze.service`): after each job, and on the timer for
anything a check, a playback incident or a repair changed since. Opening the report reads the database only. It decodes
nothing, reads no waveform and starts no job.

## Hidden Track detection

New imports are looked at by the same detector and the same settings as the Hidden Track report
([HIDDEN_TRACK_DETECTION.md](HIDDEN_TRACK_DETECTION.md)), using the envelope the analyzer has just computed. No audio is
decoded for it and the Library is not scanned.

Switch: **Django Admin → Upload configuration → Media Upload History → Detect hidden tracks in new imports** (on by default).

| Shown | Meaning |
|---|---|
| Hidden track | a quiet gap followed by more audio: where it starts, how long it lasts, where audio resumes |
| none | looked, found nothing |
| pending | not analyzed yet |
| off | detection was switched off when the file was analyzed |
| unavailable | no waveform that belongs to the file as it is now |
| failed | the detector raised an error (in the analyzer's journal) |

It is advisory. It holds nothing, rejects nothing and moves no cue point.

## Working through a list

Filter by date, upload, operator, category, format, search text, result, analysis state, condition, finding, disposition,
hidden track, Ready to Air or duplicate. The summary counts overlap: a Damaged file is also an imported one, and a file can be
both Excellent and have a hidden track.

Each file has its own audition buttons. One player serves the page: play, pause, seek, **Last 20 s** and, for a hidden
track, a jump to the gap. Audition plays in the browser; no deck is touched. **Review** opens the same decisions as Track
Detail (Accept as-is, Hold for repair or replacement, release), with the same permission and the same "the file changed since
you looked" protection. A hold is never released by anything but a person.

## Bulk remediation

On this page and in **Library Reconciliation → Media review**, for users with `library.manage_tracks`.

1. Select files, or **Select all matching the filters** (at most 2,000).
2. **Hold…** or **Delete…** shows a preview: every selected Track, and why any of them cannot be acted on.
3. Delete asks for the number of Tracks to be typed. Hold asks for repair or replacement.
4. Each Track is checked again when its turn comes, and reports done, blocked or failed.

Both act only on Tracks that are **Damaged** now. Needs Review and Unknown are never treated as damage. Not eligible:

| Reason | Hold | Delete |
|---|---|---|
| Not Damaged, or accepted as-is | yes | yes |
| Managed by a recurring program or publisher | yes | yes |
| Repair or replacement in progress | yes | yes |
| Already held | yes | |
| In a playlist, rotation, current or upcoming log hour or queue | | yes |
| Loaded on a deck, or the engine state cannot be read | | yes |
| Used by a sound effects cart | | yes |
| The file's storage folder is not there | | yes |
| File or Track changed since the preview | yes | yes |

Delete removes the Track, its file and its waveform through the same code as deleting one Track, keeps play history, and is
reported in Recent Events. **It cannot be undone**; the file is gone unless a backup has it.

## Deleting from the Library and Track Detail

The Library's **Delete** and Track Detail's **Delete Track** use the same checks and the same deletion as the bulk delete
above, without the damage rules. A Track is left, with the reason, while it is:

- in a playlist or a fixed rotation slot, or in the log of the current or a later hour;
- on a deck, in the engine's queue, claimed by the engine, or played within its own length (plus a few minutes);
- carrying voice tracks (delete those first: deleting the Track would take them with it);
- used by a sound effects cart, or being repaired or replaced.

**Nothing can be deleted while the playout engine is stopped or its state cannot be read**, because what is loaded cannot be
known. The Library's Delete first shows what can and cannot go; if a file is repaired or replaced between that and your
confirmation, it is left alone. Track Detail does the same for the file it was showing.

Unlike the damaged-track delete, you may delete a Track that belongs to a spoken series or an Active Messages publication,
a remote-hosted one, one outside the Library folder, or one whose file is already gone: those are deliberate acts that the
owning feature already accounts for.

Django Admin and the server's maintenance commands are unchanged and do not apply these checks.

## CSV

| Button | Contents |
|---|---|
| Full report CSV | one row per submitted file matching the filters: session, when listed and when imported, artist, title, album, genre, year, category, format, duration, import and analysis result, condition, findings, hidden result, disposition, Ready to Air, Track ID |
| Music Adds CSV | artist, title, album, genre, year, category, date imported; imported music that is Ready to Air now (the Ready to Air filter can change that) |

UTF-8 with a byte order mark; cells that a spreadsheet would run as a formula are quoted. No server paths.

## Keeping and removing history

Viewing and exporting are for staff, like every report. Deleting also requires `library.manage_tracks`; under the current
rules ([AUTHORIZATION.md](AUTHORIZATION.md)) every staff account has it, and a track manager who is not staff cannot open
Reports at all.

Entries stay until a user with `library.manage_tracks` deletes their session. Deleting a session removes the report only: no
Track, file, waveform, play record, decision, hold or analysis job. A session that is still arriving or being analyzed cannot
be deleted.

The two tables are part of the ordinary database backup. A row holds no audio; allow about 1 KB.

## Limits

- The Media review list in Library Reconciliation cannot select by FLAC checksum or sample-count mismatch, which are known
  only from the waveform. Upload History can, because it stores the findings.
- A change made only by editing a Track's metadata is not copied into the history's own snapshot; the report shows the
  Track's current values while it exists.
- A WAV cut short is not found by the frame-header reading; it can be shown as Excellent.
- *Excellent* means what it means on Track Detail: the file passed the strict decoder and nothing adverse is known, not that
  the recording was complete when the file was made.
- A file damaged after its last check is not noticed until something checks it again. Nothing rechecks the Library.

## Installing

**Up to updater generation 16 only.** From generation 17 (r0191) on the updater holds the analyzer by itself and gives it back; do not
stop anything by hand.

This release changes the analysis worker, and a worker that is running keeps the older code. So the analyzer is held still
for the installation. The engine is **not** restarted; Update Center restarts Gunicorn only.

1. Before starting the Update Center job, stop the watcher and the timer:

   ```bash
   sudo systemctl stop isadoraair-analyze.path isadoraair-analyze.timer
   ```

2. Confirm that the service itself is inactive:

   ```bash
   systemctl is-active isadoraair-analyze.service
   ```

   It must print `inactive`. `activating` means a run is in progress: wait and ask again (a run hands over after at most ten
   minutes, plus the file it is on). Do not stop the service. If it prints `failed`, no run is in progress; read
   `journalctl -u isadoraair-analyze.service -n 50`, then `sudo systemctl reset-failed isadoraair-analyze.service` and ask
   again. **Do not start the job until it prints `inactive`.**

3. Install with Update Center.

4. After a successful installation, start the watcher and the timer again and check them:

   ```bash
   sudo systemctl start isadoraair-analyze.path isadoraair-analyze.timer
   ```

   ```bash
   systemctl is-active isadoraair-analyze.path isadoraair-analyze.timer
   ```

   Both print `active`. Imports and requests made meanwhile are analyzed now.

If the job fails or is stopped, start them again as soon as Update Center shows a working release: nothing is analyzed while
they are stopped. A station without `isadoraair-analyze.path` stops and starts the timer alone.
