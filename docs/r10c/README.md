# R10-C phase A: media admission and quarantine — design for review

Baseline r0183 `c8eda757`. Investigation only: no product code, station, media or setting was changed. Inventory of every path, with
the gaps: [INVENTORY.md](INVENTORY.md).

## 1. Summary

- The evidence is complete enough: analysis jobs, integrity checks, native FLAC findings and playback incidents say what is known
  about a file. **Nothing connects them with what may air.**
- Ready to Air cannot be the quarantine. It is an operator's approval, it is asked when an hour is *built* but not when a deck
  *opens*, delivery scripts set it by themselves, and Active Messages air correctly with it off.
- **Recommendation: one decision function, one record (a "hold"), one binding check where the engine opens a file.** The Track, its file
  and its category stay where they are.
- Existing Tracks are never held by a migration, a scan or a failed background job.
- Range-verified files are proven to have the same timeline on air, so their Cue Outs can be used.

## 2. Facts that stay separate

| Fact | Source, unchanged |
|---|---|
| Whole file decodes strictly | job outcome, `Verdict.trusted` |
| Audio is complete | `completeness`: `complete`, `no_loss_found`, `incomplete_or_damaged`, `unproven` |
| How that was verified | `strict_file`, `strict_audio_range`, `none` |
| FLAC's own checksum and length | `native_flac.current(track)`; `Prepared.native_flac` before publication |
| Waveform and cue points can be trusted | `Verdict`, marker revisions |
| GStreamer can play it | `media_gst_probe`, playback incidents |
| An operator approved it | `ready2air` |
| **It may be admitted** | **new: `admission.decide(...)`** |
| **It is withheld** | **new: an open `MediaHold`** |

`decide(evidence, submission)` is a pure function without database access or decoding. It returns `admit`, `admit_with_warning`,
`review`, `quarantine` or `wait`, with reason codes. Nobody else interprets the evidence.

Effective eligibility = approved **and** not held **and** whatever Spoken, Active Messages and Weather alerts require today.

## 3. Decision matrix

`review` and `quarantine` are the same hold. They differ in who can end it: a review can be overridden, a quarantine cannot.

| Finding | New submission | Recurring delivery | Can be overridden |
|---|---|---|---|
| Strict, nothing found | admit; approval as today | publish | n/a |
| Range-verified, `complete` | admit with warning | syndicated: publish with warning. Our own speech: refuse, it is a fault of ours | n/a |
| Range-verified, `no_loss_found` | admit; the warning names the limit | as above | n/a |
| FLAC checksum differs, decode clean | review | **publish with warning** (see below) | yes |
| FLAC shorter than declared | quarantine | refuse | no |
| FLAC longer than declared | review | refuse | yes |
| Only the last MP3 frame is incomplete | review | refuse | yes, see section 9 |
| Otherwise incomplete or damaged | quarantine | refuse | no |
| Unproven after a strict refusal | review | refuse | yes, after a clean GStreamer probe |
| No audio, unreadable | quarantine | refuse | no |
| Decodes, but GStreamer refuses it | quarantine | refuse | no; convert it |
| Checksum absent, not performed, unsupported | no effect | no effect | n/a |
| Time limit, killed, no memory, file changed | wait; R7 retries. Still open after the last retry: review | refuse, last good stays, may be retried | yes, after a clean probe |

**Differences from the preliminary matrix**

- *Checksum mismatch in a recurring delivery.* Every FLAC frame has its own checksum, and all of them passed. The decoder found
  no damage in the sound; the header or the file was altered at some time. Withholding a newscast for that costs listeners more than it protects them. A *short* file is different: audio is missing.
- *Last frame.* At most 26 ms. In a sample of 200 WRJE failures it was the only finding in 72. A quarantine without a way out would be out of proportion.
- *GStreamer probe.* It played all 17 damaged files it was given to the end. It proves compatibility, never quality. It is needed only for formats
  other than MP3, FLAC, M4A and WAV, for "unproven", and for "wait".

**Approval stays human.** Admission never sets Ready to Air for an import. A new submission cannot be approved before its first
analysis has answered. How long that takes depends on the analysis queue.

