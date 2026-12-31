# One decode for admission and analysis (roadmap 2.29, R9)

`library/services/media_analysis.py` reads a file once with D4-P and answers everything that needs its audio: strict decoding, audio
identity, length, waveform, final silence, a FLAC's own checksum and, for a file refused as a whole, whether its audio range can be
verified and what the inspector found. `apply` gives a Track what was measured if the file is still exactly the same one, change
time included. It is used by the import command, the registration of unregistered files and Refresh Waveform. Publications
(deliveries, repairs, splits, conversions) measure their own staged copy in `media_publication`, as before.

The decisions stay apart. A verified range is never treated as a verified file; proofs that two files are equal still need the whole
file. Nothing here says that a recording is complete, that GStreamer can play it, or that a Track may be aired.

## `import_songs`

With D4-P analysis for the Category:

| File | Full decodes before | Now |
|---|---|---|
| new, clean | 2 (command, then background analyzer) | **1**; the Track is complete when the command ends |
| of a Track, unchanged since its waveform was made | 1 | **0** |
| of a Track, only its tags changed | 1, waveform left outdated | **1**, waveform renewed, cue points and length kept |
| of a Track, other audio | 1, waveform **and cue points of the earlier audio** left | **1**, both renewed; Media Review, not Ready to Air |
| whole file refused, also if its audio range could be verified | refused | refused, unchanged |

"Unchanged" means the whole status of the file, change time included, and a waveform that verified the whole file.

**Admission is strict, as it always was in this command.** The whole file must decode. That the audio *inside* a file could be verified is
another question, which the background analyzer answers for Tracks that exist. If the analysis fails for a reason that says nothing about
the decoding, the strict decode alone decides, and the analysis is left to the background.

**The analyzer's lock.** Analyzing here is the analyzer's work, so the command takes the same process-lifetime file lock as the background analyzer,
one file at a time: an update or the analyzer gets in between two files. The lock is no database lock, so a new database connection does
not release it, and `media_analysis.apply` refuses to run without it. If an update holds the analyzer, or another one is at work, the files
are still validated as strictly and registered, and the background analyzer does the rest later. Without the lock the command never
analyzes, even if a file or its waveform changes while it is looked at, and neither does `--dry-run`. If an existing Track's waveform is not that of its
file any more, a refresh is requested behind all other work; it keeps the cue points.

The earlier way is kept, one strict decode and then the background analyzer, where the Category uses legacy analysis, for WAV and
AIFF (the analysis converts them) and while the lock is not to be had.

**Requests of others.** The import answers what was asked automatically before it began. An operator's waiting request, with its confirmed
choices, and any request made meanwhile stay for the background analyzer.

**Replaced audio.** The decoded audio decides, never the file's date or tags:

| The file of a Track | Cue points | Ready to Air | Media Review |
|---|---|---|---|
| same audio, other tags | kept, approvals too | kept | nothing |
| proven to be other audio | calculated again; approved ones go to *review* | **taken away** | *The file holds other audio than this Track had* |
| no record of the earlier audio, and another length | calculated again; approved ones go to *review* | **taken away** | the same |
| no record of the earlier audio, the length fits | kept, waveform renewed | kept | *Whether it is still the same audio is not known* |

An approval was given for the audio somebody heard, so it does not pass to other audio. Taking Ready to Air away keeps the Track from being chosen
or approved unheard; a deck that has it loaded plays on, and a place in a playlist that is built already is not removed. The last row
stays on air because it is no evidence of a change: older waveforms name no audio, and withdrawing them all after a tag
edit of many files could empty a rotation. Both findings stay until an operator accepts, holds or replaces the file, and other audio can only be accepted once it has been analyzed completely
([MEDIA_REVIEW.md](MEDIA_REVIEW.md)); no analysis settles them,
because none knows which recording was meant. The same audio is not reported twice. Without the analyzer's lock the comparison is the same, and
the new audio is analyzed *as new audio* later. This is recorded in `TrackAnalysisJob.outstanding`.

Unchanged: `--dry-run` reaches the same verdicts and writes nothing; `--category`; Media Upload History; a new Track is **not** ready
for air; a file that does not decode never creates or changes a Track, and an existing Track's file is then given an integrity check;
exit status. The registration and the analysis are one database transaction, and if that fails as a whole the earlier waveform is put back, so an
interrupted run leaves no half Track.

`sync_track_file` is unchanged: its callers replace files that are on the air, and each has to move to guarded publication by itself.

Tests: `library/tests/test_import_analysis.py`, `test_media_workflow_corrections.py`, `test_command_line_refusals.py`.
