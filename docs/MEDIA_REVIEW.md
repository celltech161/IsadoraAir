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

- **Library Reconciliation, Media review:** the list. It needs no scan.
- **Track Detail, File Info, Media Review:** the same panel for one Track.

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
playback incident, refused by the on-air decoder, missing. Not adverse: range-verified, `no_loss_found`, no checksum.
A finding about an earlier file is marked as such and stops counting once an analysis or check has seen the present one.

## Which file a decision is about

An acceptance stores the file's witness (device, inode, size, times), its SHA-256 (files up to 256 MB, read once, at that
moment) and the revision of the decoded audio if it is known. It stays valid

- for the same file, also after a move within the Library;
- for another file with proven equal decoded audio (tags edited in a readable file);
- for a file with the same SHA-256 (restored from a backup), after *Compare with the accepted file*.

Otherwise it is stale and the Track needs review again, unless a check has found the new file good. Ready to Air does not change.
Editing the tags of a file that cannot be decoded also makes it stale. **A hold never becomes stale.**

The page's audition plays exactly the file it describes. If file, findings or decision change before the operator decides, nothing
is recorded and the page shows the present state.

**Cannot be accepted:** a missing or empty file; one the on-air decoder refused; one without usable audio, until the on-air
playback check has played it.

## Playing is not completeness

Three separate things: the browser plays it (not every format), GStreamer plays it on request (*Check on-air playback*, in the background
analyzer, without sound), and the recording is complete (integrity check). Neither way of playing proves the last.

## What a hold does in this release

It switches Ready to Air off, so rotation, fill, refill and requests no longer choose the Track. *Release* and *Accept* offer to
switch it on again; that is always the operator's choice. While the hold lasts, Track Detail, bulk edit and Admin refuse to switch it on.

**It is not a complete block.** Until r0185:

- hours that are already built still play the Track; the dialog lists the next ones;
- playlists and fixed rotation slots that name the Track still play it, also in hours built later;
- it can be inserted by hand, and a cart can play its file;
- a recurring delivery to that Track makes it Ready to Air again; the panel then says so;
- a deck that is playing or has loaded it is left alone.

Audio of Spoken, Active Messages and Weather/AMBER has its own recall and cannot be held or accepted here.

## Approving

Switching Ready to Air on for a Track that needs review, or whose analysis has not finished, gives a warning in Track Detail, bulk edit and Admin.
Nothing is refused for a finding. *Require review* comes with r0185.

## Technical

- `library/services/media_review.py`: findings, state, decisions, list. `playback_checks.py`: the playback check.
- `GET /api/tracks/media-review/`, `GET|POST /api/tracks/<id>/review/`, `POST /api/tracks/<id>/playback-check/`,
  `GET /api/tracks/<id>/audio/?revision=`.
- One current row per Track by constraint; rows are added, never edited. The Track's row lock orders decisions and approvals.
- The list reads the database and the file status of the 25 Tracks shown and of accepted files (at most 5,000, 1.5 seconds; otherwise the page says that not all were compared). It
  reads no audio and starts nothing. 40,000 Tracks with 2,303 findings: 20 to 23 queries, 0.15 to 0.33 s per page on KOGR's test database.
- A FLAC checksum mismatch is stored in the waveform file, so it shows for one Track and is not in the list.
- Migration `0116_media_review` adds two tables. Processes of an older release ignore them; a held Track is not Ready to Air for them either.
