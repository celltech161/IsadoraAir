# R10-C and R10-D, r0187: recurring deliveries, the incomplete last frame, qualification

Behaviour for operators and producers: [DELIVERY_ADMISSION.md](../DELIVERY_ADMISSION.md), [RANGE_ANALYSIS.md](../RANGE_ANALYSIS.md). This page holds
the audit, the reasons, the qualification matrix, the installation and what stays open.

## 1. Parts

| | Where |
|---|---|
| Admission, one fresh copy, kept refusals | `library/services/deliveries.py`; `publish_media`; `RecurringDelivery`, three columns on `MediaAdmissionConfig` |
| Publication without a waveform, its journal flag and recovery | `media_publication.py`, two lines in `sync_track_file.py` |
| Incomplete last MP3 frame | `media_integrity.py`, `range_analysis.py`, `audio_identity.py`, `waveform_cache.py` |
| Pages | Media review *Refused deliveries*; Track Detail wording; `/api/deliveries/refused/…` |
| Import page: any number of files | `import.html` (`65b60fd5`), requests of at most 25 files or 200 MB, one after another |
| **Companion:** syndicated-ingest, branch `engineering/delivery-admission` | `lib/delivery.py` and every downloading script |

Migration `library.0118_recurring_deliveries`: one new table, three nullable columns. No authorization file is needed.

## 2. Producer audit

"Fresh copy" is the new single repetition. The download retries that a script had stay as they are and are for failed transfers only.

| Producer | Audio and check before r0187 | Fresh copy | Formats | Changed |
|---|---|---|---|---|
| KIN (hourly) | trimmed, converted to MP3; own length check | yes, shared with KIN's own check: two downloads at most | source's 32, 44.1 or 48 kHz kept, else 44.1; mono sum as before; WAV of any depth | yes |
| Enhanced Sessions | re-edited to FLAC; own strict check of the result | yes, before the edit | the mix is 44.1 kHz stereo: several sources | yes |
| Shows on the PRX engine: 105 Live, Classic Hip-Hop, Folk Alley, Green Lady, High Country Celtic, Soulsations, Strange Currency, Travelers | segments as downloaded, all or none | yes, per segment and promo | as delivered | engine |
| Anjunachill, Dreamscape, FSN, Warrior, 105 Live and Green Lady (old), BirdNote | as downloaded | yes. BirdNote fetches its month again | as delivered; Warrior took only one kind of MP3 header | yes |
| Floyd, Acoustic Café, Big Picture Science, Grateful Dead Hour, Retro Cocktail Hour | segments as downloaded or converted, plus an edited promo | yes, both | conversions keep the source's rate and channels; promo mixes fixed | yes |
| A Moment of Science, Academic Minute, Innovation Now, Democracy Now, Ask a Kansan | converted | yes, before the conversion | source's rate and channels kept; were forced to 44.1 kHz stereo | yes |
| Kansas News Service | many stories in one program | yes, per story. A story that stays bad is left out, named, and tried next run | the program mix is 44.1 kHz stereo | yes |
| MITD | cut from the station's own archive | no: nothing to download | archive's own | no |
| OGRemote uploads | processed; a failure leaves the upload pending | its poll downloads and processes a failed one again within a minute. **The upload itself is not inspected** | own 48 kHz stereo process | no: maintenance only until iPortal |
| OGRemote Urgent PA | own stage, last-good and acknowledgement | as before | MP3 only | no |
| Weather, temperature, KanDrive, WX alerts | generated here, strict (`publish_weather_asset`, `media_publication`) | no: the next scheduled run generates anew, alerts have their own rules | own | no |
| Announcements, Active Messages, Kokoro and dedication intros | generated or uploaded once, strict | no: repeating could announce twice | own | no |
| Manual Aircheck, scheduled recording | recorded once | impossible | native | no |
| `sync_track_file` by hand | strict; the file is already in place | no | any | no |

**Cursors and acknowledgements.** All scripts save their state after the publication, with one exception that the audit found: **Grateful Dead Hour moved on after a refusal.** It now tries
an unpublished episode again, or takes a newer one that is out.

**An extra decode** is needed only where a script edits its download, because its finished file is clean whatever it was made from. Files that are
published as downloaded are judged from the analysis they get anyway.

## 3. Decisions for the reviewer

