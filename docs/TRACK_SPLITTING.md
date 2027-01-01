# Splitting a Track in two

A CD track that holds two songs, usually with a long silence between them, can be made into two Tracks that play and schedule
on their own. An operator decides where to cut, what each part is called and which part keeps the existing Track. Nothing is
split automatically.

Needs `library.manage_tracks`. FLAC only (16 or 24 bit, mono or stereo).

## Where to start

* **Track Detail** — *Split Track…*, beside the other actions on the file.
* **Reports → Hidden Track Detection** — *Split…* beside a result.
* **Reports → Media Upload History** — open a file whose hidden track was found: *Split Track…*.

## The steps

1. **Set the two boundaries.** *End A* is where the first part ends, *Start B* where the second starts. What lies between them
   is in neither part. If the audio as it is now has a quiet gap the hidden-track detector reports, the boundaries start
   there; they are suggestions. Drag a line on the waveform, type a time (`minutes:seconds`), nudge by 0.1 s, or take the
   playback position. *No gap* sets Start B to End A. Listen with the four buttons under the player.
2. **Choose which part keeps the Track** (below).
3. **Describe both parts.** Title, artist, album, album artist, track and disc number, genre, year, composer, publisher,
   record label, comments, category and Ready to Air.
4. **Make the two parts.** The background analyzer cuts both into private files, writes their tags and analyzes them. The
   Library is unchanged. You can leave the page.
5. **Check and apply.** Each part shows its length, cue points, hidden-track result, FLAC check and whether the on-air decoder
   played it to its end. Listen, then *Apply Split…* and confirm. To change anything, cancel and make the parts again; the
   form keeps what you chose.

6. **Back to where you started.** When both Tracks are published, the page leads back by itself: to Media Upload History with
   its filters, sort order and page, to the Hidden Track Detection results (they are kept in the browser tab; nothing is
   scanned again), or to Track Detail. *Split completed* and links to both Tracks stand at the top. With *Neither*, or if the
   page was opened directly, it is the Track that was kept, or the first of the two new ones. A split that fails stays on its
   own page and says why. If you left while it was being applied, the Split page shows the result when you open it again;
   opening or reloading any of these pages never splits anything. *Split Track … again* starts another split of the kept Track.

## Boundaries, exactly

A time becomes a sample number: time × sample rate, rounded to the nearest sample, halves upwards. The first part is samples
`0` up to but not including End A; the second is Start B to the end. Times are kept to a millisecond. Each part needs at
least one second of audio, and End A may not be later than Start B.

The recording is decoded once, at its own sample rate, channel count and sample size. The samples of each range go unchanged
into a new FLAC, which is then decoded and compared with that range; a difference stops the split. Nothing is resampled,
faded, normalized or changed in level. A file that does not decode cleanly, or whose audio disagrees with the length or
checksum it states, is not split: repair or replace it first.

## Which part keeps the Track

| Choice | Track number | Playlists, rotation slots, logs, play history, requests, statistics |
|---|---|---|
| First part keeps it (default) | A keeps it, B is new | Stay with the first part |
| Second part keeps it | B keeps it, A is new | Stay with the second part |
| Neither | Both are new | Stay with the old Track, which keeps the whole recording |

With *Neither*, the old Track is switched off from Ready to Air and put on hold ("Split into Tracks X and Y"). Its file is not
touched and its history stays.

Nothing is rewritten: play records keep the title and artist they were recorded with, and scheduled items stay with the Track
number. **A log that is already built keeps its planned timing**, so a shorter Track leaves that hour short until it is
rebuilt or filled.

A choice is refused when a reference could not stay with that part:

| What uses the Track | First part keeps | Second part keeps | Neither |
|---|---|---|---|
| Playlist or fixed rotation slot | yes | yes | no |
| Log item of this hour, a later one or the log on air | yes | yes | no |
| A place in the engine's queue | yes | yes | no |
| Intro VoiceTrack | yes | no | no |
| Outro VoiceTrack | no | yes | no |
| Listener request not yet aired | yes | no | no |
| Sound effects cart playing this file | no | no | no |

A log item counts while it can still air: a log of the current or a later hour and the log on air, whether or not its
planned time has passed. *Neither* is refused if such a log names the Track at all, the same rule that keeps a Track from
being deleted.

