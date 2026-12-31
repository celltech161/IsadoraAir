# Cue markers: authority, protection and waveform-cache trust (r0123, simplified in r0124)

Roadmap 1.21. A Track's eight cue markers -- Cue In, Cue Out, Next Start, Intro, Outro,
Hook In, Hook Out and Segue -- are changed in one place, `library/services/cue_markers.py`.
This document is the operating contract; the module docstrings carry the detail.

## Persistent state (migration `library.0099`)

| Column | Meaning |
|---|---|
| `cue_marker_state` (JSON, `db_default {}`) | Per marker: `protection` (`locked`/`unlocked`), `source` (`operator`, `analysis`, `generated`, `unknown`), who and when it was set, approved or unlocked, and `copied_from_track` for copied values. |
| `cue_marker_revision` (bigint, `db_default 0`) | Incremented by every committed change of a marker value or its protection. The optimistic-concurrency token. |
| `analysis_requested_at` (nullable, indexed) | An analysis request, separate from any marker value. |

The migration only adds the three columns: it has no data step, writes no provenance, and
leaves Ready-to-Air unchanged. The two NOT NULL columns have database defaults, so r0122
processes that are still running during an update can insert Tracks. The Update Center probe
therefore classifies those two `AddField` operations as **manual**.

## Protection

| State of the marker | Protection | Analysis may replace it? |
|---|---|---|
| state entry `locked` (operator set or approved it) | protected | no; an operator-requested recalculation may, with an explicit confirmed override |
| state entry `unlocked` (analysis/generator wrote it, or operator unlocked it) | unprotected | yes |
| **no entry, value present** (every marker that existed before r0123: provenance unknown) | **protected (`legacy`)** | no; treated exactly like `locked` |
| value is NULL | `unset` | yes (nothing to destroy) |
| Cue In = 0 on a Track never analyzed (`waveform_path` empty) | `unset` | yes (the column default, not a decision) |
| state entry `review` (Package B: approved for audio that has since been replaced) | protected | no; but it is **not** an approval of the current audio |
| Cue Out: entry `locked`, value NULL | protected: "plays to the end of the file" | no |

Nothing infers authorship.

An **automatic Cue Out** (unlocked, written by analysis) has rules of its own: a finding of "no silent ending" clears it, it
gives way to later markers, and it never carries over to new audio. See [CUE_OUT.md](CUE_OUT.md).

### Approvals and audio revisions (Package B)

* Every entry records `audio_revision`: the decoded-audio revision (see *Audio identity*
  below) of the file it was set or approved for, taken from a trusted waveform cache. When no
  trusted cache exists it is `null` ("unknown"), and unknown never matches anything.
* New media supersedes protection. A writer that has just published new audio at a Track calls
  the authority with `media_replaced=True` and the new audio revision when it knows it
  (`sync_track_file`, road-conditions synthesis, announcement/dedication rendering and analysis
  all compute it; the speech-splice marker reset and `prep_mitd_show` run before identity is
  known, and pass none).
  * A marker it supplies gets the new value, unlocked.
  * A marker it doesn't supply keeps its value. A `locked` one becomes `review`.
  * Any operator approval involved is retired durably into the marker's `previous_approval`:
    value, approver, approval time, the audio revision it was given for, and the retirement
    time and reason. It is never carried over as an approval of the new audio.
  * Only an approval recorded for exactly the new audio revision stays locked, for example
    when the "new" media is the same decoded sound after a tag-only change.
  * A replaced historical value is kept as `replaced_historical_value`.
  * Each carried value is stamped `audio_changed_at`.
  * Ready-to-Air is never touched. The event is still audited, but the durable record is the
    state, not the SystemEvent.
* An operator edit, approval or unlock of a marker resolves its review. Approval history is
  **append-only** (r0123 A1): each marker entry's `approval_history` lists every retired
  approval, oldest first. `previous_approval` is only that list's last record, kept for
  readers, and is always rewritten together with it so the two cannot disagree.
  * An entry written before the list existed holds a single `previous_approval`. It is read as a
    one-record history and becomes the first record on its next transition.
  * Retirement reasons: `replaced_by_operator` (a locked value replaced), `unlocked`,
    `reapproved` (an approval for other or unverified audio replaced by a new approval),
    `new_media`, `recalculated` (an operator-confirmed override) and `unverified_copy`.
  * Each record is flat (it never contains another record), and `overridden_from` holds the
    replaced entry without its history.
  * Records are appended inside the authority's row-locked transaction. A conflict, refusal or
    invalid edit appends nothing, and a review approval (already retired) is never retired
    twice. Unknown audio stays `null`.
  * Replacing a historical value records `replaced_historical_value`.
