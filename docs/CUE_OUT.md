# Automatic Cue Out

Roadmap 2.29. Analysis can set a Track's **Cue Out** where the final silence of its audio begins.

By itself the marker is information: a Track plays to the end of its file unless the station has switched on
[playout](#playout) as well.

## Settings

| Setting | Where | Values |
|---|---|---|
| Automatic Cue Out | Django admin, Analysis Configuration | **Off** (default), Digital silence only, Below threshold |
| Cue Out Threshold (dBFS) | same | -90 by default, -110 to -60 |
| Automatic Cue Out | Categories, Edit (and admin) | Global default, Off, Digital silence only, Below threshold |
| Cue Out Threshold (dBFS) | same | empty = global default |

Mode and threshold are inherited independently. The threshold counts only in Below threshold mode. A fraction such as -89.5
uses the next quieter whole level.

**Changing a setting moves no marker.** It applies when a Track is next analyzed, or at once with **Update Cue Points**
(Categories) or **Reset Cue Points** (Track Detail), which recalculate from the saved analysis without decoding. A Track last
analyzed before this release has no measurement of its ending: its Cue Out stays as it is and the page says it needs
**Reanalyze Track** (or Reanalyze All Tracks for a category).

## What is detected

The last frame in which either channel's **sample peak** is above the level, plus 50 ms. So:

- a pause, a false ending or hidden material is never cut: only what follows the *last* sound counts;
- one late click above the level moves the Cue Out behind it;
- fades and reverb are kept down to the level;
- digital silence means samples of exactly zero; dithered silence is not digital silence. One 16-bit step is -90.3 dBFS, so
  -90 is just above 16-bit dither of one step.

There is no Cue Out if less than 0.5 s would be removed, if the whole file is below the level, for more than two channels, or
for a file with several audio streams. Mono is measured at its own level (ffmpeg's conversion to stereo lowers it by 3 dB; see also
"Mono" in ANALYSIS_WINDOWS.md).

It is measured on the full-rate decoded audio that D4-P already produces for the audio identity: no further decode. The
4410 Hz waveform stream cannot answer the question; it does not contain anything above about 2 kHz. Legacy analysis measures
nothing and never sets a Cue Out.

## Marker rules

| Situation | Result |
|---|---|
| analysis finds an ending | an unlocked Cue Out, shown as **Auto** |
| analysis finds the position the Track already has | nothing, if it is recorded as calculated from this audio. Otherwise (other audio before, or a value an operator unlocked) it becomes **Auto** for this audio |
| analysis finds none, or the setting is Off | an earlier *automatic* Cue Out is cleared. One an operator typed and unlocked stays |
| the saved analysis cannot answer | unchanged |
| locked, approved or historical value | kept |
| Cue Out empty and locked (**plays to end**) | kept empty. Set it with **Lock to end**, or by clearing the field and saving |
| another cue point lies later | the automatic Cue Out moves to it, or is cleared if less than 0.5 s would remain |
| an operator sets Next Start (or another marker) behind an automatic Cue Out | the edit is accepted and the Cue Out gives way |
| the audio is replaced | an automatic Cue Out never carries over. A protected one stays and is marked for **review** |
| analysis or publication fails | marker, waveform and audio stay as they were |

After giving way, a Cue Out stays there until the next analysis or recalculation.

"Plays to end" is a decision about the Track, not about one recording, so it survives new audio. For replaced audio, a
protected Cue Out awaiting review does not stop the new Next Start from being stored, even if that lies behind it.

## Playout

The engine can end a Track at its Cue Out instead of the end of its file. That has its own setting, **off by default**, apart
from the settings above, which only decide whether analysis *writes* Cue Outs: **Cue Out playout** in Django Admin >
Analysis Configuration.

| Choice | Effect |
|---|---|
| Follow legacy configuration (default) | `PLAYOUT_CUE_OUT_ENABLED` in the station's `.env`, read when the engine starts |
| Enabled / Disabled | that, whatever `.env` says |

The engine reads the setting once for each Track it loads, so a change needs no restart. A Track that is already on a deck
ends as planned, also after a seek, pause or resume; after an engine restart a resumed Track goes by the setting at that
time. If the setting cannot be read, the engine keeps the last answer. No marker, waveform or file changes either way, and
nothing is analyzed again.

`engine_state.json` shows what the engine last read (`cue_out_playout`, `cue_out_playout_source`) and where each deck will
end (`cue_out`); the Admin page shows the first two as well.

At Cue Out the deck finishes exactly as at the end of its file: same completion, same next step, deck free. The segment
records `cue_out` as its reason. Cue In, Next Start and Cue Out stay independent: Next Start alone decides when the following
item starts; without one, it starts at Cue Out.

A Track plays to the end of its **file** when

- it has no Cue Out, or is locked to the end;
- an automatic Cue Out is not proven to be from the present file (trusted waveform, same file witness, same audio);
- an approved one is awaiting review, or was approved for audio that the present file is not proven to be;
- it contradicts another cue point or the length of the file, or lies before the Next Start the engine has queued;
- it was calculated or approved on audio verified only as a range of its file ([RANGE_ANALYSIS.md](RANGE_ANALYSIS.md)); its page
  says so. A Cue Out that an operator locked before the audio was ever identified keeps working;
- the operator seeks more than 0.5 s behind it;
- the deck was started by a seek, resume or restart and the file is not FLAC, WAV or M4A: positions in the others are not
  exact then;
- anything goes wrong while reading it.

`library/services/playout_end.py` decides this once per deck, while the file is opened under the publication locks.

## Saved form

The waveform cache gains `tail`:

```json
{"version": 1, "audio_sha256": "...", "source_channels": 2, "last_frames": [silence, -110, "...", -60]}
```

`last_frames` holds 52 positions: the number of frames up to and including the last one above each level. `audio_sha256` is
the decoded-audio identity it was measured on; a table for other audio, of another version or malformed is not used. Older
caches without `tail` remain valid. Older releases ignore it.

`library/services/cue_out.py` holds the scan, the settings and the proposal. `library/services/cue_markers.py` decides what is
written ([CUE_MARKERS.md](CUE_MARKERS.md)).

## Analysis jobs

A job records the Cue Out setting and detector version unless the setting is Off. A pending request counts as answered by
another analysis only if that analysis measured the ending with this detector version and its Track already has the Cue Out
that the requested settings give. Changing a Cue Out setting does not by itself reopen a failed job: the file would fail
to decode again.
