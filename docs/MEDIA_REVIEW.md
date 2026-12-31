# Media review

How an operator deals with media that a check found suspect. First release of R10-C; design and later releases:
[r10c/README.md](r10c/README.md).

**A finding never changes a Track.** It does not switch Ready to Air off, hold, move, rewrite, unload or analyze anything. Only a
person's decision does, and only what this page describes.

| | Where | Written by |
|---|---|---|
| Technical finding | analysis job, integrity check, on-air playback check, playback incident, FLAC verification | the checks |
| Administrative disposition | `MediaReview` | an operator |
| Approval | `Track.ready2air` | operators, and deliveries as before |

## Where

- **Library Reconciliation, Media review:** the list. Only FLAC mismatches in it need a scan.
- **Refused deliveries,** in the same place: new audio of recurring programs that was not published ([DELIVERY_ADMISSION.md](DELIVERY_ADMISSION.md)).
- **Track Detail:** the decisions stand beside the page's player, which plays for them (on a phone under *Review…*). The Integrity
  status under File Info names condition and decision; findings and history are folded away below it.

Both need `library.manage_tracks`. A Contributor sees only the state of an own upload. Every decision stays in Django Admin
under *Media reviews* (read only) and is reported in Recent Events.

## States

| State | Meaning |
|---|---|
| Needs review | an adverse finding and no valid decision. Worked out when asked for, stored nowhere |
| Accepted as-is | an operator found this file fit for use. The findings stay on show unchanged |
| Held: needs repair or replacement | an operator does not want it used |
| Resolved | an operator released a hold, and nothing adverse is known now |
| Could not be checked | the check itself failed (time limit, killed program). Says nothing about the file |

Adverse: strict refusal, damaged or incomplete, incomplete last frame, unproven, FLAC checksum or length mismatch, confirmed
playback incident, refused by the on-air decoder, missing, a file replaced with other or unproven audio. Not adverse: range-verified, `no_loss_found`, no checksum.
A finding about an earlier file is marked as such and stops counting once an analysis or check has seen the present one.

## Which file a decision is about

An acceptance stores the file's complete witness (path, device, inode, size, modification and change time), its SHA-256 (files up
to 256 MB, read once, at that moment) and the revision of the decoded audio if it is known. It stays valid

- while the complete witness is the same. A file rewritten in place with its old size and modification time is another file:
  its change time gives it away;
- after a move by the station (Track Detail, bulk edit, Reconciliation), if the moved file still has the accepted SHA-256. It is
  read once for that, after the move, and only for an accepted Track;
- for another file with proven equal decoded audio (tags edited in a readable file): the waveform file must name the same audio
  and the present file. Track Detail sees to that when it writes tags ([CUE_MARKERS.md](CUE_MARKERS.md)); otherwise an analysis does;
- for a file with the same SHA-256 that was moved or restored by other means, after *Compare with the accepted file*.

A permission change or a new hard link also changes the change time and needs that comparison. A playback check counts only for
the complete witness.

Otherwise it is stale and the Track needs review again, unless a check has found the new file good. Ready to Air does not change.
Editing the tags of a file that cannot be decoded also makes it stale. **A hold never becomes stale.**

The page's audition plays exactly the file it describes. If the file, a finding, an answer of a check, Ready to Air or the decision
changes before the operator decides, nothing is recorded and the page shows the present state. A new answer counts as a change even if it
says the same. That the audio is not managed by another part of the system is checked again at the moment of recording.

**Cannot be accepted:** a missing or empty file; one the on-air decoder refused; one without usable audio, until the on-air
playback check has played it. A file of which only the audio inside is verified has no adverse finding and is not in the list, but can
be accepted.

**A file rewritten in place** with the same size and modification time keeps its adverse findings, but nothing good is said of it: a
click on the status verifies it afresh. A strict pass of exactly the present file then answers earlier findings that are not known to
be about it. A failed analysis stays in the details and in the Media review list until *Reanalyze Track*.

## Playing is not completeness

