# R10-C phase 2: holds on air, and Cue Out of range-verified audio

Baseline r0184 `c9f6a536`. For operators: [MEDIA_REVIEW.md](../MEDIA_REVIEW.md), [CUE_OUT.md](../CUE_OUT.md), [RANGE_ANALYSIS.md](../RANGE_ANALYSIS.md).

## 1. How a hold is enforced

`library/services/media_holds.py` is the only place that decides whether a Track is held: its current `MediaReview` has the decision
`held`. A finding plays no part, and Ready to Air is not asked.

| Layer | Where | What for |
|---|---|---|
| **Binding** | `_claim_playback_occurrence`, one query in the claim's transaction, after the row lock and after a late Song Swap was adopted | no held file is opened |
| Advance notice | `media_holds.with_marks`, read inside the queue's own query (every 3 s), no query of its own | the walk passes over the row; preview, runway and Hour Refill are right |
| Selection | `without_held` in the Track pools, the hour builder, requests, urgent insert, refill install | a held Track is not planned |
| Refusal | views, `queue_replace` | the operator learns why |
| Approval | `Track.save`, the Track queryset (`update`, `bulk_update`, `update_or_create`) | no program makes a held Track ready again |

**Approval.** A write that may switch Ready to Air on locks exactly its own rows, in key order, and then reads their holds, in one transaction. Held
ones get every other value of the write and Ready to Air off. Decisions take the same row lock, so a release that commits first counts, and one that
comes later is not overwritten. Other Tracks are neither read nor locked; one that an r0184 process left held and ready stays so until it is
written, held again or released, and the claim refuses it meanwhile.

The position poll (every 250 ms) and the audio path ask nothing.

### The boundary

A deck occurrence is exempt from the moment the claim has looked for a hold and found none. The file is opened directly afterwards.

| Hold committed | Result |
|---|---|
| before the lookup in the claim | the file is not opened, the row stays unclaimed |
| after it | this occurrence plays to its end, also through seek, pause, resume, Voice Track fallback and first-audio retry |
| not yet committed during it | does not count and does not delay the claim |

The engine remembers the last 256 occurrences it opened, in memory. After a restart there are none: an interrupted held Track is not resumed.

### Passing over

The row is neither claimed nor played and gets no play event. A warning in Recent Events gives row, Track and reason. The existing
automatic-skip cause of Hour Refill gets the reason `media_hold`; there is no eighth cause and no schema change. Rows are passed over
in a loop with one reading of the holds for all of them. An hour in which everything is held ends like one with only missing files.

## 2. Audit of the paths

**T** tested, **R** tested on real decks.

| Path | Place | With a held Track | |
|---|---|---|---|
| Rotation, holiday picks, generated fill, live fill, refill candidates | `log_builder` pools | not chosen | T |
| Fixed rotation slot | `_walk_rotation_segment` | left out | T |
| Playlist, scheduled and Play Now | `_walk_playlist_segment` | left out; error if nothing else is in it | T |
| Schedule preview | `_PreviewObserver.on_held` | names it | T |
| Built and approved hours, next hour loaded early, DST repeat, carried and forced rows | walk and claim | passed over | R |
| Hour Refill: install, projection, closing block | `hour_refill_install`, `_projection`, `_proposal` | refused under its lock; counted as no program | T |
| Console and Remote DJ insert, *set next* | views | 409 with the reason | T, browser |
| Song Swap **to** it; swap in a draft | `queue_replace`; views | 409 with the reason | T |
| Song Swap **away from** it in *Coming Up* | `_held_preview`, `queue_replace` | allowed while unclaimed | R, browser |
| Song Swap or hold after the queue was read | claim | the committed Track decides | R |
| New song request, web catalog, scheduling of a request | `webrequests` | refused, left out | T |
| Dedication | `_restore_followup_for_intro` | the intro does not air without its song | T |
| Urgent category insert | `_insert_urgent_next_inner` | another Track, or none | R |
| Sound effects cart, from the page and from weather | `_fx_fire`; views | does not start; a running one is not cut off | T |
| Restart, interrupted Track | `_read_resume_hint` | not resumed | T |
| Restart, an earlier date's queue | `_prior_date_startup_continuation` | does not count as something to play | R |
| Seek, pause, resume, fallback, retry | claim | goes on | R |
| Recurring deliveries, imports, road report, announcements, Admin, bulk edit, any `Track` write | `Track.save`, queryset | audio and fields stored, Ready to Air stays off | T |
| Spoken, Active Messages, Weather/AMBER alerts | own authority | cannot be held; unchanged | existing tests |
| Voice Tracks | not Tracks | cannot be held | n/a |

Not covered by the approval rule: raw SQL, an upsert through `bulk_create` (used nowhere for Tracks) and `_base_manager`. The only such writers are `media_holds` itself and Spoken, whose Tracks cannot be held.
Reorder and adding to a playlist are allowed: they put nothing on air.

## 3. Cue Out of range-verified audio

The one restriction was that `playout_end.resolve` compared with a strict revision only. It now asks `waveform_cache.measured_audio_revision`.

