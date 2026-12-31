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
| of a Track, other audio | 1, waveform **and cue points of the earlier audio** left | **1**, both renewed, with a warning |
| new, whole file refused but its audio range verified | refused | accepted like a browser import; Media Review shows it |

"Unchanged" means the whole status of the file, change time included, and a waveform that verified the whole file.

The earlier way is kept, one strict decode and then the background analyzer, where the Category uses legacy analysis, for WAV and
AIFF (the analysis converts them) and while an update holds the analyzer.

**Replaced audio.** The Track keeps its id, its readiness, holds, rotation and history, as before. The cue-point authority treats
the audio as new media: calculated cue points are replaced, and those an operator had approved are set to *review* with their history.
The command warns, and an event is recorded. If nothing on record identifies the earlier audio, it is never assumed to be the same: with a
length that fits, the waveform is renewed, the cue points are kept and the command says so; with another length nothing is replaced, and the
command asks the operator to listen.

Unchanged: `--dry-run` reaches the same verdicts and writes nothing; `--category`; Media Upload History; a new Track is **not** ready
for air; a file that does not decode never creates or changes a Track, and an existing Track's file is then given an integrity check;
messages and exit status. The registration and the analysis are one database transaction, so an interrupted run leaves no half Track.

`sync_track_file` is unchanged: its callers replace files that are on the air, and each has to move to guarded publication by itself.

Tests: `library/tests/test_import_analysis.py`, `test_command_line_refusals.py`.