1. **Only producers that say so take part.** Weather, alerts, spoken audio and repair stay strict, and so do the scripts installed today.
2. **Unknown extent is accepted, prominently.** "The decoder reported errors" alone is no evidence of substantial damage. Such audio gets no waveform.
3. **Frame counts** (corrected in review). Only a deficit against a credible count is missing audio; the count is not credible if all bytes stated beside it are there. Surplus frames are a warning.
4. **No "publish anyway".** A refused file never becomes a Track by a click; running the delivery again or Replace on Track Detail does it with all checks.
5. **Cue Out of an incomplete last frame is used on air**, after the measurements in RANGE_ANALYSIS.md. The alternative, ending by itself, would lose a
   correct marker for a defect of at most 26 ms after it.
6. **Rejected for the last frame:** cutting it off, padding or converting the file; taking the decoder's error text as proof; treating the result as an ordinary range (older releases and consumers
   would have trusted it).

Consumers of identities and waveforms: `Verdict.trusted` stays false for both range classes, so publication, relink, duplicates, reconciliation and repair refuse them.
The users of `measurable` are listed in RANGE_ANALYSIS.md, and a test fails if another module joins. A tag edit keeps the class only by a new analysis of the same frames.

### Corrections after the review of `14fe46b2`

| Finding | Before | Now |
|---|---|---|
| B1 limit | open records could exceed it; producers could, together; a failed deletion counted as freed | room is reserved under one lock before copying; open files count and stay; what cannot be deleted stays counted and is reported |
| B2 finished files | only the strict decode, whatever the source was | length, checksum and structure too, from the measurements at hand; refused without another download |
| B2 tokens | good for any file | bound to the named files, each once; `evidence.published` and `evidence.refused` record what became of each |
| B2 failed inspection | looked like "nothing found" | its own finding: published if it plays, with a warning; refused under strict |
| B3 messages | the scripts said SUCCESS | `outcome` and `findings` in the answer; all 20 mail functions and the PRX shows use them |
| B3 repeats | decoder words with memory addresses defeated the once-a-day rule; events with one title were merged | compared by finding; one event for each delivery |

## 4. Qualification matrix (R10-D)

Evidence: **S** seen at a station in an earlier release, **T** automated and repeated for this candidate, **N** new in this release.

| Area | Evidence | Still to be seen at a station |
|---|---|---|
| Browser import, Contributor upload | S; T: import and upload authorization; N: 25, 75, 99, 100, 101 files, failed group, lost connection, one request at a time | one batch above 100 files, in the operator's Firefox |
| Command-line import | T: `test_import_songs_hardening_r0131` | no |
| CD ingestion | S earlier releases; unchanged, **not repeated** | no |
| Syndicated deliveries | S strict publication; T: publication, recovery; N: the 17 cases below, helper and real scripts against the real command | **every changed script's first natural run** |
| OGRemote, Urgent PA; iPortal | S 2026-12-22; unchanged, not repeated. iPortal has no ingest here yet | a natural upload |
| Weather, KanDrive | S daily; T: publication and FLAC tests | no |
| Announcements, Active Messages, Kokoro | S; T: publication, concurrency, renderer | no |
| Manual Aircheck, scheduled recording | S; T: `test_release_d_files` | no |
| Media review, approval | S r0184 to r0186; T; Chromium | refused delivery, if one happens |
| Holds on air | S r0185; T; N: delivery to a held Track | no |
| Repair, replacement, originals | T; Chromium | KOGR and WRJE acceptance of r0186, if still open |
| Waveform and cue-point consumers | T; N: incomplete last frame against its intact original | Reanalyze one such Track at WRJE |
| Analysis jobs, retries, recovery | S; T | no |
| Cue Out, strict and range, EOS | S; T; N: two real decks with cut CBR and VBR files | one such Track on air |

| Case of the workorder | Test |
|---|---|
| 1 clean, no second download | `test_deliveries`, `tests/test_fetch_again.py`, station run |
| 2, 3, 4 minor finding: then clean; again; strict policy | `test_deliveries`; station run (Warrior) |
| 5, 6 damage: then clean; again, previous audio unchanged byte for byte | `test_deliveries`; station run (Warrior, KIN) |
| 7 GStreamer refuses · 8 second download fails · 9 fault of the system | `test_deliveries`; 8 also in the station run |
| 10, 11 other rates, channels, depths; KIN | `test_deliveries`; station run: KIN with 32, 44.1, 48 kHz, mono, stereo, 16 and 24 bit |
| 12 held Track · 14 interrupted publication · 15 keeping and cleaning up · 16 messages · 17 no old Cue Out | `test_deliveries` |
| 13 several parts, no early state | `test_deliveries`; `tests/test_delivery.py` (Grateful Dead, RCH, Big Picture Science, PRX) |

