# Deleting Tracks and their audio files

A deletion has two parts that cannot happen in one step: the Track leaves the database, and then its audio file and its waveform leave the
disk. The file goes only after the database has committed. A deletion that the database refuses never costs a file. What can go wrong is the
other way round: the Track is gone and the file is still there. Until r0196 that was easy to miss. Since r0197 it is remembered, tried again
where that is safe, and shown.

## What the operator is told

Track Detail, the Library's **Delete**, the damaged-Track deletion of Media Upload History, duplicate resolution, Django Admin and Library
Reconciliation use the same words:

| Result | Track | Audio file |
|---|---|---|
| Deleted | gone | gone |
| Already missing | gone | there was none |
| Pending cleanup | gone | still there, or its storage is not available; the background analyzer tries again |
| File kept | gone | still there on purpose, and the reason is given |
| Cleanup failed | gone | could not be removed. The error is given. It is tried again a few times |
| Blocked | unchanged | unchanged, and the reason is given |

Track Detail leaves the page only when both are gone. Otherwise it stays and says what became of the file. A deletion of several Tracks shows
totals and, for each file that is not simply gone, the Track and the reason.

## Why a file can still be there

| Reason | What happens |
|---|---|
| It changed within the last minute. It may be a delivery that is not registered yet | tried again when that minute is over |
| Another operation uses the path | tried again |
| The disk refused (permission, read-only) | tried again |
| The program ended between the two parts | tried again, at the earliest after two minutes |
| Its storage is not available: the disk is not mounted, or the Library folder is empty | waits, and goes on when the storage is back. No try is used up |
| Another file has taken its place | kept, needs a decision |
| It could not be checked that it is the same file | kept, needs a decision |
| Its path is a link, or not a plain path of this system | kept, needs a decision |
| It has more than one name on the disk (hard link) | kept, needs a decision |
| A sound effects cart plays it | kept, needs a decision |
| Another part of the system has it (Active Messages, spoken announcements) | kept, needs a decision |
| An operator chose **Keep the file** | kept. Nothing is left to do |
| Another Track uses it | kept. That Track owns it now, so nothing is left to do |

The one-minute rule protects shows that an outside program has just put in place. It and the rule about a second name do not apply to
`remove_track_file` and to dedications: there a program removes a file of its own, by name.

**Gone or out of reach?** With a disk that is not mounted, every file looks gone. So a file counts as gone only if the nearest folder that is there
is on the device that held the file, and the Library folder is not empty. Anything else waits.

* **The file was not there when its Track was deleted.** It counts as gone if every record of it (its waveform, its analysis, its checks) names the device that is
  there now. A Track with an older waveform that was never checked has no such record. Then nobody knows, and the deletion stays listed until an operator chooses
  **Keep the file**, which also dismisses it. Nothing is removed automatically, and `import_songs` leaves alone whatever appears there.
* **The disk comes back under another device number,** or the Library was copied to another disk. A file of the same size may be the one that was to be deleted.
  It is not removed, `import_songs` leaves it alone, and it needs a decision. A file of another size is another file: a new delivery, and it is registered.
  So a new file of exactly the same size needs a decision there, too.

## How it is remembered

`DeletedTrackFile` is one row per file. It is written **in the transaction that deletes the Track**, so there is no moment in which the Track is
gone and nothing knows of the file. It holds the path and the identity of the file at that moment (device, inode, size, change times), who asked
and what became of it.

* The background analyzer looks at what is due each time it runs, before its own work. It waits **at least** 1, 5, 15, 60 and 360 minutes between tries.
  How soon after that it runs depends on the station's timer: every minute as delivered, about every 30 minutes with the slower fallback timer of
  [ANALYSIS_JOBS.md](ANALYSIS_JOBS.md), sooner whenever an analysis is requested. So with the slower timer a *pending* file goes within about half an hour.
  After six tries the row needs a decision, and System Events has a warning. Nothing is tried for ever.
* The first try, every later one and an operator's decision lock the same row, so one of them is first and the others see its result. After
  **Keep the file** no try that was planned or under way removes it, also if the same file has more than one row (deleted, registered again and deleted again).
* Every try repeats all the checks, also who owns the file, under the path's registration lock. Only the very file that was to be deleted can be removed. A newer file
  at the same place is not touched.
* **Library Reconciliation** lists the files that are still there, with **Try again** (only for the same file) and **Keep the file**. It shows 200; those that
  need a decision come first, and the next ones move up as these are dealt with.
* A **waveform** that could not be removed is listed and tried again in the same way, also if the audio file is gone.
* `import_songs` does not register such a file again, also if the Track is deleted while the import reads the file. `sync_track_file` and `publish_media` do: they
  name one file that a program has just delivered. After **Keep the file** it does.
* A row that settled itself, because the file is gone or a Track has it again, is closed. Closed rows are deleted after 90 days.
* While an update holds the analyzer, the tries wait too.

A command that runs with new code before the update has created the table deletes as before, without the row.

## Who can delete a Track, and what is checked

| Way | Checks | Audio file | Waveform |
|---|---|---|---|
| Library **Delete** (one or more) | all, for exactly the files shown | removed | removed |
| Track Detail **Delete Track** | all, for the file the page shows | removed | removed |
| Media Upload History, damaged Tracks | all, and that the Track is still damaged | removed | removed |
| Contributor's own upload | all, and that it is the Contributor's own, not used yet | removed | removed |
| Duplicate resolution | all, and that the other copy is sound | the discarded one is removed | removed |
| Django Admin, one or more | all (since r0197) | removed | removed |
| `find_orphaned_tracks --apply` | all, that the file is missing, and that its storage is mounted (since r0197) | there is none | removed |
| `remove_track_file` (used by outside programs) | none but the database's own; the program owns the file | removed | removed |
| Dedications | none; the application made the file and its use is over | removed, without the one-minute rule | removed |
| Scheduled recordings, when they expire | its own retention rules | removed by those rules | removed |
| Active Messages | its own retention and evidence rules | goes to its quarantine | stays with the evidence |

*All* means: not on a deck or about to play, not in a current or upcoming log, not in a playlist or a fixed rotation slot, not on a sound
effects cart, no voice tracks (they would go with it; remove them in iPortal first), no repair, replacement or split in progress, and an engine state that is known. If the state of the engine is not known, nothing
is deleted from a page or from Django Admin.

A deletion of rows in code or in a shell (`queryset.delete()`) removes the waveforms and leaves the audio files. That is deliberate: no signal
deletes audio.

## Files that no Track has

Library Reconciliation shows supported audio files without a Track. If such a file is what is left of a deletion, the finding says which Track
it belonged to, who deleted it and when. **Delete File…** and **Delete Selected…** (up to 50) remove files without importing them first:

1. The files are named, and those that cannot be deleted are refused with the reason.
2. After the confirmation everything is checked again: it is the file that the scan saw, it is in the Library folder, not a link, has one name,
   did not change within the last minute, no Track has it, no other part of the system owns it, and no cart plays it.
3. It is removed in the same way as the file of a deleted Track, under the path's registration lock. The finding disappears without a new scan.

It needs the permission to manage Tracks. System Events records who deleted which files. Nothing is deleted by itself. Files that were left
behind before r0197 have no row, so they look like any other unregistered file.
