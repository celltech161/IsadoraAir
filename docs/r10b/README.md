# R10-B: strict-first, format-aware D4-P. Investigation, prototype and design

Roadmap 2.29. Baseline r0181 `9f55f164a3889db553a3de9211958dfb47fe7d8a`. **This is the accepted investigation, as of commit
`512811006a299e3eea6eb8875505836df2033a80`.** What was built from it is in [IMPLEMENTATION.md](IMPLEMENTATION.md) and
[../RANGE_ANALYSIS.md](../RANGE_ANALYSIS.md). The prototype of the fallback was replaced by the production code; that commit has
it, with its scripts. The FLAC checksum (section 4) followed in its own phase, in another way than its prototype:
[FLAC_NATIVE.md](FLAC_NATIVE.md).

## Summary

1. **It works, with no new parser and no second policy.** When D4-P refuses a file, the accepted inspector runs, and its
   strict decode of the audio range is made by D4-P itself. Probe, waveform, envelope, identity and Cue Out table come from
   exactly the same bytes, and the inspector's own rules decide what the result is worth.
2. **All 22 rebuilt KOGR Lyrics3 failures** get the same waveform, Cue In, Next Start, Cue Out and PCM digest as their intact
   counterparts. In the generated corpus (83 files) 18 are range-verified and 30 are refused, each with the accepted
   inspector's answer. The other 35 pass today and give the same result as r0181.
3. **A clean file costs nothing more.** A refused one needs one extra decode, as today: r0181 already sends it to an integrity
   check afterwards, which decodes it twice more. If the fallback's report becomes that check, the total falls by one decode.
4. **The method must be in the identity, not beside it.** An extra label would be invisible to a process still running an older
   release, which would then trust the cache as strict (shown by a test). A new identity algorithm name makes every existing
   reader show the waveform and trust nothing from it.
5. **FLAC's MD5 can be computed in the existing single decode,** mono included, for 12 to 14% more CPU. Recommended as a
   separate small phase, because it changes the path of every clean FLAC.
6. **No migration.** Recommended restarts: Gunicorn only.

## 1. The contracts today (r0181)

| Part | Contract | For R10-B |
|---|---|---|
| `stereo_analysis.analyze` | one pinned file, any message refuses, no retry | unchanged; runs first |
| `audio_identity` | v1 digest of the whole file's strict decode | unchanged; a range gets another algorithm name |
| `media_integrity.inspect` | structure, strict decode of file and range, `flac -t`; reports only | becomes the fallback's judge |
| `integrity_checks` | after a final failure the same file is inspected once, in the same worker | can store the fallback's report instead of decoding again |
| `waveform_cache.validate` | *trusted* only with a v1 identity and an unchanged file witness; otherwise *displayable* at most | *trusted* keeps meaning strict |

**Who uses trust**, and what a range cache means to each:

| Consumer | An existing reader | Proposed |
|---|---|---|
| Track Detail, Console, Remote DJ waveforms | shown; Track Detail says "Audio check not supported" | own wording: "Audio verified, file has defects around it" |
| Reset Cue Points, category Update Cue Points | refused | allowed: the envelope is exact |
| `analyzed_since` (is a request already satisfied) | no | allowed |
| Marker approvals (`audio_revision`) | unknown audio | allowed under a separate form, `range:<digest>` |
| Automatic Cue Out detection | n/a | allowed: same decode |
| **Cue Out on air** (`playout_end`) | plays to the end of the file | unchanged at first (decision 3) |
| Scheduler, hour refill, Ready to Air | do not look at trust, waveform or cue points for eligibility | unchanged |
| Reconciliation, duplicate resolution, relink | no usable identity | unchanged: strict only |
| Guarded publication, imports, road reports, Weather, Active Messages, Aircheck | strict only; refused before publication | unchanged: R10-C |

Because eligibility is Ready to Air alone, giving a refused Track cue points does **not** admit it. A Track that is already Ready
to Air gets a correct length and Next Start, which changes when the next Track starts.

## 2. Verification schema and outcomes

`format_aware.Verification`. Independent fields; `outcome` only names the case for a job.

