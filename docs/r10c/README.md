# R10-C: media review, holds and admission — accepted design

Baseline r0183 `c8eda757`. Second version, after the policy refinement *operator-led media remediation*. It is accepted, and sections 14 and 15 record the decisions. Every path into the Library and to air: [INVENTORY.md](INVENTORY.md).

## 1. Principles

1. **A finding is not a playback failure.** Files that the strict checks refuse have aired at WRJE without a known playback problem.
2. **For existing media, only an operator's decision has an effect.** No finding holds a Track, withdraws Ready to Air, or replaces, unloads or interrupts anything.
3. **Finding and decision are separate.** Neither ever rewrites the other.
4. **One review workflow,** shared by Reconciliation and Track Detail. It is the operator side of FLAC-I/J and 3.11.
5. A file that really cannot be played is handled as today: the engine skips or recovers, and records a playback incident.

**Changed from the first version**

| First version | Now |
|---|---|
| automatic `quarantine` and `review` results for new media | findings lead to *Needs review*; the operator decides |
| damage and missing audio could not be overridden | acceptable after audition; only media that cannot be played is excluded |
| `sync_track_file` withdraws approval of damaged audio | it never withdraws; see section 8 |
| new capability for overrides | existing `library.manage_tracks` |
| enforcement first, remediation later | review first, then holds on air, then repair, then deliveries |

## 2. Three independent things

| | Where | Written by |
|---|---|---|
| **Technical finding** | analysis job, integrity check, FLAC verification, playback incident; all exist | analyzer, inspector, engine |
| **Administrative disposition** | new `MediaReview` | operators only |
| **Approval to air** | `Track.ready2air`, as today | operators, and trusted deliveries as today |

### Administrative states

| State | Meaning | Stored |
|---|---|---|
| **Needs review** | an adverse finding about the present file, and no valid decision | **no: derived.** WRJE's list exists without writing 2,303 rows |
| **Accepted as-is** | an operator found it fit for use | yes |
| **Held: needs repair or replacement** | an operator does not want it on air | yes |
| **Resolved** | an operator released a hold, after repair, replacement or a new judgement | yes |

Nothing to review means no state. An unreviewed Track whose file later passes simply leaves the list.

**Adverse findings:** strict refusal, incomplete or damaged, incomplete last frame, unproven, FLAC checksum or length mismatch, confirmed playback incident. **Not adverse:**
range-verified and complete, `no_loss_found`, checksum absent or not performed. A time limit or a killed program is shown as "could not be checked", with *Check again*; it says nothing about the file.

## 3. The record

`MediaReview`, additive, append-only, at most one *current* row per Track. A hold is a current row with the decision `held`: separate from any category, as accepted.
No database constraint on Track, for the reason given at `TrackAnalysisJob`.

- decision, reviewer, time, optional reason; for a hold, "repair" or "replace";
- a copy of the findings as they were (codes, completeness, method, inspector version), so a later check cannot rewrite what was accepted;
- the media revision (below); whether the Track was Ready to Air.

Category, path, tags, cue points and analysis history are not touched.

### Which revision was accepted

A refused file usually has no decoded-audio identity, so that alone cannot be used. A decision stores the file witness, the SHA-256 of the whole file, and the audio revision if there is one.

| Now | Decision |
|---|---|
| same complete witness (path, inode, size, modification **and change** time) | valid |
| moved by the station, same SHA-256 (read once after the move) | valid |
| file differs, but the audio revision is equal and known on both sides (a tag edit of a readable file) | valid |
| file differs, same SHA-256 (restored from backup) | valid |
| anything else, also a tag edit of an *unreadable* file | **stale** |

**Stale acceptance:** the Track returns to *Needs review* if the new file has an adverse finding. Ready to Air does not change. **A hold does not become stale:** it was a decision
against airing, so it stays until an operator releases it; the page says that the file has changed and offers a check.

The accept request carries the revision that the page showed, and the audition is served for that revision only. If the file changed between listening and accepting, it is refused.

**Wording.** Accepting shows "Accepted for use by … on …" beside the unchanged finding, for example "Damaged or cut short". It never becomes "verified", "complete" or "OK", and never changes
completeness, method, waveform trust or cue-point approval. An accepted file that cannot be analyzed still has no waveform and no calculated cue points.

## 4. The review workflow

One service (`media_review`), one JSON API, one page component, used in two places:

- **Reconciliation, new section "Media review".** It reads the database, not the scan report, so it is current without a scan and needs none.
- **Track Detail:** the same block for one Track, where *Media integrity* is today.