Audio that another part of the system writes (spoken messages, weather and other generated audio) cannot be split.

## The Track that is kept

It keeps its number, file name, category, Ready to Air state, hold, play count, last played time, rotation weight, energy,
vocal type, end type, blocked slots, additional categories and artwork link. **Check the classification fields afterwards**;
they described the longer recording. A new artist clears its related artists and ISRC; a new title clears its ISRC. A hold is
never released by a split.

The new Track starts **not Ready to Air**, unless you switch it on. If the recording is on hold, the new Track cannot be
switched on until you have dealt with the hold.

## Tags, artwork and cue points

Each file's tags are written from what you entered. Artwork is copied to both. These tags of the recording are copied too:
copyright, catalogue number, barcode, total tracks, total discs, compilation. Everything else — ISRC, ReplayGain,
identifiers, lyrics, cue sheets — belongs to the recording as a whole and is left with it.

Each part is analyzed as new audio with its category's settings: waveform, audio identity, Cue In, Next Start, Cue Out, FLAC
checksum and length, hidden-track detection. After applying, both get the ordinary integrity and on-air playback check.

Cue points that someone set or approved, and those analysis does not calculate (intro, outro start, sweep start, hooks),
mark places in the whole recording. The page lists them; you confirm that they are cleared or recalculated on the Track that
is kept. Their history remains.

## When applying is refused

Nothing changes, and the parts stay prepared, while:

* the Track is loaded on a deck or may be on air, or the engine's state cannot be read;
* the file, the Track's details or cue points, or its review changed since the parts were made;
* something new uses the Track (see below);
* another repair, replacement or split of the file is in progress;
* there is not enough free space (four times the size of the file, plus 1 GB, is asked for when the parts are made).

**What uses the Track** is noted when you ask for the parts. If something is added before you apply (a playlist, rotation
slot, log item, listener request, VoiceTrack, cart or hold, or if one of the lasting ones is removed), the page says what,
and applying needs your confirmation that you have seen it. A change after that, up to the publication itself, stops it and
asks again. Plays, play counts and log items that have played since do not count.

**The recording** must be exactly the one the parts were cut from, whichever part keeps the Track. If only the file's change
time differs, the whole file is read and compared with its SHA-256 before the split goes on.

A part that keeps the Track is not refused for a Track waiting in the engine's queue: as with a replacement, the engine reads
the Track again when it loads it, and it is not loaded while its file is being changed.

## If it is interrupted

Both files are published in one database transaction, with the same journals as a delivery or replacement. After a failure or
a power cut, the next analyzer run leaves either the original as it was, or the whole split. An interrupted preparation is
started once more, then reported as failed. Cutting is stopped after 30 minutes.

The Media Upload History entry and the integrity and playback checks follow the publication. If they fail or the server stops
first, the split stays complete, the page says they are still to be recorded, and each later analyzer run tries again until
they are. The split is never repeated for them.

## The recording

When a part keeps the Track, the whole recording is kept privately for at least 90 days under **Kept originals** on that
Track. Putting it back restores the recording **on that Track only**. It is not an undo: the other Track stays, with whatever
schedule entries and history it has gained. Delete it separately if you no longer want it. With *Neither*, the recording is
simply the old Track's file.

## Reports

Media Upload History lists a split as one entry of two files, labelled *Split: part that kept the Track* and *Split: new
Track*. The kept Track is not in **Music Adds**; the new Track is, once it is Ready to Air.
If the recording was new music, both parts share its promotion and its plays ([Rotation weights](ROTATION_WEIGHTS.md)); otherwise neither is new.

## Installing

(r0190, updater generation 16. From generation 17 on the updater holds the analyzer by itself; do not stop anything.)

One additive migration (`library.0120_track_split`) and a Gunicorn restart. The audio engine is not restarted. The background
analyzer changes, so stop its watcher and timer before the Update Center job, confirm the service is inactive, and start them
again afterwards.

## Limits

* FLAC only. MP3, MP2, AAC, WAV and AIFF recordings are not split (convert a WAV or AIFF by reanalyzing it first).
* Two parts, one operation. No fades, no editing of the audio.
* Audition stops at a boundary with the browser's timing (within a few hundredths of a second); the cut itself is exact.
* What follows a split waits for the next analyzer run: a path trigger or, at the latest, its timer.
* The web admin and maintenance commands do not know about splits.