* `cue_markers.review(row, current_audio_revision)` reports, per marker: the protection, the
  status of its approval (`current`, `other`, `previous` or `unknown` audio) and any retired
  approval. This is for Package C's screens, and `/api/waveform/<id>/` returns it as
  `cue_marker_review`.
* Equivalent media (`fix_unknown_artists`' WAV/AIF→FLAC re-creation) is proven only by equal
  decoded-audio identities of both files, never by path or Track id:
  * proven equal: values carry over with their protection and provenance, marked
    `equivalence.verified`;
  * proven different: the copy is refused;
  * either identity unavailable: values carry over as `legacy`, with any approval only as
    `previous_approval`.
* Rows from before Package B have no `audio_revision` in any entry. Their approvals are
  "unknown audio": still protected, but on media replacement they go to `review`, because the
  absence of a hash is not proof that they apply to new audio.

## Operations

* `operator_edit(track_id, expected_revision=, user=, values=, approve=, unlock=)`: sets
  markers and locks them, approves unchanged markers (locks them without editing), or unlocks
  them. Any revision other than the current one is refused with a conflict.
* `apply_calculation(track_id, values, basis_revision=, ...)`: a calculation that started from
  a stale revision is discarded and audited. Protected markers are preserved and reported, and
  every result is validated.
* Every operation runs in one transaction with `SELECT ... FOR UPDATE` on the Track row,
  validates the **final** marker set (finite, nonnegative, within duration, ordering), commits
  value, state and revision together, and emits its audit event only after commit
  (`transaction.on_commit`). It returns a structured `Result`: `changed`, `preserved`,
  `superseded`, `overridden`, `skipped`, `conflict`, `error`.

The model enforces the authority:

* An existing Track's `save()` never writes marker columns. If an instance's markers changed,
  the save is refused, so a stale instance cannot overwrite newer markers.
* `TrackQuerySet.update`/`bulk_update` refuse marker columns.
* A new Track may be created with marker values; with no state they count as `legacy`.
* Track Admin shows the markers and their state read-only.

The spoken projection keeps its own exact-grant authority over Cue In, Cue Out and Next Start
of a projected Track. The spoken guard refuses every other writer, this authority included,
and that refusal comes back as a structured error.

## Track Detail protocol

* The page sends `cue_marker_revision` and only the markers whose values the operator changed.
* A save that changes no markers does not touch marker state or revision.
* A marker change without a revision, or with a stale one, gets 409 before any other field
  is written. The page keeps the operator's input and says to reload.
* A successful response returns the new revision and values, and the page adopts them.

There is no lock/approve/unlock control yet (Package C). An operator edit locks the marker it
changes.

## Analysis queue, Reset and Repick

* The queue is `analysis_requested_at IS NOT NULL OR next_start_seconds IS NULL`. Reanalyze All
  Tracks (Categories page) sets `analysis_requested_at` and no longer nulls Next Start. Nothing destructive is queued.
  Protected markers survive the resulting analysis.
* A detector that finds nothing writes nothing: failed detection never nulls a marker.
  The exception is an automatic Cue Out, which a completed measurement may clear ([CUE_OUT.md](CUE_OUT.md)).
* Repick (Track and Category) recalculates only from a **trusted** waveform cache. Otherwise
  it abstains, changes nothing, never writes the cache, and reports the Track as skipped with
  a reason. A Category repick handles each Track independently and returns `repicked`,
  `unchanged`, `skipped`, `skipped_by_reason` and `preserved_by_marker`.
* Package B makes Repick usable again. A trusted cache comes from analysis or from Refresh
  Waveform Only, so no full reanalysis is needed. Verification is bounded: one cache read and
  one `stat` per Track, and no decoding on the request thread (see *Trust re-verification*).
  The calculation goes through the authority against the Track's *current* marker revision.
  It records the cache's audio revision and preserves protected markers.

## Audio identity (`library/services/audio_identity.py`, Package B)

An audio revision is the SHA-256 of a file's **decoded** audio in one canonical form
(`ALGORITHM = isadoraair-audio/v1:pcm_s32le:2ch:native-rate:sha256`):

* **Stream:** the first audio stream (`-map 0:a:0`). Cover art, video, subtitles and data are
  ignored.
* **Sample rate:** the stream's own rate (`ffprobe`), with no resampling. A stream that
  changes rate mid-file is resampled to its first rate, deterministically.
* **Channels:** 2, interleaved L/R. A mono source is upmixed and a multichannel source is
  downmixed by ffmpeg's default rematrix. These are deterministic, but a mono file and a
  dual-mono stereo file are not guaranteed to share an identity.
* **Sample format:** signed 32-bit little-endian. 16- and 24-bit audio is carried losslessly;
  float and lossy decoders are converted deterministically.
* **Hash input:** `b"isadoraair-audio/v1\n<rate>\n2\ns32le\n"` followed by the PCM. The
  cache records the digest, rate, frame count and (for information only) the ffmpeg version.
* **Strict decoding:** a missing audio stream, any ffmpeg error message (`-xerror`), a
  non-zero exit, zero frames or a timeout gives *no* identity, never a partial one.
* **What it ignores and catches:** tag and container changes keep the identity (FLAC and MP3
  are tested), and so does a lossless WAV→FLAC conversion. A changed signal changes it, even
  at the same size and path.
* **Never used as identity:** file names, sizes, times and Track ids.
* **ffmpeg upgrades:** an upgrade that alters a decoder's output changes identities. Caches
  then fail closed until the Track is reanalyzed.

Cost:

* **Memory:** the PCM is streamed through the hash in 1 MiB chunks, so memory stays bounded at
  any length.
* **CPU:** about 0.25 s per 4-minute song and about 4 s per hour of programme on the
  development host.
* **Analysis overhead:** the identity is one extra C-speed decode next to the analyzer's
  existing mono and stereo decodes, under 10% of analysis time. It can't share their PCM:
  they run at the configurable analysis rate in 16-bit, and changing them would change
  production cue detection.
* **Storage:** about 300 bytes per cache.
* **Deployment:** none. No rehash or regeneration runs at deployment.

## Waveform cache (`library/services/waveform_cache.py`)

Version 2 adds the following to the legacy fields, which are kept for existing readers
(`samples_left/right`, `envelope_times/db`, `analysis_duration`, `cue_in_seconds`,
`next_start`):

* `schema`, `schema_version` (2) and `track_id`;
* `audio_identity` (or `null` when it couldn't be established);
* `source`, the witness of the file the identity came from: path, device, inode, size,
  `mtime_ns` and `ctime_ns`;
* `analysis`: rate, points and the window that was used (see [ANALYSIS_WINDOWS.md](ANALYSIS_WINDOWS.md));
* `generation`: writer and decode start in nanoseconds;
* `markers` and `marker_revision`: the Track's markers *at promotion*.

`validate(track)` returns one of these verdicts:

* `missing`, `unreadable` or `malformed`: wrong structure, non-finite numbers, unequal stereo
  arrays, envelope range, length or order errors, invalid source, analysis or generation
  metadata, a malformed identity, or truncation.
* `incomplete`: a v2 cache with empty stereo arrays, because the analyzer's best-effort stereo
  decode failed. It is stored so the display and envelope behave as before, but it is never
  trusted.
* `unsupported`: a schema or version this code doesn't know.
* `wrong_track`.
* `inconsistent`: one of:
  * the analysed duration disagrees with the Track's duration;
  * the identity's frame count disagrees with the envelope;
  * the marker snapshot claims a newer revision than the database, or different values at the
    same revision.
* `legacy`: unversioned. Displayable, never trusted.
* `unverified_audio`: v2, but either no identity, an unsupported identity algorithm, a
  different file path, or a file changed since (source witness differs).
* `trusted_stale_markers`: the waveform belongs to the current audio, but its marker
  snapshot predates the Track's markers. It is still trusted for Repick, which reads only the
  envelope.
* `trusted`.

Short clips are valid. **Trust re-verification** costs one `stat`: the identity was computed
from the file the witness describes. The kernel-maintained `ctime` changes on every write,
rename, tag edit or metadata change, and no ordinary tool can set it back. Any difference
makes the cache `unverified_audio` until a decode re-establishes the identity: Reanalyze Track
or automatic analysis. A recategorization moves the file, so it also needs a reanalysis before
the next Repick. That's a deliberate, fail-closed cost.

Readers: `/api/waveform/<id>/` serves any readable cache for display, as before. Its marker
fields (`cue_in_seconds`, `next_start`, `markers`, `marker_revision`) are always the
database's current values; an old snapshot never reaches a client as authoritative. It adds
`trust` (`status`, `trusted`, `markers_current`, `audio_revision`) and `cue_marker_review`,
and leaves out the source witness. `check_waveform_integrity` reads v2 caches unchanged, and
its incident checks and short-clip exclusions are kept.

## Editing tags in Track Detail

Writing tags makes another file of it, so the witness in the cache no longer fits, although the audio is the same.
`library.services.tag_edits` therefore proves it, directly after the write and before Save answers:

1. Only if the waveform was verified for the file as it was right before the write. Otherwise nothing is claimed.
2. The file is decoded once more as it is now, in at most 6 s, and its audio identity compared with the one in the cache. For
   audio that is only verified inside its file, the whole inspection is repeated and must find the same audio.
3. If they are equal, the same cache is written again with the new witness, through `promote`. Waveform, cue points,
   marker revision, locks, approvals and an acceptance stay; nothing is measured or calculated.
4. In every other case (other audio, a change meanwhile, time limit, more than an hour long, cache busy or replaced by a
   newer analysis) a background reanalysis is requested, unless one already waits. Until it is done the page says *Analyzing*,
   the waveform is not verified, and an automatic Cue Out is not used on air. Locked and historical cue points are kept.

Equal tags write nothing and so ask for nothing, nor do changes of scheduling or cue points. Tags changed by other means
(another program, recurring deliveries) are not covered: there the analysis decides, as before.

## Writing caches: one writer, one lock order

Every replacement or removal of a cache file goes through `waveform_cache`:

* `promote(track_id, payload, dir, expected_source=…)`: used by analysis (every
  `analyze_one_track` path, including Reanalyze Track) and after a tag edit with proven equal audio.
* `install_file`: weather publication and Active Messages playout, which analyze into a
  private scratch directory first.
* `restore_file` and `remove`: the announcement renderer's rotation-asset rollback, plus
  Track deletion (the Library view and `remove_track_file`), now done after the row is
  deleted.

Each operation:

1. Takes the per-Track lock: `flock` on `<WAVEFORMS_DIR>/.locks/<id>.lock`. There is one
   location per station, whatever directory is being written, so a publisher's private scratch
   analysis and the real cache serialize too. The lock works across processes and is released
   automatically when its holder dies. Lock files are opened read-only, so one created by
   another service user still works. The wait is bounded at 15 s, then the operation fails with
   `WaveformBusy`; it never waits indefinitely. `.locks` is the one non-cache entry in the
   waveform directory.
2. Re-checks that the Track exists and, for `promote`, that the decoded file is still exactly
   the one decoded (`source_changed`). Whether that file is still the *Track's* file is the
   validator's question: a cache of another path is never trusted. It refuses to replace a
   cache whose decode started later (`superseded`), so a stale analyzer never overwrites newer
   data. It embeds the Track's markers as they stand now.
3. Stages a temporary file in the destination directory (`O_EXCL`, `fsync`), re-reads and
   validates it, and hard-links the current cache as `.<id>.json.prev`, the same-filesystem
   rollback copy.
4. Renames the staged file over the cache and `fsync`s the directory.
5. Drops the rollback copy, unless the caller keeps it for `undo()`: a publisher whose
   database transaction can still fail does, and calls `discard()` after commit.

A failure at any step leaves the previous cache. A crashed writer can leave at most one
temporary file and one `.prev` per Track. Both are dot-files that no reader or checker looks
at, and the next promotion of that Track replaces the `.prev`. Lock files are zero bytes,
one per Track ever written.

**Lock order.** A process holding a cache lock only *reads* the database, so it never waits
for a row lock. Writers that already hold a Track row lock (the publishing transactions) may
take the cache lock, and nothing can deadlock. Nobody decodes audio while holding the cache
lock. Analysis applies its markers in its own short row-locked transaction and only then
promotes.

**Database/cache non-atomicity.** Analysis applies markers first, then promotes. If promotion
fails, the database stays authoritative and the previous cache remains. That cache is either
untrusted for the new audio (its witness no longer matches) or a trusted cache of the same
audio whose marker snapshot is merely stale. Both are detectable, neither authorizes Repick on
other audio, and the next analysis (Reanalyze Track) repairs it. Analysis applies
nothing if the source file changes while it decodes; a rename between its decodes (a
recategorization) keeps the same inode, size and mtime, so it counts as the same source. A
displayable cache without an identity is stored as `unverified_audio`; it can be shown but never
trusted. Empty stereo samples are not promoted at all, so the previous cache remains rather than
being replaced by an `incomplete` cache. An identity whose length disagrees with the envelope is
discarded and the resulting displayable cache is likewise unverified.

## Reanalyze Track: the one action that calculates cue points (r0124)

r0123 also shipped a separate **Refresh Waveform Only** action. r0124 retired it, along with its
API, its background process, the `refresh_waveform` command and its status polling. The
operator workflow is now as follows. (Since r0196 there is also **Refresh Waveform**, a background job that measures
the audio again and touches no cue point: [WAVEFORM_REFRESH.md](WAVEFORM_REFRESH.md).)

1. Set or adjust cue markers (typed values or waveform clicks), then **Save Changes**.
2. **Lock** the markers whose values must be preserved.
3. Run **Reanalyze Track**.
4. Review the regenerated waveform and any recalculated, unlocked markers.
5. Approve, lock or unlock markers as needed.

**What Reanalyze Track does.** It is the existing analyzer (`analyze_one_track`), with its ffmpeg
commands, decoding tolerance, category thresholds, related-artist discovery, duration update and
established lossless (WAV/AIF→FLAC) conversion all unchanged.

Every request is recorded and returns at once (202); the background analyzer does the work, whatever the
length. The page follows the recorded job and shows its state, result, reason and next retry. See
[ANALYSIS_JOBS.md](ANALYSIS_JOBS.md).

* It regenerates the waveform and recalculates only Cue In and Next Start.
* The calculated values reach the Track only through the cue-marker authority:
  * locked, needs-review and historical markers keep their values, and their approvals and
    history are untouched;
  * the other six markers are never calculated;
  * a marker edited while the analysis runs wins, and the stale calculation is discarded.
* Ordinary Reanalyze never overrides a locked marker. To let analysis recalculate one, unlock
  it first; there is no need to unlock anything just to regenerate the waveform.
* The page refuses to reanalyze while the form holds unsaved cue-point edits.

**What it reports.** `GET /api/tracks/<id>/analysis/` returns the job. Its `result` states the facts:

* `outcome` is `verified` (the new waveform is installed and its decoded audio is identified) or
  `unverified` (installed and displayed, but the audio could not be identified). A job that is
  `failed` or waiting for a retry installed nothing, and the previous waveform is kept.
* `no_next_start`, `waveform_error` and `audio_problem`, where they apply.
* `cue_markers`: the markers changed, the markers kept with the protection that kept them, and
  any conflict or refusal.

The page shows the waveform result and the cue-point result separately, so a safely refused
calculation is not reported as a failed reanalysis.

A mono envelope can still produce eligible Cue In and Next Start calculations when the display-only
stereo decode fails, but an empty stereo waveform is never published. The previous cache remains in
place and the job fails with a bounded, path-redacted reason.

**Displayable vs verified.** Some playable files cannot be verified: the analyzer decodes them,
but the stricter decoded-audio identity cannot be established (KOGR Track 35884 is one, with
"invalid sync code"). Their waveform is regenerated and shown, labelled as not verified.
Protected cue points are unaffected, and trusted-cache features (Reset Cue Points) stay
unavailable. Reanalyzing again does not change that. The identity rule is deliberately not
relaxed, and no file hash is used in its place.

## The incident caches (2026-10-29)

The 165 repaired Track caches and 7 retained orphans are legacy, unversioned files. They stay
displayable and untrusted until an operator chooses to reanalyze selected Tracks (locked cue
points are kept). Nothing in r0123/r0124 regenerates, migrates or deletes caches on its own.

## Track Detail controls (Package C)

### State shown per marker

Track Detail renders the authority's state from `GET /api/tracks/<id>/cue-markers/`, and never
derives provenance or audio identity in the browser. Each marker shows its value, a text badge
(never color alone), a lock toggle (`aria-pressed`), and a collapsible history:

| Badge | Meaning (`review()` `display`) |
|---|---|
| Approved | Locked for the current, verified audio (`approved`) |
| Locked · audio unverified | Locked, but the current audio could not be verified (`locked_unverified`) |
| ⚠ Needs review · other audio | Approved for a different recording than the current file (`locked_other_audio`) |
| ⚠ Needs review · audio replaced | Approved before new media replaced the audio (`review`) |
| Historical · protected | Pre-r0123 value of unknown origin (`historical`) |
| Unlocked | An operator allowed recalculation; it has not necessarily happened yet (`unlocked_operator`) |
| Auto | Written by analysis or a generator (`auto`) |
| Default · not set | Cue In 0 on a never-analyzed Track (`default_zero`) |
| Not set | NULL (`unset`) |

The history shows origin, who set, approved or unlocked the marker and when, the review reason,
the earlier approval (value, approver, time, why it no longer applies, and a shortened audio
revision) and any replaced historical value. The waveform line states the cache's trust.
**Reset Cue Points** (Repick) is enabled only when the backend reports a trusted cache, and
otherwise explains why.

### Protection actions: `POST /api/tracks/<id>/cue-markers/`

Requires `library.manage_tracks`; session and CSRF apply as usual. Each request is one
authority transaction, conditional on `cue_marker_revision`:

* `approve: [names]`: lock or approve the current values, with no numeric change.
* `unlock: [names]`: allow recalculation. History is kept.
* `action: "lock_all"`: every marker with a meaningful value. Unset markers and the
  never-analyzed Cue In default are skipped.
* `action: "unlock_all"`: every marker with a value.

No value ever changes, and a marker without a value is never approved or unlocked. Approvals
record the current audio revision only when a trusted cache establishes it, as reported in
`audio_verified`. A stale revision returns 409 and changes nothing. The page then offers to load
the current values, discarding unsaved edits only after the operator confirms.

### Editing

The page sends only the markers the operator changed, with the revision it loaded.

* **Replacing a protected value** (locked, needs-review or historical) needs explicit
  confirmation: a dialog that names each marker, its old and new value, and its state. The
  server enforces it too: `PATCH /api/tracks/<id>/` refuses with 409 `confirmation_required`
  (before any side effect) unless `confirm_override` names the marker, and the authority checks
  again under its row lock.
* **Refused confirmations, conflicts and network errors** keep the operator's input.
* **Waveform clicks** in *Seek only* mode only seek. Selecting a cue name and clicking only fills
  that input. Nothing is sent until Save Changes.

### Reanalyze Track

The button sits with the analysis controls, with a one-line explanation. Its status line reports
the waveform result (regenerated and verified, regenerated but not verified, or not regenerated)
and the cue-point result (updated, kept with the reason, or not applied because of a concurrent
change). See *Reanalyze Track: the one waveform action* above.

### Monitoring Recent Events

Routine cue-marker authority events remain stored as `SystemEvent` audit records and marker approval
history remains unchanged, but records in the stable `library|cue-markers|...` namespace are omitted
from `/monitoring/` Recent Events and its category choices. Other Library warnings and errors remain
visible. Administrators can still inspect the retained rows in Django Admin.

## Field acceptance checklist (KOGR and WRJE, after r0124 installation)

Use controlled, non-airing test assets wherever a step changes anything. Never reanalyze the
repaired incident caches in bulk, and leave the seven orphan files untouched.

1. Open representative Tracks (music, a generated asset, a long-form programme). Check all eight
   badges and the history entries, and that Track Detail offers no Refresh Waveform Only button.
2. Open several of the 165 repaired-cache Tracks, including **Track 1343**. Each waveform should
   display and show "Older waveform format…", and Reset Cue Points should be unavailable with
   an explanation. Do not reanalyze them in bulk.
3. Open a legitimate short recording (a few seconds): the waveform displays correctly.
4. On a controlled test asset: lock Cue In and Next Start, then Reanalyze Track. The waveform
   regenerates, the status line says whether it is verified, and both values are unchanged.
5. Unlock Cue In and keep Next Start locked, then Reanalyze Track (or use Reset Cue Points on a
   verified waveform). Cue In is recalculated and Next Start survives.
6. Change only the title and save. No badge, history entry or cue value changes.
7. On a controlled test asset whose audio cannot be verified (KOGR Track 35884 is the known
   example; inspect it read-only, do not modify it), Reanalyze Track should report "regenerated
   … could not be verified" and leave locked cue points unchanged.
8. On a controlled test asset with an approved marker, replace the media through its normal
   publishing path. The marker should show **⚠ Needs review · audio replaced** with its earlier
   approval, and Ready-to-Air should be unchanged.
9. Reanalyze Track twice on the same test asset: locks, values and history do not change the
   second time.
10. Check Track Detail on a desktop browser and on a phone: readable rows, no clipped controls,
    and keyboard operation of the lock buttons and dialogs.