| Function | Built from | New |
|---|---|---|
| List of suspect media | failed jobs and integrity checks | query, paging |
| Filter | finding, state, category, Ready to Air, format, playback incident, not checked yet | |
| Sort | **next on air**, play count, last played, date of finding | |
| Browser audition | the existing audio endpoint and Track Detail's player | revision check; buttons "Start" and "Last 20 seconds" |
| Playback check | `media_gst_probe`, as used for incidents | on request, in the background worker |
| Check again | `check-integrity`, `reanalyze` | none |
| Accept as-is, Hold, Release | | yes; audited like other Reconciliation actions |
| Repair, replace | `media_repair`, guarded replacement | release 3 |

Sorting by *next on air* and play count puts the files that matter first; with 2,303 candidates a complete review is not the goal. After a decision the next file opens. There
is no bulk acceptance: each one states that somebody listened.

**What the two playback tests mean.** The browser uses its own decoder and cannot play every format here (AIFF, ALAC and some MP2). The playback check uses the elements of the on-air
decks, without sound. Together they show practical playability. GStreamer also played 17 of 17 files tried in the R10-A investigation, damaged ones included, so a pass is no proof of a complete recording. The page says so.

**Findings in FLACs that decode** (checksum, length) are kept only in the waveform files. Failed and refused files are in the database already. The Reconciliation scan can collect the
others from the existing waveform files; it reads small JSON files and decodes nothing.

**Permission:** `library.manage_tracks`, which already allows deleting, approving and relinking. Contributors see the state of their own uploads.

## 5. What a hold does

- Ready to Air is switched off when an operator holds a Track, stated in the dialog. That alone keeps it out of rotation, live fill, refill and requests, also in processes of an older release.
- *Release* offers to switch it on again, preselected as it was before. It is the operator's click, never automatic.
- **From release 2 on,** the engine checks the hold when it opens a *fresh* occurrence, so approved hours, playlists, fixed slots, inserts and DST copies are covered; console insert, draft swap and playlists refuse
  with the reason; a cart whose file belongs to a held Track does not fire.
- **Until then** the dialog says: "Hours that are already built may still play this Track", and lists them, with Song Swap.
  For a recurring program it adds: "The next delivery makes it ready again", because the publisher learns about holds only in release 2.
- **A deck that has claimed or is playing the Track is left alone.** Seek, un-pause, retry and restart of that occurrence continue.
- A held row is skipped like a missing file, and the next one starts. Hour Refill gets the new reason code.
- If the lookup itself fails, the hold does not refuse the row; the claim that follows needs the same database and decides.

Places: `_deck_open_authority`, `_committed_track_for_claim` (a late Song Swap), `register_track_write_guard` (nothing switches Ready to Air on under a hold). The queue preview uses
a set of held ids read at each queue reload, no query per row. Tracks of Spoken, Active Messages and Weather/AMBER keep their own authority and recall and are not held here.

## 6. New imports

Analysis and inspection run as today. Then:

| Result | Presented as | Operator may |
|---|---|---|
| no adverse finding (also range-verified, with its limit named) | as today | approve |
| adverse finding, playable | Needs review | audition, then **accept and approve**, or hold for repair or replacement |
| could not be checked | "could not be checked" | check again; after a clean playback check, accept and approve |
| **missing, empty, no audio, or refused by the playback check** | "cannot be played" | replace or delete; **not approve** |

- Accepting does not approve by itself; the dialog offers both, as two visible choices.
- The rule applies to the *step* from not ready to ready, wherever it is made: Track Detail, Admin, bulk edit. A Track that is already ready is never asked, so there is no cut-off date and no effect on the existing Library.
  Bulk approval leaves out Tracks that need review and names them.
- "Refused by the playback check" needs a clear media error twice. A timeout or a fault of the host is not a refusal.
- In *Report only* the same dialog warns, in every one of these cases, and lets the approval through, as today.

## 7. Existing Library

- No finding changes a Track. WRJE's 2,303 unsuccessful jobs stay as they are and appear as *Needs review*, or *not checked yet* where no inspection exists.
- Opening or filtering the list starts no analysis, inspection or decode. Only a button for one Track does.
- No bulk hold, withdrawal, reanalysis or replacement is offered.
- A file replaced on disk is noticed through its witness when the Track is shown; it makes an acceptance stale and nothing else.

## 8. Recurring deliveries

**Built in r0187, and simpler:** [DELIVERY_ADMISSION.md](../DELIVERY_ADMISSION.md) says what applies; what follows is the earlier design. One setting replaced
two, a second finding is preceded by a fresh download, there is no *publish anyway*, and age limits were deferred.

The previous design stays, as **configurable** policy, except where it touched live audio.

