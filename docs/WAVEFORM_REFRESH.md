# Refresh Waveform (roadmap 2.29, FLAC-G)

A refresh measures a Track's audio file again and replaces what the station knows about its audio. It is not Reanalyze Track.

| | Refresh Waveform | Reanalyze Track |
|---|---|---|
| Waveform, audio identity, file status, provenance, FLAC checksum and length | new | new |
| Cue In, Next Start, automatic Cue Out | never touched, also when unset | calculated, except protected ones |
| The other cue points, protection and approvals | never touched | kept |
| Track length, related artists | never touched | written |
| WAV or AIFF file | refused | converted to FLAC |
| Ready to Air, holds, details, schedule, audio file | never touched | never touched |

It always measures with D4-P, whatever backend the Category uses, because only D4-P identifies the audio strictly in one decode.

## What an operator sees

* **Track Detail**: the Refresh Waveform button, beside Reanalyze Track. Unsaved cue points on the page stay as they are.
* **Library Reconciliation, Integrity evidence**: for all Tracks the filters list, or for the selected ones.

If something does not fit, it is said and nothing is corrected:

* **The length contradicts the Track's** (the tolerance is that of `waveform_cache`): the earlier waveform is kept, since the new one
  could not be used with this Track. Reanalyze Track writes the new length, if the recording is the right one.
* **A cue point lies behind the end**, **a locked cue point was approved for other audio**, or **the audio is not that of the earlier
  waveform**: the new waveform is published and the difference is reported.
* **The audio does not decode**: the earlier waveform is kept. The inspector's answer is stored as an integrity check, so Media Review
  lists the Track, as after any failed analysis.

Refused from the start: a Track without its first complete analysis, a WAV or AIFF file, audio that another part of the system
manages, and a Track with an unfinished repair, replacement or split.

## How it runs

One Track is an ordinary analysis job (`TrackAnalysisJob.refresh_only`) with an operator's priority. It never takes the place of a complete
analysis, whose confirmed choices and request stay as they are:

| The complete analysis | What Refresh Waveform does |
|---|---|
| waits, or waits to be tried again | moves it up; it brings a new waveform, too |
| runs, or was interrupted while running | nothing; if it fails, it is tried again as what it was |
| has failed for good | refreshes the waveform; afterwards the job says *failed* again, for its own reason, and that the waveform was refreshed since |
| is asked for during or after the refresh | it takes the job over, or follows it |

A refresh of many Tracks does not answer a failed complete analysis either.

Many Tracks are a run of the census machinery (`IntegrityCensus.kind = "refresh"`): one file at a time, after all other work of the
analyzer, at the lowest processor and disk priority, within an allowance of files and minutes, resumable, and stopped by an update's
hold. There is one open run of either kind. Tracks whose waveform is current are passed over without reading audio, as are files
already found damaged. Nothing starts a refresh by itself.

## Safety

The decode is not repeated for the publication. Under the Track's row lock, the file must still have exactly the status it had
before the decode, change time included; the Track must still name it; no repair may have begun and no deck may have the Track loaded.
A Track on a deck waits. The new waveform replaces the old one atomically and is taken back if the database transaction fails.
If the playout engine's state cannot be read, a deck cannot be ruled out, so the refresh waits.

Code: `library/services/waveform_refresh.py`, `media_analysis.py` (the measurement), `integrity_census.py`, `analysis_worker.py`.
Tests: `library/tests/test_waveform_refresh.py`, `test_media_workflow_corrections.py`.
