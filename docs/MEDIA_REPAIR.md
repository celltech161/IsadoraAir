# Repairing and replacing a Track's file

An operator can repair or replace the audio file of an existing Track, in Track Detail and in Library Reconciliation, Media review. The Track
stays the same Track. Nothing here starts by itself: no finding, setting or schedule repairs, replaces or holds anything.

| | Repair | Replacement |
|---|---|---|
| Offered | after an integrity check of exactly this file found a lossless repair (click the Integrity status to run one) | for every Track that is not managed by Weather, Spoken or Active Messages and whose file is directly in a Category folder |
| What | FLAC only: foreign metadata (ID3, APE, Lyrics3) around the audio is removed, or damaged cover art is rewritten | a file you upload, in the same format as the present one |
| Not possible | missing or damaged audio, a wrong FLAC checksum, an incomplete last MP3 frame: these are no container faults. Replace the file | another format; a file that is damaged itself or does not decode without errors |

## Steps

1. **Prepare repair** or **Replace file…** The background analyzer works on a private copy. The Track is unchanged. You can leave the page.
2. **Awaiting operator approval.** The page shows what changes, duration, size, format and integrity, differences from the present file, and
   whether GStreamer played it. Listen to it there. For a repair it lists what only the removed metadata said.
3. **Apply** or **Discard.** Applying waits for the analyzer, which checks everything once more.
4. **Completed.** Cue points that need a look are named. If the Track is on hold it stays on hold: listen, check the cue points, then
   release it and choose whether to switch Ready to Air on.

An upload may be as large as *Upload Configuration, max batch size* in Django Admin allows. One operation per Track at a time.

**Decoding without errors does not prove that a recording is complete.** A song that ends too early decodes perfectly. Listen to it.

## What changes

Never: the Track's number, title, artist, album and other details, categories, rotation, schedule, playlists, play history, review
history, Ready to Air, a hold. A replacement's own tags are shown, not used; the Track's details are written into its tags instead.

| Audio | Cue points | Acceptance as-is |
|---|---|---|
| **identical** (every repair; a replacement proven equal sample by sample) | all eight stay, with their protection | stays |
| **other, or not provable** | automatic ones are calculated again. Protected ones keep their value and are marked for review. An automatic Cue Out of the old audio is gone, and a protected one is not used on air until approved again | ends |

"All eight" includes those that are not set, also on an older Track with only some cue points and no record of who set them. A cue point
at exactly 0 seconds counts, too. Only a Track without any, or with just the Cue In of 0 that every Track has before its first analysis,
gets its first automatic ones from a repair.

If a kept cue point does not fit the new audio, for example beyond its end, nothing is applied and the reason is shown. Change or unlock
that cue point, then apply again.

## When it is not applied

Under the locks of the file and the Track, the analyzer compares the file, the review and the hold with what you approved. If anything
changed, it returns to *Awaiting operator approval* with the reason. The same happens if the Track is on a deck, was started just now, or
the engine cannot say. A place later in the hour is no obstacle. A deck that already plays the old file plays it to its end.

## The original

The replaced file is kept privately for at least 90 days, and after that until somebody deletes it: Django Admin, *Media repairs and replacements*,
which shows each original with its Track, operation, checksum, operator and date, and the space all of them use. Nothing is deleted by
age or size. **Prepare to put it back** (Track Detail, technical details) uses an original as a new replacement, with the same checks.
First its size and SHA-256 are compared with the record, on the bytes that are copied. A file that is not the one put away is refused and the
Track stays as it is. An original that is gone or has another size is shown as *missing or changed*, never as kept.
An original that does not decode without errors therefore cannot be put back this way.

Originals and candidates are in `.media-publication/` inside the Library, in folders only the service account can read. Selection,
reconciliation and the web do not see them. They are on the same disk as the Library: an operation needs room for two copies and
1 GB more. **A library backup that includes hidden folders includes them.**

## If something stops

The file and the database change together or not at all. Before the file is exchanged, a journal and a second name of the original are
written to disk. After a crash or power loss, the next analyzer run or delivery finishes or undoes it, and no deck opens the file until then.
An interrupted preparation starts once more. Recent Events names every step.

The original, its name and its folders are on the disk before the journal, the journal before the exchange, and a candidate before its
record says that it is there. If the disk refuses, nothing is applied, and the Track keeps its file and its verified waveform. If the
original should be lost all the same after a completed exchange, recovery makes it again from the journal's own copy; failing that, the new file
stays on air, a warning is in Recent Events, and the original is shown as missing.

## For developers

- `library/services/media_remediation.py`: the operation, one row of `MediaRemediation` each. The web only records requests;
  `analysis_worker` runs one step at a time, before playback checks and analyses, with the analyzer's own limits.
- `media_publication.swap_audio` is guarded publication with an "audio only" registration: same lock order (path, Track, waveform), journal,
  fence and recovery. The journal carries the operation and the original's place. An operation is *completed* in the transaction that
  registers the audio, so recovery never guesses.
- `POST /api/tracks/<id>/remediation/`: a `file`, or JSON `action` `repair`, `original`, `approve`, `cancel`. `GET …/remediation/<operation>/audio/`
  while it awaits approval. Both need `library.manage_tracks`. The state is part of `GET /api/tracks/<id>/review/`.
- An approval carries a token of the candidate, the file and the review as the page showed them.