- Guarded publication refuses audio that fails strict validation and keeps the last good Track, as today.
- The refused file is kept privately for a limited time and appears in the same review section. The operator can audition it and *publish anyway* or discard it.
- Wrong FLAC checksum with a clean decode: publish with a warning, as today; can be set to refuse.
- Range-verified syndicated deliveries: a switch, off.
- **A held Track:** the new audio is published, the Track stays held and not ready, and the event says so. Otherwise the publisher, which switches Ready to Air on, would collide with the write guard. This belongs to release 2.
- **`sync_track_file`** replaces the file before it is checked. Changed order: analyze first, and switch Ready to Air on only after success. After a failure the earlier value stays, the Track appears in review, and the command fails as today. Nothing is withdrawn.
- **Age limit per category,** blank by default: an item older than that is skipped. Proposed values: temperature 1 h, hourly news 2 h, observations 4 h, forecast and road report 6 h, daily and weekly shows by the
  operator. Alerts and urgent messages keep their own expiry. It needs a recorded publication time, which does not exist today.

## 9. Repair and replacement

| Step | Lossless repair (FLAC) | Replacement by an operator |
|---|---|---|
| Offered for | files `media_repair` can prove | any Track in review or held |
| Prepare | `media_repair.stage`, as a background job | upload into private staging |
| Verify | its own proofs, decoded audio identical | the same inspection as an import, and audition |
| Decide | operator sees what changes and applies | the same |
| Apply | journal, last-good copy, fence and recovery of guarded publication | the same |
| Afterwards | metadata and cue points kept, identity proven equal; new analysis | metadata kept; cue points of other audio superseded by the existing rule; new analysis |
| Hold | release offered | release offered |

- `media_publication.publish` cannot be called as it is: it refreshes title and artist from tags and switches Ready to Air on. Its journal and recovery are to be reused with an "audio only" registration. This is the largest piece of work here.
- The original is kept privately for at least 90 days, then until an operator deletes it (section 14).
- First version: same file format, so that the path does not change.
- **Not included:** dropping an incomplete MP3 frame, or any other lossy salvage.

## 10. Cue Out of range-verified audio

Unchanged. For all 18 range-verified fixtures, GStreamer's samples and the buffer in which the Cue Out rule fires equal those of the intact file (`scripts/test_r10c_timeline.py`); R10-B showed equal samples for 12 rebuilt files.
An unlocked Cue Out counts if its `range:<digest>` equals the present revision of the file. The file witness, inspector version, limits after a seek, EOS fallback, manual locks, Next Start and accounting stay as they are. Accepting a file as-is does **not** make a Cue Out usable: that needs
range verification. Still to do in the implementation: one range file on the real two-deck pipeline.

## 11. Configuration

Django Admin, "Media Review and Admission", audited, read when a decision is made, no restart:

| Setting | Choices | Default, new and upgraded |
|---|---|---|
| Approving new media with adverse findings | **Report only** (warn) / Require review | Report only |
| Recurring: FLAC with a wrong checksum | Publish with warning / Refuse | Publish with warning |
| Recurring: range-verified syndicated audio | Off / On | Off |
| Keep refused deliveries | days, MB | 14 days, 2,000 MB |
| Category: do not air when older than | hours | blank |

Each setting appears in the release that uses it. **There is no setting that holds existing media because of a finding.** An operator's hold works in every mode, because it is a decision and not a policy.

## 12. Releases

| Release | Content | Migration | Restarts |
|---|---|---|---|
| **r0184 Review** | `MediaReview`, the review section and Track Detail block, audition, playback check, accept, hold, release, approval warning | additive | Gunicorn |
| **r0185 Holds on air** | engine check, write guard, refusals at insert, swap, playlist and cart; publisher and `sync_track_file` respect a hold; **Cue Out of range-verified audio**. *Require review* was not ordered and is carried forward ([what was built](HOLDS_AND_RANGE_CUE_OUT.md)) | none | Gunicorn, **engine** |
| **r0186 Repair** | staged lossless repair and operator replacement (FLAC-I/J) | additive | Gunicorn; engine if the deck-open fence changes; others as derived |
| **r0187 Deliveries** | kept refusals, checksum and range settings, order in `sync_track_file`, age limits | additive | Gunicorn, **engine**, Active Message worker; recorder |
| **R10-D** | end-to-end qualification of the real producers | none | none |

- r0184 is useful alone: WRJE's operator can work through suspect media, and a hold already prevents future selection.
- r0186 and r0187 are independent and can be exchanged.
- **Mixed versions and rollback:** a held Track also has Ready to Air off, so an older release leaves it out of selection. Older processes ignore the new table.
- No change expected to the protected updater, systemd units or dependencies. The analyzer is started anew for each run and needs no restart. The actual plan is derived for each release.
- **Legacy retirement** still needs: no category on Legacy, and R10-D passed.

## 13. Tests and qualification

- No finding, in any combination, changes `ready2air`, a log row, a file or a running deck. This is the central test.
- The 83 generated fixtures through findings, list, acceptance and wording; an acceptance never alters a finding.
- Revision table of section 3, row by row, with a file changed between audition and acceptance.
- Opening the list with 30,000 Tracks and 2,500 findings: bounded queries, no decoder started.
- r0185: a held Track never opens on any path of the inventory, the next row does, the current deck plays on; late Swap, rollover, restart; a whole hour of held rows; delivery to a held Track.
- Stations: at KOGR a generated file through the whole cycle, off air. At WRJE the operator reviews a few files from the top of the list; nothing else changes.

