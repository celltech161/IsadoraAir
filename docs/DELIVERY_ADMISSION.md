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
| the header states another length than the file has, but nothing is missing (see Limits) | publish if it plays | refuse | Warning |
| only the last MP3 frame is incomplete | publish if it plays | refuse | Warning, prominent |
| FLAC checksum differs or the FLAC is longer than stated; all of it decodes | publish if it plays | refuse | Warning, prominent |
| the decoder reports errors, and how much they affect is not known | publish if it plays | refuse | Warning, prominent |
| all of it decodes, but the file could not be inspected for missing audio | publish if it plays; no other copy is asked for | refuse | Warning |
| audio is missing or damaged: frames missing or undecodable, shorter than stated, empty, not audio | refuse | refuse | Critical |
| the on-air decoder (GStreamer) refuses it | refuse | refuse | Critical |
| it could not be checked: a program was killed, no memory, time limit | refuse | refuse | Critical, says it is no finding about the file |
| the fresh copy could not be downloaded | refuse | refuse | Critical |

"Refuse" always means: the previous audio, its cue points and its waveform stay exactly as they were. All segments of an episode are
published together or not at all.

**What a producer makes itself** (an edited, mixed or converted file) is checked as well, however good its download was. It must decode strictly, and a
file that ends too early is refused: a FLAC by its stated length and checksum, a WAV by its stated length, an MP3 by its frames. This uses what the
analysis measured already; nothing is decoded twice, and nothing is downloaded again for a fault of our own. The same holds for every
`publish_media` delivery that cannot be fetched again, such as OGRemote uploads. Before r0187 such a truncated file was published.

**The setting** is in Django Admin, *Media Review and Admission*, *Recurring deliveries*. It is read for each delivery; no restart. It has no
influence on Tracks in the Library, on imports or on an operator's review.

## Messages

| | Recent Events | E-mail |
|---|---|---|
| Clean delivery | as before | none |
| Clean after a fresh copy | recovery, with the first finding | none |
| Published with findings | warning | **DELIVERED WITH FINDINGS**; the same finding of the same segments at most once a day. Every delivery has its own event |
| Refused; download failed; could not be checked | critical, each with its own reason | critical, with the audio that stays in service |
| First good delivery after a refusal | recovery | as for every failed publication |

A refusal names the Track in service and, if IsadoraAir published exactly this file itself and still has that record, when and how long ago. Otherwise it
says nothing about the age. File dates, analysis dates and tags are never used for it.
The scripts' own messages say it every time: "SUCCESS" becomes "DELIVERED WITH FINDINGS", with the findings first, and a delivery that needed a second
download says so.

## Refused files

They are kept in the Library's private control folder, beside the publication journal: no Track, no category, no public address. Nothing can
schedule or play them. **Library Reconciliation, Media review, Refused deliveries** shows program, segments, time, reason, findings of both copies and the
on-air decoder's answer, and plays, downloads or deletes the file. It needs `library.manage_tracks`.

| Setting | Default | |
|---|---|---|
| Keep refused deliveries (days) | 14 | 0 keeps none |
| Keep refused deliveries (MB in all) | 2,000 | the oldest go first. A delivery that does not fit is not kept |

The limit covers everything that is kept, including the first copy of a delivery whose second one is on its way; that one is not deleted to make
room. Deliveries that arrive together share the limit. At least 1 GB must stay free on the disk. If a file is not kept, the entry says why, and the decision
about the delivery is the same. A file that cannot be deleted stays counted, with a warning in Recent Events. The entry itself stays. A later good delivery is
noted on it. The background analyzer cleans up. There is no "publish anyway": run the delivery again, or replace the file on Track Detail.

## Audio that plays but could not be verified

Verified audio inside a file with foreign data, or before an incomplete last frame, has a waveform and calculated cue points
([RANGE_ANALYSIS.md](RANGE_ANALYSIS.md)). A FLAC with a wrong checksum decodes strictly and has them, too. If the decoder reported errors of unknown
extent, nothing was verified: the Track gets **no waveform and no calculated cue points**. It starts at its beginning and plays to its end.
Locked cue points follow the usual rule for new audio. An automatic Cue Out never survives a change of audio.

A hold stays. The new file is published, the Track stays held and not ready. Audio that is loaded or playing is not interrupted.

## Limits

- Playing is not completeness. A recording that was cut between two frames and carries no length looks whole.
- An MP3 may state its number of frames, and of bytes. **Fewer** frames than stated, by more than one, are missing audio if the stated bytes are missing, too,
  or are not stated. If all stated bytes are there, the count is wrong, not the audio. **More** frames than stated never mean missing audio: a provider
  inserted something. Both of these are only a warning. A provider that removes audio and corrects neither number is refused.
- Bytes changed inside a frame without breaking it are not detected. Neither is a wrong or silent episode.
- A WAV is compared with the length in its header, unless that was never filled in.
- The finding is about the download. A producer that edits its download has it checked first (`--check`), and its own finished file is
  checked, too.

## For producers

`manage.py publish_media --item SOURCE DEST [--item …] --program NAME`

| Option | |
|---|---|
| `--fetch-again` | I can download again. Without it the command is as strict as before r0187 |
| `--check` | judge the sources, publish nothing. DEST: every file that will be made from SOURCE; repeat SOURCE for each |
| `--delivery TOKEN` | the second attempt, for exactly the same files; or the publication of what was checked, together or one by one, each file once. It is refused for any other file, and after six hours |
| `--fetch-failed REASON` | the fresh copy could not be had |

A failure prints one line of JSON last. `code` is `fetch_again` (download the files numbered in `items`, call again with `delivery`), `integrity`,
`playback`, `strict_policy`, `retrieval`, `operational` or one of the older ones. `items` names the files that must not be used.
`outcome` is the same for every answer: `clean`, `fresh_copy` (clean; `first_copy` says what the first one had), `findings` (published, see `findings`),
`rejected`, `failed` (a fault that is not the audio's) or `unconfirmed`. A producer should report `findings` as such, not as a success. A producer that never comes back is
closed after six hours as refused. `syndicated-ingest/lib/delivery.py` does all of this for the scripts.

Code: `library/services/deliveries.py`; publication, journal and recovery stay in `media_publication.py`.