"Station run" is `tests/station/run.sh` of the companion: its real helper, KIN and Warrior against the real command and database in the sandbox, only the network replaced.
It found that a **WAV cut between two samples** passed every check; since then a WAV is compared with its header.

## 5. Measurements

KOGR's host, low priority, other tests running, generated audio, one run each. WRJE was not measured.

| | Clean, wall (CPU) | Decoders | Last frame cut, wall (CPU) | Decoders |
|---|---|---|---|---|
| Analysis or publication, MP3 4 min | 1.4 s (2.9 s) | 2 | 1.8 s (3.2 s) | 3 |
| Analysis or publication, MP3 58 min | 14.0 s (27 s) | 2 | 20.8 s (40 s) | 3 |
| Check of a download before an edit, 4 min | 0.7 s (1.1 s) | 1 | 1.8 s (3.2 s) | 3 |
| Check of a download before an edit, 58 min | 8.2 s (14 s) | 1 | 19.5 s (37 s) | 3 |

- **Clean, published as downloaded: no additional download, decoder or read.** A clean show that is edited costs the third or fourth row, clean column, more.
- **With a finding:** one more download, and each copy costs the right column. Then GStreamer plays the file once, if the policy may accept it.
- **Disk:** the refused file is copied once and kept within the limits; 2,000 MB hold about twenty hour-long 192 kbit/s MP3s.

## 6. Installing, when it is released

Restarts: **Gunicorn and the audio engine.** The engine finishes interrupted publications and reads the new class for Cue Out; an older one would refuse to open a Track after an interrupted
publication without a waveform, and would play a cut MP3 to its end. The Active Message worker and the recorder publish strictly, and the changed modules work beside older ones: no restart.

1. As always: stop `isadoraair-analyze.path` and `.timer`, confirm that `isadoraair-analyze.service` is inactive, install, start both again.
2. Nothing changes yet for deliveries: the installed scripts do not use the new options.
3. **Then** the companion at KOGR, with its own approval: between two runs, fast-forward `main` and the live checkout of syndicated-ingest from `c3f97d81`. No service, timer
   or package changes. In the other order nothing breaks on air, but every delivery is refused with "these scripts need r0187".
4. WRJE's own scripts were not looked at. They stay strict until somebody gives them the new helper.

**Afterwards:** *Media Review and Admission* shows *Prefer playable fresh audio*, 14 days, 2,000 MB. Media review shows *Refused deliveries (0)*. Reanalyze one Track whose only finding is the last frame: waveform,
cue points, still *Needs Review*, Ready to Air unchanged. Upload more than 100 files. Then watch the first natural run of each kind: KIN (hourly), a PRX show, a converted show, Kansas news, Enhanced Sessions (Friday 12:31).

**If something is wrong:** *Require strict verification* ends the acceptance of findings at once. The companion can go back to `c3f97d81`, which works with r0187. A fault of IsadoraAir is corrected by a new release;
do not check out an older one or reverse the migration.

## 7. Limits and what stays open

- Limits of the checks: [DELIVERY_ADMISSION.md](../DELIVERY_ADMISSION.md), "Limits".
- OGRemote uploads are not inspected before processing. A damaged upload can still become clean, wrong audio. For iPortal.
- A KIN hour with a lasting finding is downloaded twice in each run.
- A Contributor who uploads more than 25 files causes one message per group.
- Firefox and WRJE's disk were not tested. No real power failure was tested.

## 8. Roadmap wording

- **Retire** R10-C and R10-D with the release, after the first natural deliveries. FLAC-J "refused deliveries, critical alert": done.
- **Carry forward:** age limits per category (Bucket 3); persistent import results; FLAC-G; FLAC mismatch index and reconciliation evidence; library census; tags in Bulk Edit; Bit Rate;
  R8/R9; Extended and Deep tiers. Legacy retirement needs R10-D and no category on Legacy.
- **New, for iPortal:** inspect an upload before it is processed, with one fresh download.
- **Needs its own authorization:** reanalyzing WRJE's Tracks whose only finding is the last frame.