## 14. Accepted policy decisions

| | Decision | Release |
|---|---|---|
| 1 | A hold switches Ready to Air off. Release offers to switch it on again, as the operator's visible choice | r0184 |
| 2 | Existing `library.manage_tracks`, with the Contributor rules as they are, audited | r0184 |
| 3 | With *Require review* on, bulk approval leaves out and names media that needs individual review | r0186 |
| 4 | **Changed from the proposal.** *Report only* warns about an unfinished analysis. With *Require review* on, an ordinary new import must finish its analysis before approval; an operator's request goes ahead in the queue instead of around the review. Validated urgent and recurring publication is not affected. **Changed again for r0186:** an unfinished analysis only warns, so that urgent material is not held up | r0184 warning; r0186 |
| 5 | Replaced originals are kept at least 90 days. After that an operator may delete them; **nothing is deleted automatically** at an age or size limit. Storage used, free-space safeguards and the retention date are shown | r0186 |
| 6 | Repair and replacement come before the wider delivery changes | r0186, r0187 |
| 7 | The age limits are recommendations. Category defaults stay blank; alerts and urgent messages keep their own expiry | r0187 |

## 15. Roadmap: FLAC-I/J, FLAC-G and 3.11

r0184 is described in [MEDIA_REVIEW.md](../MEDIA_REVIEW.md).

| Requirement | State |
|---|---|
| Review list with filter, sort and paging; audition; accept, hold, release; history (FLAC-I workflow, FLAC-J diagnostics) | **r0184** |
| Inspect again; on-air playback check on request (FLAC-E: no mandatory decode per import) | **r0184** |
| Approval warning for unreviewed or unanalyzed media | **r0184** |
| Hold respected by engine, inserts, playlists, carts and deliveries; Cue Out of range-verified audio on air | **r0185** |
| *Require review* for new imports, with decisions 3 and 4 of section 14 | **r0186** ([MEDIA_REVIEW.md](../MEDIA_REVIEW.md)) |
| Preview, approve and apply lossless repair; replace; private originals with accounting | **r0186** ([MEDIA_REPAIR.md](../MEDIA_REPAIR.md)) |
| **Persistent import batches** in the browser: per file Imported, with repair, with warnings, Needs review, Failed; retry and discard; still there after leaving the page (FLAC-I) | a release of its own, after r0186: scope in [REPAIR_AND_REPLACEMENT.md](REPAIR_AND_REPLACEMENT.md) |
| **Optional automatic verified repair** of foreign ID3 in FLAC, Lyrics3, artwork (FLAC-I) | **after r0186** has run with operator approval at both stations; opt-in, off by default, same proofs and journal |
| **FLAC-G:** refresh waveform without changing any of the eight markers, approval or Ready to Air; one Track, then a selection | **after r0186, before legacy retirement**, as its own release. It uses the existing analysis job, not a second queue. An r0186 repair needs the same "analysis without cue points" step, so that is built there first |
| **Bounded, resumable integrity census,** opt-in, results tied to the file witness (FLAC-J) | **after r0187**, as its own release: it adds checks to the store and list of r0184. Needs its own limits for WRJE's hard disk |
| Waveform trust and evidence in the reconciliation scan (FLAC-J) | with FLAC-G, which is the action for it |
| **FLAC checksum and length mismatches in the review list** (FLAC-J). r0184 shows them on the Track only | with that same scan step: it reads the existing waveform files, decodes nothing, and stores the answer for the list |
| Refused deliveries kept and reviewable; critical alert for failed publication (FLAC-I/J, 2.7) | **r0187** ([DELIVERY_ADMISSION.md](../DELIVERY_ADMISSION.md)) |
| End-to-end qualification (R10-D) | **r0187** ([DELIVERIES_AND_QUALIFICATION.md](DELIVERIES_AND_QUALIFICATION.md)) |
| Age limits per category | deferred, Bucket 3 |
| Protected *Quarantine* category (FLAC-I, R10-C text) | **replaced** by the separate hold record, as accepted |
| Metadata synchronization and lifecycle policy (3.11) | not part of R10-C; for tags in Bulk Edit see [BULK_TAGS.md](BULK_TAGS.md) |

## 16. Limits

- WRJE was not accessed; its figures come from the workorders. That its files played without problems is the operator's observation.
- Section 15 follows roadmap UPDATED158.
- The cost of the deck-open lookup and of the list was not measured.
- Inventory rows without **T** were read, not run.
- Damage that decodes without an error (a click, a wrong recording) is found only by listening.