| Field | Values |
|---|---|
| `whole_file`, `whole_file_reason` | passed, refused, unanswered: the released D4-P on the file itself |
| `method` | strict_file, strict_audio_range, none |
| `completeness` | the inspector's five values. After a passed whole file **not_assessed**, never "complete" |
| `findings`, `audio_range`, `witness`, `decoder`, `inspector` | evidence and provenance; the inspector's version |
| `code`, `reason` | why there is no analysis (`analysis_jobs` codes) |
| `warning_candidate` | evidence for R10-C, not a decision |

| Outcome | When | Analysis | Job |
|---|---|---|---|
| strict_file | D4-P accepts the file | as today | completed, *verified* |
| strict_audio_range | refused; range strict; every other byte accounted for; no sign of missing audio | yes, separately labeled | completed, *range verified* |
| incomplete_or_damaged | evidence of missing or broken audio, an incomplete last MP3 frame included | **none** | failed at once |
| unproven | unidentified bytes, contradictions, or a format that is not parsed | none | failed at once |
| operational_failure | killed, missing or hanging tool, no time, changed file | none | existing bounded retries |

A fallback starts only after a refusal of the *content* (`undecodable`, `unreadable`, `no_audio`). An `inconsistent_length`
failure is not followed by one.

## 3. Prototype and results

`prototype/format_aware.py` runs the released code unmodified. Two temporary hooks replace module attributes: the range takes the
place of the file in every ffprobe and ffmpeg command, and D4-P's decode answers the inspector. In production these become a
`source` argument of `stereo_analysis.analyze` and a `strict` argument of `inspect`; the open descriptor is then shared.

| Files | Result |
|---|---|
| Generated corpus, 83 | 35 pass as in r0181 (same values); 18 range-verified; 16 damaged; 14 unproven. Same method, completeness and findings as the accepted inspector for every refused file |
| the 18 | 17 have the intact original's waveform, envelope, markers, tail and digest; 1 lacks a frame by construction (a known limit) |
| Files that D4-P decodes in two passes: mono 48 kHz and 22.05 kHz MP3, 6-channel FLAC | range-verified; identical to the intact files |
| KOGR's rebuilt Lyrics3 failures, 22 | all range-verified (2 complete, 20 no loss found); identical to the intact files in every value |
| KOGR files that pass today, 80 (24 FLAC, 24 MP3, 10 M4A, 6 MP2, 16 under 45 s) | identical to r0181 in every value |
| Decoder killed, missing or hanging, also only during the range decode | operational; nothing said about the file |
| File replaced or rewritten during the fallback | `source_changed`; nothing returned |
| Incomplete last frame | never analyzed |

**Playback.** GStreamer's output for 10 of the Lyrics3 files and 2 wrapped FLACs is sample for sample that of the intact files, and
for the one length compared it equals the identity's. So positions measured on the range are right on air.

## 4. FLAC checksum

A third branch of the same ffmpeg process writes the decoder's own samples, at native rate, channels and precision, to ffmpeg's
`md5` writer (`prototype/native_md5.py`). D4-P's existing outputs cannot serve: one is resampled, the other changes mono's level.