| Consumer of the revision | Change |
|---|---|
| `playout_end.resolve`, read by `_create_deck` and by the restart | accepts `range:` if the marker names the same one |
| `cue_markers` approve, Lock All | an old lock without a revision can be approved again; it then names the present audio |
| Track Detail | the note "not used on air yet" is gone |
| `playout_end.after_seek` | unchanged. A FLAC with foreign bytes behind its audio is as exact after a seek as a plain one (tested) |
| `tag_edits`, after Track Detail wrote tags | new: carries such a waveform over only after a complete new inspection found the same audio in a verified range |
| `current_audio_revision` | strict as before; only tests use it now |
| Guarded publication, imports, duplicates, reconciliation, scheduler, Next Start | unchanged |

Every existing guard remains: the Admin setting, valid waveform for the present file, equal revision, marker rules, EOS fallback.
**Existing results count as soon as the new engine runs.** At WRJE these are the Tracks among the 1,514 recovered ones that have a Cue Out. Nothing is
analyzed again. That a range is verified does not say that the recording is complete.

## 4. Measurements

KOGR's test database, untouched r0184 beside this candidate, 40,000 Tracks and 2,300 held.

| | r0184 | now |
|---|---|---|
| Claim of a row for a deck | 5 queries, median 9.6 ms, p95 13.2 | 6 queries, median 10.5 ms, p95 13.1 |
| Plan an hour of 8 categories | 74 queries, median 1.07 s | 74 queries, median 1.36 s |
| Approve one Track | median 1.8 ms | median 4.9 ms |
| Save one ready Track | median 2.0 ms | median 2.6 ms |

From the start call to the open deck behind held rows: 0 rows 22 to 30 ms, 1 row 32 to 36 ms, 20 rows 31 to 50 ms, 100 rows 32 to 48 ms
(medians; the higher figure when the holds are newer than the queue in memory). An earlier version of this
candidate read each row by itself and needed 1.15 s for 100 rows; that is why one reading now serves the whole walk.

After the review corrections: claim 6 queries, median 10.5 ms, p95 12.6; plan an hour 71 queries, median 1.18 s; approve one Track 3.3 ms,
1,000 Tracks in one write 58 ms. Saving changed tags of a 4-minute song takes 0.32 s (FLAC) or 0.40 s (MP3) with the proof of
[CUE_MARKERS.md](../CUE_MARKERS.md), 15 ms without it.

## 5. Release contract, derived

| | |
|---|---|
| Gunicorn, audio engine | restart |
| Active Message worker, Manual Aircheck recorder | **no restart**: they create Tracks with Ready to Air off, load no other media and read no Cue Out |
| Migration, dependencies, static files, systemd, protected runtime (generation 16) | none, unchanged |
| Analyzer watcher and timer | unchanged. As before, stop them and confirm that `isadoraair-analyze.service` is inactive during the update |

The trusted planner accepted a rehearsal manifest with exactly this content from r0184, without manual blockers.

**Mixed versions.** Until the engine is restarted it enforces nothing new. Scheduled programs start anew and use the new code at once. An
older process could still switch Ready to Air on; the new engine refuses the file all the same, and the panel says so.

## 6. Production qualification

At each station after the restart, with one unimportant music Track:

1. Engine and Gunicorn run the release; no failed service; playout continues.
2. Hold a Track that stands in an approved hour at least two songs ahead. The row stays; when its turn comes the next item plays, and Recent Events says
   *Skipped log item*. The play history has no entry for it.
3. Try to insert it and to swap to it: the reason is shown.
4. Hold a Track **while it plays**: it plays to its end.
5. Release both, with Ready to Air on; insert one: it plays, without a restart.
6. With Cue Out playout enabled, play one range-verified Track with a Cue Out and a silent end: the deck is free at the Cue Out (`cue_out` in the engine log).
   Another without a Cue Out plays to its end.

Hour Refill, startup with a held Track and long runs of held rows need no staging; they are covered by the tests.

## 7. Recovery

- **Only the Cue Outs:** Django Admin > Analysis Configuration > Cue Out playout > Disabled. Counts from the next Track; it ends all Cue Outs.
- **One Track:** clear its Cue Out, or lock it to the end.
- **One hold:** release it.
- **A fault in the release itself:** ordinarily corrected by a following numbered release through the Update Center, which only goes forward. Do
  not check out an older release by hand and do not reverse migrations.

## 8. Limits

- A held row in an approved hour leaves a gap. Hour Refill fills it only if its *automatic skip* cause is on and the shortage is large enough; otherwise live fill does.
- An hour whose build picked up a Track before it was held keeps the row. Song Swap can replace it until the item before it starts; then it is passed over.
- Holds are found for carts by the exact path. A copy of the file under another path is another file.
- A cart in *stop* mode sends no reason to the page when it is refused; the engine reports it in Recent Events.
- Planning an hour takes longer in a very large library (section 4). It runs outside the audio path.
- MP3s play to their end after a seek or resume, as before.
- *Require review* is not included ([README.md](README.md), section 15).
- WRJE was not accessed.