**Legacy backend.** It supplies neither range verification nor FLAC findings. There, a strict refusal means `review`, never `quarantine`.

## 4. The hold

| Option | Verdict |
|---|---|
| Quarantine category | No. A category is a folder: the file moves, the recurring path breaks, the original category must be restored, and playlists, inserts and approved hours do not look at it |
| Disposition column on Track | Enforceable, but holds one state without history; the most-written table; older processes rewrite whole rows |
| **Separate record `MediaHold`** | **Recommended.** History, provenance and audit in one place |
| Record and category | Two truths about one thing |

`MediaHold`, additive, no database constraint on Track (for the reason given at `TrackAnalysisJob`), at most one open hold per Track:

- subject: the Track, or a **rejected candidate** of a recurring Track. A candidate never blocks the Track itself;
- severity, reason codes, policy version; the evidence as it was, with the file's witness;
- where it came from: producer, uploader, original category, analysis job attempts and result, whether it was Ready to Air;
- opened, overridden, released: when, by whom, why.

**Lifecycle:** `open` → `overridden` (approved with a named risk) or `released` (repaired, replaced, re-verified, operator's error). An
override is valid for exactly that file: another file at the path asks for a new decision. Rows are never deleted while the Track exists.

**Opening a hold also turns Ready to Air off, and it cannot be turned on while the hold is open.** That covers all selection queries at
once (rotation, live fill, refill, requests, Song Swap, playlists' warnings), also in processes of an older release. Releasing does not
turn it on again; the operator approves, in the same dialog if wanted.

**Tracks owned by Spoken, Active Messages or the Weather/AMBER announcement are not held.** They verify hashes at every deck open and have
their own recall. The interface links to it.

## 5. Enforcement

| Place | What |
|---|---|
| `_deck_open_authority` and `_committed_track_for_claim` | **binding**: one indexed lookup for a fresh occurrence. Covers approved and stale hours, playlists, fixed slots, inserts, DST copies, dedications |
| `register_track_write_guard` (exists) | refuses `ready2air=True` for a held Track through `save`, `update` and bulk writes. Not the projection's own base-queryset write, whose Tracks are never held |
| Console insert, draft swap, playlist add, Play Now | refuse with the reason, instead of a surprise later |
| Queue preview | a set of held ids, read when the queue is reloaded; no query per row |
| FX carts | a file check when saved; at firing, refuse a path that belongs to a held Track |

- **Audio on air is never touched.** Seek, un-pause, retry and restart of an occurrence that was already claimed do not ask.
- **Dead air:** a refused row is skipped as a missing file is today, and the next one starts. Hour Refill's skip cause must learn the new reason code.
- **Database error during the lookup:** the row is not refused by the hold. The next step, the claim, needs the same database and decides.
- **Upcoming rows:** opening a hold lists the approved hours that contain the Track and offers Song Swap. Nothing is removed silently.
- **Emergency off:** the Admin mode below, read at each deck open.

## 6. Operator work

On Track Detail, plus a list "Held media" next to Reconciliation: reason in plain words, preview, Check Media Integrity, Reanalyze,
replace the file, release, override. Staged FLAC repair (`media_repair`) appears there with FLAC-I/J; until then the page names the
command. That list is meant to become a section of the future reconciliation interface, not a second one.

Holding and releasing: `library.manage_tracks`. Overriding: a new capability `library.override_hold`, given to Station Administrator only.
Contributors see the state of their own uploads.

## 7. Existing Library

| Audio | Effect |
|---|---|
| New submission | full policy |
| Recurring delivery | recurring column |
| Existing Track, operator asks for a decision ("Review for air") | proposal; the operator confirms the hold |
| Existing Track, failed or range-verified job | **shown only**, whatever the mode |
| Existing Track never analyzed | nothing |
| Existing approved hours, active playout | unchanged until a hold is opened |

A Track counts as a new submission if it came from an import, upload or CD rip after enforcement was switched on. WRJE's 2,303 failed jobs therefore stay as they
are: 1,964 with a finding of damage, 339 unproven, all of them possibly airing without anyone noticing a fault. A list with filters can
follow; bulk holds are not offered.

A file replaced on disk under a ready Track (`import_songs`, scripts) shows as "changed since approval". Whether it should be held is question 6.

## 8. Recurring deliveries

1. **Refusal keeps the last good Track, audio, cue points and waveform**, as today. That path is not redesigned.
2. **The refused file is kept**: the newest one per destination, in `.media-publication/rejected/`, for 14 days and within a size limit. Imports, scans and the
   engine already refuse that folder. A `MediaHold` for the candidate carries the reasons and offers preview and "publish anyway" where the matrix allows an override.
3. **Alerts** use the existing incident per file: one message, repeats daily, one on recovery. A warning is an event only, no email or SMS.
4. **`sync_track_file` called for an existing file** analyzes first and sets Ready to Air last. For existing damaged audio it reports failure and withdraws approval. It cannot
   restore the previous file, which its caller has already replaced.
5. **Delivery to a held Track.** Guarded publication sets Ready to Air on, which the write guard would refuse, so the publisher must decide first, in its own transaction:
   - the hold was about the *old file*: an admitted new file releases it, and the Track is ready again;
   - an *operator* withheld the program (a hold of that kind): the new audio is published, the Track stays held and not ready, and the event says so.

   This also ends today's gap that a delivery overrides a withdrawal. It must ship **with** the write guard in r0185. Ready to Air switched off without a hold behaves as today.
6. **Age limit.** Last good is not good forever. A new optional field on Category, "Do not air when older than", asked at deck open and by the scheduler. Blank means no limit, as today.

| Product | Today, if no new audio arrives | Recommended limit |
|---|---|---|
| Weather/AMBER alert | expires at deck open | unchanged; no second rule |
| Current temperature | old value stays | 1 hour |
| Observations | stays | 4 hours |
| Forecast | stays | 6 hours |
| Road conditions | stays; stale data stops new reports | 6 hours |
| Hourly news | stays | 2 hours |
| Daily and weekly shows | stay | operator's choice, for example 36 hours and 8 days |
| Urgent PA, Active Messages | own expiry and recall | unchanged |

An expired item is skipped and the hour continues with the next row; live fill covers the time. No substitute text is generated by admission: the producers
already have their neutral wording for missing data. The limit counts from publication, which is **not recorded today**: the receipt has no time and a copied file keeps its
source's timestamp. It needs one additional column.

## 9. Incomplete last MP3 frame

| Disposition | Recommendation |
|---|---|
| Review, with the finding "the last frame is incomplete; at most 26 ms; nothing shows whether more was cut" | default |
| Replace from a known good copy | preferred where one exists |
| Override and air it unchanged | allowed. It stays *incomplete*; no waveform until a method for it exists |
| Drop the partial frame | not now. It loses audio, saves nothing on air and would need its own label, evidence and authorization |

## 10. Cue Out of range-verified audio

**Feasible and small; safe to use.** Missing until now was the *timeline*: the engine compares each buffer's stream time with the Cue Out.

| Evidence | Result |
|---|---|
| R10-B, 10 rebuilt Lyrics3 MP3s and 2 wrapped FLACs | GStreamer's samples equal the intact file's |
| **New:** all 18 range-verified fixtures (ID3, APE, Lyrics3, zeros, artwork, FLAC with foreign tags) | samples equal; the rule fires in the same buffer at 10, 50, 90 and 99 % (`scripts/test_r10c_timeline.py`) |
| Phase C | end at Cue Out, EOS fallback, accounting on the real two-deck pipeline |

Rule: an unlocked Cue Out counts if its recorded `range:<digest>` equals the revision the present file has now (`measured` instead of `trusted`, in `playout_end` only). The file
witness and inspector version are already part of that check, so a replaced file or new rules end its use. Locked entries, the legacy
exception, the restriction after a seek, EOS fallback, Next Start and accounting stay as they are. Files with an incomplete last frame
have no waveform and so no such Cue Out. The comparison covers uninterrupted playback, not a range file on the real two-deck pipeline; that test belongs to the implementation.

It needs an engine restart, so it should travel with the enforcement release rather than cause a restart of its own.

## 11. Configuration

Django Admin, new "Media Admission" singleton with audit; read at each decision, no restart:

| Setting | Choices | Default, new and upgraded |
|---|---|---|
| Admission | Off / **Report only** / Enforce for new submissions | Report only |
| Recurring deliveries: accept range-verified audio | Off / On | Off |
| Recurring FLAC with a wrong checksum | Publish with warning / Refuse | Publish with warning, as today |
| Keep refused deliveries | days, MB | 14 days, 2,000 MB |
| Category: Do not air when older than | hours | blank |

The page states what is in effect and since when. Manual holds work in every mode except Off, which releases nothing but enforces nothing, and says so.
*Report only* writes what would have happened and changes nothing on air. *Enforce* can be chosen only from r0185 on, when the engine checks.

## 12. Releases

| Release | Content | Migration | Restarts |
|---|---|---|---|
| **r0184** | `decide`, `MediaHold`, Admin page, display on Track Detail and in the list, report only | additive | Gunicorn |
| **r0185** | binding check, write guard, refusals at insert, swap, playlist and carts; operator holds, respected by guarded publication; *Enforce* becomes selectable; **Cue Out of range-verified audio** | none expected | Gunicorn, **engine**, Active Message worker; recorder by the operator when idle |
| **r0186** | recurring: kept candidates, age limit, range-verified deliveries, `sync_track_file` order | additive | Gunicorn, **engine** (age limit), Active Message worker; recorder |
| later | operator remediation with FLAC-I/J | open | open |
| R10-D | end-to-end qualification of the real producers at KOGR, then WRJE | none | none |

- **Mixed versions:** r0184 enforces nothing, so its order does not matter. In r0185 the engine is the binding check; a web process or script of an older
  release can at worst approve a held Track, which the engine then skips. Rolling back leaves held Tracks with Ready to Air off.
- **Protected updater, systemd units, dependencies:** no change expected. Migrations need the usual companion only if they alter existing constraints; none is planned.
- **Legacy retirement** needs: both stations on D4-P with no category on Legacy, strict-only paths moved to `decide`, R10-D passed.

## 13. Tests and qualification

- Matrix as a table test over the 83 generated fixtures; every operational failure must give `wait`.
- One test per row of the inventory's "paths to air": a held Track never opens, the next row does, and the current deck plays on. The
  12 characterization tests turn into their opposites.
- Real pipeline: hold opened during playback, during preload, after a late Swap, across a rollover and restart; a whole hour of held rows.
- Races: hold against approval, delivery against withdrawal, file replaced between decision and override.
- Performance: deck open, preview tick and scheduler query with 30,000 Tracks.
- Stations: one generated file through upload, hold, preview, release and deletion, off air; two weeks of Report only and its list
  reviewed before anyone selects Enforce.

## 14. Decisions needed

1. **Record instead of category**, and Ready to Air off while held (sections 4, 5)? *Recommended.*
2. **Recurring FLAC with a wrong checksum: publish with a warning** instead of holding it? *Recommended.*
3. **Not overridable:** missing audio, damage other than the last frame, no audio, GStreamer refusal? *Recommended.* The alternative lets an administrator override anything but the last two.
4. **Age limits:** wanted at all, and the hours in section 8?
5. **Report only as the default after the upgrade**, instead of Off? *Recommended: it changes nothing on air.*
6. **A file replaced on disk under a ready Track:** show only, or hold? *Recommended: show only, until the report shows how often it happens.*
7. **Order of releases**, with range-verified Cue Out in r0185? *Recommended.*
8. **Range-verified syndicated deliveries:** allow the switch in r0186? *Recommended, default Off.*

## 15. Limits of this investigation

- WRJE was not accessed; its figures are those supplied with the workorder.
- The cost of the new lookup was not measured.
- Rows without **T** in the inventory were read, not run.
- Age limits are proposals from the producers' schedules, not from listening.
- Damage that decodes without an error (a click, a wrong recording) is invisible to all of this.