Three separate things: the browser plays it (not every format), GStreamer plays it on request (*Check on-air playback* in the list, the Integrity status in Track Detail; in the background
analyzer, without sound), and the recording is complete (integrity check). Neither way of playing proves the last.

The on-air check has three answers:

| Answer | When | Effect |
|---|---|---|
| Played | GStreamer reached the end of the file | none on the findings |
| Refused | GStreamer twice reported an error of the file: no known format, wrong format, demultiplexing, decoding, no audio in it | the file cannot be accepted |
| No answer ("Playback was not verified") | anything else: time limit, unreadable file, missing decoder or element, no memory, failed pipeline, or an error that does not name its cause | none; it never prevents an acceptance |

## What a hold does

The Track is not **loaded** for air from now on, and Ready to Air is switched off. It is kept in place: file, category, playlists,
slots, rows of built hours and cue points stay as they are, and it can still be auditioned, checked, analyzed and edited. The hold
outlasts reanalysis, edits, a new file and deliveries. Only *Release* or *Accept* ends it; both offer to switch Ready to Air on
again, which is always the operator's choice. A release counts at once, without a restart.

| Path | With a held Track |
|---|---|
| rotation, holiday picks, fill, live fill, Hour Refill, song requests, urgent category insert | never chosen |
| fixed rotation slot, playlist | that place is left out; the preview says so. A source with nothing else is an error, not an empty hour |
| hours already built, forced and inserted rows, DST repeat | passed over when their turn comes; the next item plays |
| console and Remote DJ insert, *set next*, Song Swap, swap in a draft | refused with the reason |
| sound effects cart that uses the file | does not start |
| restart of the engine | an interrupted held Track is not resumed; the next item plays |
| delivery, import, Admin, any other program | the new audio is stored, Ready to Air stays off |

Only the Tracks that a write reaches are checked and locked for this. An approval and a release at the same time wait for each other,
and the later one sees the other's result; other Tracks are never touched.

**A deck that has loaded the Track or is playing it is never interrupted,** neither by a hold nor by a finding. The exact limit:
the engine looks for a hold inside the database transaction in which it claims the row for a deck, just before it opens the file.
A hold that is committed by then keeps the file closed. A later one lets this occurrence play to its end, including seek, pause,
resume and the engine's own retries. The next occurrence of the Track is refused. After a restart of the engine nothing is loaded,
so nothing is exempt. A sound effect that is playing also ends normally.

**In *Coming Up*** such a row stays visible at its place, marked *On hold*. It is not a candidate for air: it has no NEXT, cannot be
dragged and has no expected time. Only **Swap** is offered, to put another Track in its place. A row is passed over when the
item before it starts, so it can be swapped until then.

A row that is passed over is not claimed, has no play event and is not marked as played. Recent Events names it with the reason.
Hour Refill records it as an automatic skip (reason `media_hold`). Its switch is **On Hold cause** in Hour Refill Policy: *follow Automatic
skip* (default), on, or off.

Audio of Spoken, Active Messages and Weather/AMBER has its own recall and cannot be held or accepted here.

## Approving

Switching Ready to Air on for a Track that needs review, or whose analysis has not finished, gives a warning in Track Detail, bulk edit and Admin.
Whether a finding also refuses is the station's choice in Django Admin, **Media Review and Admission**:

| Setting | A Track that is not Ready to Air yet and has an open finding |
|---|---|
| **Report only** (default) | warning; it can be approved |
| **Require review** | must be accepted as-is first. Bulk edit and Admin leave it out and name it |

It covers every way to approve: Track Detail, Bulk edit, Django Admin's action, list and form, and *Release hold* with Ready to Air. What
counts is the file the Track has after the edit. In Admin's form, a new Track or a new path is judged by what is known about that file: missing,
empty or refused by the on-air decoder is not approved, an analysis that has not finished is a warning. Such a new file also ends an earlier
approval if it cannot be played. A hold can always be released without Ready to Air. A Track that was Ready to Air before its hold goes back
without a review only with the file it had then.

