# R10-C phase A: how audio gets in, and how it gets on air (r0183)

Part of [README.md](README.md). Read from the code at `c8eda757`; rows marked **T** were also reproduced with generated audio
(`scripts/test_r10c_today.py`, 12 tests).

"Strict" is the whole-file decode of `audio_identity` or D4-P. "RTA" is `Track.ready2air`.

## 1. Paths into the Library

| Path | Validated when, by what | Track row | RTA | Can replace playable audio | If analysis fails | Keeps last good | Could bypass a central decision |
|---|---|---|---|---|---|---|---|
| Browser import, Contributor upload (`api_library_upload`) | **not at upload**; extension and tags only. Background D4-P with range fallback, later | created at upload | False | no: a taken name gets a suffix | job `failed`, integrity check. **RTA can still be set (T)** | n/a | yes, by approving |
| `import_songs` | strict, before any write (T: damaged file refused, no Track) | created or updated | default False; an existing Track keeps its value | the file was already replaced on disk by someone else | **a replaced file that does not decode is skipped, and its ready Track keeps RTA and the old cue points (T)** | no: the old bytes are gone before the command runs | yes |
| CD rip (`cd_rip_run`) | AccurateRip verdict shown; no decode | created | False | no | as browser import | n/a | by approving |
| `fix_unknown_artists --apply` (WAV to FLAC) | strict identity of both files, when cue points exist to copy | new Track created | **True at once**, before analysis | no: new file; the WAV is withdrawn | job fails, RTA stays | WAV remains | yes |
| Reconciliation: relink, relocation, category drift | strict identity for relink; moves do not decode | path or category changes | unchanged | relink points a Track at another file | unchanged | file is moved, not replaced | relink |
| Duplicate resolution | decoded audio must be equal | one Track removed | carried only as the operator confirms | no | n/a | yes | no |
| Track Detail: Reanalyze, category reanalysis | background D4-P with range fallback | unchanged | **unchanged on failure (T)** | no | earlier waveform and cue points are kept | n/a | n/a |
| Guarded publication (`publish_media`): syndicated shows, MITD, Urgent PA, Weather observations, forecasts, alerts | strict, on a private copy, before anything live is touched | created or updated in the commit | **always True, also if an operator had withdrawn it (T)** | yes, atomically with rollback | nothing is published | **yes (T)** | no: one function |
| `sync_track_file` command (OGRemote's ordinary uploads; anyone's script) | **after** the file was replaced and RTA was set | created or updated | **True before the audio is checked; stays True if it is damaged (T)** | **yes, without rollback** | command fails, damaged audio stays live | **no** | **yes** |
| Road conditions (`road_conditions/synthesis.py`) | own journal; strict D4-P before the commit | existing row updated at commit | True at commit | yes, with restore | previous report restored | yes | own publisher |
| Announcements and dedication intros (`announcements/renderer.py`) | rotation assets: analysis inside the transaction. **Speech splices: committed first, analyzed after; a failure is only reported** | created or updated | from the caller | yes, with restore up to the commit | see left | rotation assets yes | own publisher |
| Spoken and iPortal produced content (`spoken/`, `produced_content/`) | intake: ffprobe, full ffmpeg decode, isolated GStreamer decode; delivery proves SHA-256 | owned by the projection; write guard | by content type | a new edition replaces the old | item is not delivered | yes | no: own authority, checked at every deck open |
| Active Messages, native urgent and PA | as above; aggregate hashed, strict analysis | created, **RTA deliberately False** | False | never (`link`, no overwrite) | not published | n/a | no: own authority at deck open |
| Aircheck, manual and scheduled | recorder's own hash of its publication, then analysis | created, bound to the recording | False | never | `library_state=failed`, recording kept | n/a | by approving |
| Song requests, web catalog | selects only Tracks with RTA | none | n/a | n/a | n/a | n/a | n/a |
| Voice Tracks | ProductionMedia (as spoken). Legacy files: nothing | not a Track | n/a | new take is rebound | keeps the bound take | yes | legacy files only |
| FX carts (`api_fx_cart_upload`, Admin) | **extension only; text named `.mp3` is accepted (T)** | not a Track | n/a | no | n/a | n/a | **yes: any path can be entered** |
| Django Admin, Track Detail, bulk edit | none | RTA, category edited | set freely | no | n/a | n/a | yes |

OGRemote is described only so that nothing is missed. It stays in maintenance until iPortal replaces it. Its gap (loophole 3) can be
closed in IsadoraAir's own command, without OGRemote work.

## 2. Paths to air

As found in r0183. What each path does with a held Track since r0185: [HOLDS_AND_RANGE_CUE_OUT.md](HOLDS_AND_RANGE_CUE_OUT.md).

Every main-program file opens in one place, `_create_deck`, behind `_deck_open_authority`. It asks for a file that exists, for a
settled publication, and for the spoken, Weather/AMBER and Active Message authorities. **For an ordinary Track it does not ask for RTA (T).**

| Path | Asks for RTA |
|---|---|
| Rotation, holiday picks, live fill (`_tracks_for_category`) | yes, when the hour is built or filled |
| Hour Refill | yes, twice; again under lock before installing |
| Song requests and their dedications | yes, when scheduled |
| Song Swap on the console (`queue_replace`) | yes (T: `track_is_available`) |
| Weather/AMBER nudge, urgent category insert | yes |
| **Console insert, "next" or "end" (`api_engine_insert_track`)** | **no (T)** |
| **Swap in a draft log (`api_log_item_swap`)** | **no (T)** |
| **Playlists: add, scheduled, Play Now; a rotation slot with a fixed Track** | **no; the preview only warns** |
| **An hour that is already built or approved, also the next hour loaded early** | **no** |
| **DST repeat (`dst_fallback`), copied rows** | **no** |
| Set next, reorder | no; moves rows that exist |
| Resume, seek, un-pause | no; the same occurrence continues |
| FX carts | not Tracks; read `cart.filepath` |
| Voice Tracks | not Tracks |

Two details for whoever enforces:

- A Song Swap committed after the queue was read is adopted **inside the claim** (`_committed_track_for_claim`), behind the deck-open
  check. A hold must be asked there too.
- `_log_item_playable` runs for every queued row four times a second. It must stay without queries for ordinary Tracks.

## 3. Loopholes, by risk

These are facts about the code, not a list of things to block. A finding does not mean that a file fails on air; what follows from it
is an operator's decision ([README.md](README.md), section 1).

1. **Suspect audio is approved unseen.** Whoever approves is not told about a failed analysis or integrity check.
2. **Withdrawing RTA does not stop what is already scheduled.** Up to the end of the last approved hour it still airs, and it can be inserted.
3. **`sync_track_file` replaces first and checks afterwards.** Damaged audio goes live as Ready to Air.
4. **Guarded publication overrides a withdrawal.** An operator who pulls a bad show finds it ready again with the next delivery.
5. **A refused delivery leaves nothing to look at.** The staged copy is deleted; the operator has only a message.
6. **The last-good file has no age limit.** Neither the scheduler nor the engine knows that a temperature or a newscast is old;
   `weather/freshness.py` serves Monitoring only. Weather/AMBER alerts are the exception: they expire at deck open.
7. **Carts are not checked at all.**
8. **One damaged file, three answers:** `import_songs` refuses what the browser accepts, and both treat a Lyrics3 MP3 differently.

KOGR today (read-only count, 2026-12-24): 30,937 Tracks, all but 4 Ready to Air; no failed analysis job; no upcoming approved row,
playlist entry or fixed slot with a Track that is not ready. The gaps are real but not in use there.
