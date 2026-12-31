# FLAC-I: how audio gets in, audited again (after r0194)

Read from the code of r0194 (`8fa40891`). The first audit is [r10c/INVENTORY.md](../r10c/INVENTORY.md) (r0183); most of what it found open
was closed by r0184 to r0190. This one lists what each path does now, what was still a gap, and what differs on purpose.

"Strict" is the whole-file decode of `audio_identity` or D4-P. "Range" is the verified audio inside a file that has other data around it.
"RTA" is `Track.ready2air`. "Passes" are full decodes of a **clean** file until it is analyzed.

## 1. Paths

| Path | Who admits, on what | Strict decode | Passes | Damaged, unverified, playable | Refused media |
|---|---|---|---|---|---|
| Browser import, Contributor upload (`api_library_upload`) | extension and tags at the upload; the background analysis judges; an operator approves | background D4-P, range as fallback | 1 | Track stays not ready; integrity check by itself; entry in Media Upload History | file stays with its Track; retry, replace or discard from the history |
| `import_songs` | the command, before any write | whole file, then D4-P in the background | 2 | refused before a Track exists. Accepts no range | file stays where it is; entry in the history |
| CD rip (`cd_rip_run`) | AccurateRip verdict, shown; an operator approves | background D4-P | 1 | as browser import | as browser import |
| `fix_unknown_artists --apply` (WAV to FLAC) | equal decoded audio of both files when cue points are copied | then D4-P in the background | 1 to 3 | **new Track is ready at once**; a failed analysis shows in Media review | WAV is kept |
| Recurring programs, weather, OGRemote (`publish_media`, `media_publication`, `deliveries`) | the admission policy, on a private copy | yes, before anything live is touched | 1 | [DELIVERY_ADMISSION.md](../DELIVERY_ADMISSION.md): fresh playable content is preferred, one new download, loud warning | kept 14 days and at most 2,000 MB, reviewable |
| `sync_track_file` command (scripts outside the guarded path) | nobody: the file is replaced already | after the fact | 1 | **ready before the check, and stays so** | none: the old bytes are gone |
| Reconciliation: relink | decoded audio equal to the recorded identity | yes | 1 | refused | file stays |
| Reconciliation: relocation, Category drift | same file, moved | not needed | 0 | unchanged | n/a |
| Duplicate resolution | decoded audio equal | yes | 1 each | refused | withdrawn file is kept as documented there |
| Repair, replacement (`media_remediation`) | an operator, on a preview with proofs | yes, of the staged file | as stated in [MEDIA_REPAIR.md](../MEDIA_REPAIR.md) | refused or shown | original kept privately at least 90 days |
| Track splitting | an operator; both parts proven | yes | see [TRACK_SPLITTING.md](../TRACK_SPLITTING.md) | refused | original kept |
| Road conditions | own journal | yes, before the commit | 1 | previous report restored | n/a |
| Announcements | rotation assets inside the transaction; **speech splices after the commit** | yes | 1 | failure of a splice is only reported | n/a |
| Spoken and produced content, Active Messages | own authority, checked at every deck open | yes, and GStreamer | own | not delivered | own custody |
| Aircheck recordings | the recorder's own hash, then analysis | yes | 1 | recording kept, `library_state=failed` | n/a |
| FX carts | **extension only** | no | 0 | n/a: not a Track | none |

| Path | Rate, channels, precision | Identity and provenance | Operator's review | Last good audio |
|---|---|---|---|---|
| Browser import, Contributor upload, CD rip | file kept as it came | status of the file, decoded identity in the waveform file, upload entry with who and when | approval; *Require review* if switched on; Media review | n/a: a new Track |
| `import_songs` | kept | as above; the file is proven unchanged while it is read | as above | no: the file was replaced before the command ran |
| `fix_unknown_artists` | FLAC of the WAV's own rate and precision | decoded identity of both | none before it is ready | WAV |
| Guarded publication | kept, or as its producer converts it | SHA-256 and decoded identity in the journal | refused deliveries; holds are respected | **yes, with recovery after an interruption** |
| `sync_track_file` | kept | decoded identity, after the fact | none before it is ready | **no** |
| Relink, relocation, duplicates | file untouched | strict identity | preview, then confirmation | yes |
| Repair, replacement, splitting | lossless by proof; a replacement is kept as uploaded | journal with both identities | preview, then confirmation | yes |

GStreamer playability, strict decoding, completeness and the administrative decision remain four separate answers in all of them
([MEDIA_REVIEW.md](../MEDIA_REVIEW.md)). None of this changed.

## 2. Gaps closed

| Gap | Before | Now |
|---|---|---|
| **Import over a Track whose file was replaced by a damaged one** | `import_songs` skipped it with a line on the terminal. The Track kept its old analysis, and nothing in the web interface showed the finding | the command also asks once for the integrity check of that file. The Track then appears in Media review with playback check, acceptance, hold, repair and replacement. The Track itself is left as it is |
| **`sync_track_file` with a file that cannot be analyzed** | exit status and a line for the calling script; the Track stayed ready and unlisted | the same exit status, and the same check |
| **FLAC checksum or length mismatch** | visible only on the page of the Track, if somebody opened it | listed in Media review and in the integrity evidence after each reconciliation scan ([INTEGRITY_EVIDENCE.md](../INTEGRITY_EVIDENCE.md)) |

Both commands ask for nothing when exactly the same file has an answer that agrees with them, and `import_songs --dry-run` asks for nothing. The failed
decode itself is kept as a finding until a check that could be made answers it. A missing or slow decoder program says nothing about the file: that asks for
a check and records no finding. The checks run
in the background analyzer; a **clean import costs no additional decode**. Callers of `sync_track_file.sync_track()` as a function
(recordings, messages, guarded publication) have their own handling of a failure and are unchanged.

## 3. Differences on purpose

- Guarded publication decides before anything is live; the browser import may keep a damaged file, because its Track is not ready.
- Relink and duplicates demand equal decoded audio of the whole file. A verified range is not enough to prove that two files are the same.
- Spoken and produced content has its own authority at the deck and is not part of the Library's review.
- A recording keeps its file whatever the analysis says: the recording is the evidence.

## 4. Left open, with the reason

| Finding | Why not here |
|---|---|
| `import_songs` decodes twice, refuses files that a browser import accepts with a verified range, and updates only the tags of a Track whose file was replaced by another **good** one (its waveform is then listed as *File changed since its waveform was made*) | R9, the shared admission of imports. All three are one change: hand the first decode to the analysis job |
| `fix_unknown_artists` makes the new Track ready before its analysis | R8, WAV to FLAC. A failed analysis is listed in Media review |
| `sync_track_file` makes a Track ready before the check, and cannot restore the old file | a change of policy for scripts that rely on it. The guarded publication is the replacement |
| A FLAC that is shorter than it states does not count as confirmed damage for automatic decisions | policy; it is listed and marked as an error |
| Analysis of an announcement's speech splice after its commit | own publisher; its audio was made a moment before |
| FX carts: extension only | not Tracks. Needs a decision whether carts get an integrity record |

## 5. What R8, R9 and FLAC-G can use

- **R8 and R9:** `integrity_checks.request_after_refusal(track, source)` for a finding without a Track-side workflow; `upload_history` for the
  file without a Track. Missing: an analysis job that takes over a strict identity already measured for the same file status.
- **FLAC-G:** the evidence list selects its candidates (*Older waveform*, *Waveform names no verified audio*, *copy of the cue points older*,
  *FLAC checksum not compared yet*). No action for them was added: today only *Reanalyze Track* writes a waveform, and it picks cue points.