| Checked | Result |
|---|---|
| mono and stereo, 16 and 24 bit, 22.05 to 192 kHz (28 files) | equals STREAMINFO; `flac -t` agrees |
| 24 real KOGR FLACs, 16 bit stereo | equal; `flac -t` agrees; analysis unchanged |
| 8 and 32 bit; 3 and 6 channels (decoder only, outside D4-P's single decode) | equal |
| exchanged channels; wrong checksum (passes today) | noticed |
| missing checksum | recognized as absent |
| foreign tags, malformed artwork, through the range | equal |
| damaged or cut file | the decode fails, as today |
| **cut exactly between two frames** | **passes today**; the checksum notices, and so does STREAMINFO's sample count, for free |

The precision must be read from STREAMINFO: at 16 bit, a 24-bit file gives another digest. 12 and 20 bit were not tested (the
encoder here refuses them) and would be left to `flac -t`. FLACs outside the single decode would be, too.

**Recommendation: its own small phase after R10-B.** R10-B touches only refused files; this touches every clean FLAC, and it needs a
policy for files that pass today although their checksum is wrong. In the fallback, `flac -t` stays: it was accepted and works
without a checksum.

## 5. Cache and cue points

- **Identity:** `isadoraair-audio-range/v1:pcm_s32le:2ch:native-rate:sha256`, with the v1 way of computing the digest. The v1
  helpers `revision` and `same_audio` refuse it, so it can never pass for a strict identity, even with an equal digest.
- **Payload:** schema 3 as now, plus `verification` (method, range, completeness, finding codes, inspector version). An older
  reader can install, restore and show it, and answers *unverified*.
- **Reader:** `Verdict.trusted` stays strict. A new property, for example `measurable`, is true for strict and range caches, and only
  the consumers named in section 1 ask for it. A consumer that nobody reviewed therefore stays on the safe side.
- **Approvals:** `range:<digest>`. If the file later passes as a whole, its approvals count as made for other audio: ordinary
  analysis still keeps locked markers, and an automatic Cue Out is calculated again.
- **A failed attempt** writes nothing, as today: earlier waveform, markers and approvals stay.

## 6. R7 jobs

- **Opt-in:** only the background worker allows the fallback, by an argument to `analyze_one_track`. Synchronous publishers and
  imports stay strict until R10-C.
- **Success:** state completed with `result.outcome = "range_verified"`, its completeness and finding codes.
- **Failure:** the existing codes and classes. Content is final at once; operational failures keep their bounded retries.
- **One report, not two:** the fallback's report is stored as the Track's integrity check, so the automatic check is not run again.
- **Reuse:** a stored report may *spare* work: same file witness, same inspector version and "not range-verified" mean that the
  fallback is not repeated. It never *grants* anything: a positive answer is always decoded again, because the analysis needs the
  samples anyway. Reports of r0181 and earlier have no version and are not reused.
- **Reanalyze Track** always tries again.
- **Trap, avoided by design:** `_needs_another_look` compares a failed job's settings with today's. If the new method were recorded
  there, the first run after installation would reopen **every** failed job at both stations. It must be kept out of that
  comparison, as Cue Out's settings are, and a test must hold it there.

**Previously failed Tracks, later and separately authorized.** A command with a required limit that takes failed jobs whose integrity
check already says *strict_audio_range* for the unchanged file, and requests those Tracks behind all other work: 25 first, then a
review, then larger batches. Damaged and unproven files are not touched.

**Told apart better:** every ffprobe exit status above 0 is reported today as an unreadable file. `prototype/probe_failure.py`
separates a program that cannot start (126, 127), and the operating system's own error texts, from FFmpeg's "Invalid data". An
unknown text stays *unreadable*. It is a small change in `audio_identity` and `stereo_analysis`.

## 7. Performance

KOGR (i7-8700), low priority, files cached. Seconds, median of 3; long files once. *Programs*: ffprobe + ffmpeg.

| File | r0181 D4-P: wall / CPU | Prototype: wall / CPU | Programs |
|---|---|---|---|
| 4-min FLAC, clean | 0.29 / 0.69 | 0.28 / 0.67 | 1 + 1 |
| 8-min MP3, clean | 0.68 / 2.16 | 0.68 / 2.17 | 1 + 1 |
| 120-min FLAC, clean | 7.9 / 23.4 | 8.1 / 23.7 | 1 + 1 |
| MP3 with Lyrics3 | 0.32 / 0.89, refused | 0.66 / 1.83 | 2 + 2 |
| 4-min FLAC, wrapped | 0.29 / 0.68, refused | 0.84 / 1.63 | 2 + 2, `flac -t` |
| Damaged MP3 | 0.20 / 0.49, refused | 0.41 / 0.99, refused | 2 + 2 |
| 60-min MP2 with Lyrics3 | 4.7 / 16.2, refused | 9.7 / 32.9 | 2 + 2 |
| 120-min FLAC, wrapped | 8.0 / 23.6, refused | 23.2 / 54.3 | 2 + 2, `flac -t` |

- **Compared with today:** r0181's refusal is followed by an inspection (0.71 s for the Lyrics3 file, 0.44 s for the damaged one).
  Refusal plus inspection is 1.03 s and 0.64 s; the prototype needs 0.66 s and 0.41 s and gives the same report.
- **Peak memory** of the largest process: 88 MB for the clean 4-minute FLAC with either, and at most 125 MB. **Temporary files:** none.
- **MD5 branch:** 0.69 to 0.77 s CPU for 4 minutes, 23.4 to 26.7 s for 120; no measurable wall time.
- **WRJE was not measured.** Its R10-A median was 0.97 s per refused file, about twice KOGR's.

## 8. Unresolved, and rejected

**Unresolved**

- What WRJE's 2,173 failures are. r0181 has probably inspected many already; the command below counts the answers without decoding.
- An incomplete last frame stays *incomplete_or_damaged*. No new evidence was found for a salvage policy, and none is proposed.
- *No loss found* is weaker than *complete*: 20 of the 22 real files do not state their length.
- A single missing MP3 frame, and changed bytes inside one, cannot be detected without a checksum.
- AAC and WAV structure is not parsed, so refused M4A and WAV files stay refused. So do unknown bytes after a whole FLAC.
- Files with several audio streams were not tested through the range.

**Rejected**

| Alternative | Why |
|---|---|
| tolerant decode after a refusal | exit status 0 for damaged files, up to half the audio missing |
| a label beside the v1 identity | older processes would trust it as strict |
| a new cache schema version or envelope method | older readers would not even show the waveform |
| inspecting first | costs every clean file |
| passing the inspector's decode to D4-P | it is the other way round: D4-P's decode serves the inspector, with nothing repeated |
| a new job state or database table | the existing JSON fields hold it |

## 9. Proposed implementation

| Change | Where |
|---|---|
| `source` for D4-P; the fallback; the range identity | `stereo_analysis`, `media_integrity`, `audio_identity` |
| opt-in, `verification` in the payload | `analyze_tracks`, `analysis_worker` |
| `measurable`, approvals, wording | `waveform_cache`, `cue_markers` callers, `views`, Track Detail |
| report reuse, `range_verified`, excluded from the reopening comparison | `analysis_jobs`, `integrity_checks` |
| clearer ffprobe failures | `audio_identity`, `stereo_analysis` |

- **Migration:** none. **Dependencies, units, static files, protected updater:** none.
- **Restart:** Gunicorn. The background worker starts fresh each time. The engine, Active Message worker and Aircheck recorder do
  not use the fallback, and read a range cache as unverified. If decision 3 is "yes", the engine must restart, too.
- **Order within the release:** the new reader before any new cache. Holding the analyzer during the update, as in every guide, does it.

**Risks:** a consumer switched to `measurable` by mistake (tests per consumer); an unintended mass reopening (section 6); different
wording on Track Detail for files that were simply "failed" before. Going back to r0181 would leave range caches shown but unverified.

## 10. Decisions wanted

1. **The new identity algorithm and `range:` approvals** as in section 5. Recommended: yes.
2. **Repick and marker approvals on range caches.** Recommended: yes; the measurement is exact.
3. **Cue Out on air for range-verified Tracks.** Recommended: not in this release. Until then they play to the end of the file. It needs
   an engine restart and is better decided with admission in R10-C.
4. **Is *no loss found* enough** for range analysis (not for admission)? Recommended: yes, as the accepted inspector does.
5. **FLAC checksum as a separate phase,** at first as a finding only. Recommended: yes.
6. **Bounded remediation of failed Tracks** after acceptance, as in section 6. Recommended: yes, separately authorized.

**For R10-C:** `warning_candidate` is true if the outcome is strict_audio_range and completeness is *complete* or *no loss found*. Which
producers may admit such a file, and with what warning, is not decided here.

## WRJE: optional, read-only

Counts only: no decoding, no titles, no paths.

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' nice -n 19 ./venv/bin/python -B manage.py shell -v 0 <<'EOF'
from collections import Counter
from library.models import TrackAnalysisJob, TrackIntegrityCheck
print("jobs", sorted(Counter(TrackAnalysisJob.objects.values_list("state", "error_code")).items()))
failed = dict(TrackAnalysisJob.objects.filter(state="failed").values_list("track_id", "error_code"))
count = Counter({"failed, not checked yet": len(failed)})
for track, state, report in TrackIntegrityCheck.objects.filter(track_id__in=failed).values_list("track_id", "state", "report").iterator(500):
    if state != "done": continue
    count["failed, not checked yet"] -= 1
    last = ", only the last frame incomplete" if report.get("only_last_frame") else ""
    count[f"{failed[track]}: {report.get('kind')}, {report.get('status')}, method {report.get('method')}, {report.get('completeness')}{last}"] += 1
for name, number in count.most_common(): print(number, name)
EOF
```

## Reproducing

At the commit named above. The scripts here now measure the production code; see [IMPLEMENTATION.md](IMPLEMENTATION.md).

Evidence at KOGR, not committed: `/home/jreed/isadoraair-r10b-evidence/` (files named PRIVATE contain library paths).