One thing takes Ready to Air away without an operator: `import_songs` finds that the file of a Track holds other audio than the Track had
([MEDIA_ANALYSIS.md](MEDIA_ANALYSIS.md)). The approval was for the earlier audio. *Replaced file* stays listed until somebody accepts, holds or replaces it.

**Replaced audio needs its own analysis and its own acceptance, in this order.** An operator approves a recording, and its cue points with it.

- Until a complete analysis of exactly the present audio has succeeded, the file cannot be accepted, and nothing else switches Ready to Air
  on: Track Detail, bulk edit, Admin, or releasing a hold. The panel says whether the analysis waits, failed or is of an earlier file. Unless one waits already,
  it offers *Analyze this file now*. *Refresh Waveform* is not enough, because it calculates no cue point.
- A finished analysis approves nothing. Somebody has to listen and choose *Accept as-is*, which can switch Ready to Air on. After that the
  Track is an ordinary one again, also with other tags. This holds whatever *Require review* says.
- If the file is replaced once more, both are needed again.
- Where nothing is on record about the earlier audio and the length fits, the Track is only listed. It keeps Ready to Air and can be
  accepted at once.
- **Limit:** a Track that loses Ready to Air stays in the hours that are already built, and a deck that has it plays on. To keep it from being loaded, hold it.

*Require review* counts from the next approval on, without a restart. It only looks at the step from not ready to ready: no Track that is
Ready to Air loses that, and none is held. With it on, a file that is missing, empty, without audio or refused by the on-air decoder cannot
be approved at all, only replaced. An unfinished analysis (except of replaced audio, above), or a check without an answer, is a warning and no obstacle. Deliveries and
automatic publication do not ask; recurring deliveries have their own setting on the same page ([DELIVERY_ADMISSION.md](DELIVERY_ADMISSION.md)). What can be done about a bad file is in [MEDIA_REPAIR.md](MEDIA_REPAIR.md).

## Technical

- `library/services/media_holds.py` alone decides whether a Track is held. The binding check is in `PlaybackEngine._claim_playback_occurrence`;
  that nothing makes a held Track ready is in `Track.save` and the Track queryset. Details and measurements:
  [r10c/HOLDS_AND_RANGE_CUE_OUT.md](r10c/HOLDS_AND_RANGE_CUE_OUT.md).
- `library/services/media_review.py`: findings, state, decisions, list. `playback_checks.py`: the playback check.
- `GET /api/tracks/media-review/`, `GET|POST /api/tracks/<id>/review/`, `POST /api/tracks/<id>/playback-check/`,
  `GET /api/tracks/<id>/audio/?revision=`.
- One current row per Track by constraint; rows are added, never edited. The Track's row lock orders decisions and approvals.
- The list reads the database and the file status of the 25 Tracks shown and of accepted files (at most 5,000, 1.5 seconds; otherwise the page says that not all were compared). It
  reads no audio and starts nothing. 40,000 Tracks with 2,303 findings: 20 to 23 queries, 0.15 to 0.33 s per page on KOGR's test database.
- FLAC checksum and length mismatches are stored in the waveform file. The list has those of the last reconciliation scan that no newer
  comparison has settled ([INTEGRITY_EVIDENCE.md](INTEGRITY_EVIDENCE.md)); it reads the waveform file again where something changed since, for at most 1.5 seconds,
  and keeps what it did not get to. Track Detail shows them at once.
- An adverse answer of an integrity check, and a decode that a command saw fail, stay listed while another check waits and if it fails. Only a check that
  could be made replaces them.
- Migration `0116_media_review` adds two tables. Processes of an older release ignore them; a held Track is not Ready to Air for them either.

## Installing r0184

As for r0182 and r0183: stop the analyzer's watcher and timer (`isadoraair-analyze.path`, `isadoraair-analyze.timer`), then confirm that
**`isadoraair-analyze.service` itself is inactive** before the Update Center job starts. A running analyzer keeps the older code. Start watcher
and timer again afterwards. The installation guide of the numbered release has the commands.
