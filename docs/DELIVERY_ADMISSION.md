# Recurring deliveries with an integrity finding

A recurring program keeps one file name and one Track, so each delivery replaces audio that finished logs already use. A delivery that
decodes strictly is published as always. This page is about the others. Since r0187.

**Prefer fresh, playable programming over stale, technically perfect programming, unless there is evidence of substantial damage or the
recording cannot be played.**

## What happens

1. A first copy with a finding of **any** kind is never published. The producer is told to download the same episode again, **once**.
2. The second copy is checked by itself. If it is clean it is published, and Recent Events notes the recovery. No alarm.
3. If it has a finding, too, this table decides. If it cannot be downloaded, nothing is published.

| Finding on the second copy | Prefer playable (default) | Require strict | Message |
|---|---|---|---|
| none | publish | publish | event only |
| foreign or unusual data around audio that was verified (Lyrics3, tags, artwork) | publish if it plays | refuse | Warning |
| only the last MP3 frame is incomplete | publish if it plays | refuse | Warning, prominent |
| FLAC checksum differs or the FLAC is longer than stated; all of it decodes | publish if it plays | refuse | Warning, prominent |
| the decoder reports errors, and how much they affect is not known | publish if it plays | refuse | Warning, prominent |
| audio is missing or damaged: frames missing or undecodable, shorter than stated, empty, not audio | refuse | refuse | Critical |
| the on-air decoder (GStreamer) refuses it | refuse | refuse | Critical |
| it could not be checked: a program was killed, no memory, time limit | refuse | refuse | Critical, says it is no finding about the file |
| the fresh copy could not be downloaded | refuse | refuse | Critical |

"Refuse" always means: the previous audio, its cue points and its waveform stay exactly as they were. All segments of an episode are
published together or not at all.

**The setting** is in Django Admin, *Media Review and Admission*, *Recurring deliveries*. It is read for each delivery; no restart. It has no
influence on Tracks in the Library, on imports or on an operator's review.

## Messages

| | Recent Events | E-mail |
|---|---|---|
| Clean delivery | as before | none |
| Clean after a fresh copy | recovery, with the first finding | none |
| Published with findings | warning | **DELIVERED WITH FINDINGS**; the same finding for the same program at most once a day |
| Refused; download failed; could not be checked | critical, each with its own reason | critical, with the audio that stays in service |
| First good delivery after a refusal | recovery | as for every failed publication |

A refusal names the Track in service and, if IsadoraAir published exactly this file itself and still has that record, when and how long ago. Otherwise it
says nothing about the age. File dates, analysis dates and tags are never used for it. The scripts' own messages go on as before.

## Refused files

They are kept in the Library's private control folder, beside the publication journal: no Track, no category, no public address. Nothing can
schedule or play them. **Library Reconciliation, Media review, Refused deliveries** shows program, segments, time, reason, findings of both copies and the
on-air decoder's answer, and plays, downloads or deletes the file. It needs `library.manage_tracks`.

| Setting | Default | |
|---|---|---|
| Keep refused deliveries (days) | 14 | 0 keeps none |
| Keep refused deliveries (MB in all) | 2,000 | the oldest go first; a larger delivery is not kept |

At least 1 GB must stay free on the disk, otherwise the file is not kept and the entry says so. The entry itself stays. A later good delivery is
noted on it. The background analyzer cleans up. There is no "publish anyway": run the delivery again, or replace the file on Track Detail.

## Audio that plays but could not be verified

Verified audio inside a file with foreign data, or before an incomplete last frame, has a waveform and calculated cue points
([RANGE_ANALYSIS.md](RANGE_ANALYSIS.md)). A FLAC with a wrong checksum decodes strictly and has them, too. If the decoder reported errors of unknown
extent, nothing was verified: the Track gets **no waveform and no calculated cue points**. It starts at its beginning and plays to its end.
Locked cue points follow the usual rule for new audio. An automatic Cue Out never survives a change of audio.

A hold stays. The new file is published, the Track stays held and not ready. Audio that is loaded or playing is not interrupted.

## Limits

- Playing is not completeness. A recording that was cut between two frames and carries no length looks whole.
- An MP3 whose encoder's frame count is no longer true, because a provider inserted or removed audio without correcting it, looks as if audio were
  missing. It is refused after the second copy. If a provider does that regularly, tell us; there is no setting that ignores it.
- Bytes changed inside a frame without breaking it are not detected. Neither is a wrong or silent episode.
- A WAV is compared with the length in its header, unless that was never filled in.
- The finding is about the download. A producer that edits its download has it checked first (`--check`); its own finished file must then be
  strictly clean.

## For producers

`manage.py publish_media --item SOURCE DEST [--item …] --program NAME`

| Option | |
|---|---|
| `--fetch-again` | I can download again. Without it the command is as strict as before r0187 |
| `--check` | judge the sources, publish nothing |
| `--delivery TOKEN` | the second attempt, or the publication of what was checked |
| `--fetch-failed REASON` | the fresh copy could not be had |

A failure prints one line of JSON last. `code` is `fetch_again` (download the files numbered in `items`, call again with `delivery`), `integrity`,
`playback`, `strict_policy`, `retrieval`, `operational` or one of the older ones. `items` names the files that must not be used. A producer that never comes back is
closed after six hours as refused. `syndicated-ingest/lib/delivery.py` does all of this for the scripts.

Code: `library/services/deliveries.py`; publication, journal and recovery stay in `media_publication.py`.
