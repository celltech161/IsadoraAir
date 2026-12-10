# Now Playing metadata publication (r0157, roadmap 1.27)

## The defect

The engine rewrote `/run/isadoraair/now_playing.json` in place. It could not
use an atomic rename, because Liquidsoap's `file.watch()` was observed to stop
firing after the watched inode was replaced. Encoders and RBDS could
therefore read a partial document. Seven days of observation counted 296
malformed Liquidsoap reads at KOGR and 134 at WRJE. The scripts caught each
error, so metadata never froze permanently, but the race remained.

## Publication (engine)

`PlaybackEngine._write_now_playing` resolves one snapshot per presentation
event and publishes it through `isadoraair/now_playing.py`:

```json
{"title": "Song title", "artist": "Artist name", "timestamp": "1796877151.123456"}
```

- All three values are strings, so the timestamp is never a JSON number.
- Alternate-send text replaces the title, with an empty artist.
- Publication timing is unchanged: ordinary decks publish at creation, and
  scheduled VoiceTrack generations publish at actual admission.

The same dict is written to two files on the tmpfs `/run/isadoraair`:

| File | Role | Write |
|---|---|---|
| `now_playing_v2.json` | **Authoritative** | Unique same-directory temporary (`.now_playing_v2.*.tmp`), mode 0644, `rename()` over the path. A reader sees the previous or the new complete document. |
| `now_playing.json` | **Compatibility** | In place, exactly as before r0157, for `file.watch()` readers. |

Each write is attempted whatever happens to the other. A failure:

- leaves the previous authoritative file intact and removes its temporary;
- never reaches playback;
- is printed once per distinct failure, with a single line when publication
  recovers.

The engine's first publication sweeps temporaries left by a killed writer.
There is no fsync, no database query and no network I/O. The two files are not
updated atomically together.

## Reader contract

The v7 encoder script, RBDS and the RBDS admin preview all follow the same
rule:

1. Read both files. A file contributes nothing if it is:
   - missing or unreadable;
   - empty, torn or malformed;
   - not a JSON object;
   - missing a string `title` or `artist`;
   - missing a finite, non-negative numeric `timestamp` string.
2. Of the valid snapshots, take the one with the **greater timestamp**. On a
   tie, take the **authoritative file**.
3. If neither file is valid, keep the last good snapshot. The admin preview is
   one-shot, so it reports "unavailable" instead.

Under a current engine both files carry the same timestamp, so the
authoritative file wins. The compatibility file wins only when it is strictly
newer, which happens only when the authoritative file was not written for that
event:

- an older engine is the producer. It was restored, or it is still running
  between source advancement and its restart;
- the authoritative write failed.

Because of this rule, a stale `now_playing_v2.json` left by an earlier r0157
engine cannot freeze metadata while an older engine is publishing. No
coordination service is needed, and the existence of a file is never treated
as proof that a producer is maintaining it.

## Liquidsoap reader (encoder format v7)

`encoder_manager._now_playing_reader_lines()` replaces `file.watch()` with a
`thread.run.recurrent` poll:

- **Schedule.** The first poll runs at start-up (priming), then once per
  second (`NOW_PLAYING_POLL_SECONDS = 1.0`). The next poll is scheduled only
  after the previous one returns, so polls never overlap or reorder.
- **Reading.** Each poll reopens both pathnames; no inode or descriptor is
  retained. It parses with a typed `json.parse` (`{title: string, artist:
  string, timestamp: string}`) and validates the timestamp.
- **Insertion.** It calls `insert_metadata(new_track=true, …)` only when the
  selected publication's `(timestamp, title, artist)` differs from the last one
  inserted. An unchanged file is never re-inserted, and two occurrences with
  identical text stay distinct. A publication counts as delivered only after
  the insert returns, so a failed insert is retried on the next poll.
- **Coalescing.** Polling delivers the latest snapshot, not every event. Rapid
  publications can coalesce, but the newest is always delivered.
- **Diagnostics.** A line is printed on each change of condition ("using the
  authoritative/compatibility file", "no valid snapshot …", "metadata insertion
  failed …"), then once every 300 consecutive failed polls.
- **Audio.** Streaming never depends on the reader.

### Measurements

Real Liquidsoap 2.4 sending to an isolated `input.harbor` stream client
(`encoders/tests/test_now_playing_liquidsoap.py`):

- **v7:** publish to client 0.25–1.07 s (median 0.92 s), as expected from a
  1 s poll.
- **v6** (`file.watch`): about 0.1 s.
- **CPU:** +0.25 % of one core for the poll (sine source, mp3 64 kbit/s).

The operator accepted a nominal extra delay of up to 1 s; decoded streams
already show metadata several seconds before the audible transition. No
stream-delay compensation was added.

## Encoder format version 7 and v6 last-known-good

`lkg.ENCODER_CONFIG_FORMAT_VERSION` moved from 6 to 7. Every group's desired
fingerprint changes, so each goes through a fresh candidate: validation,
preflight and probation.

A v6 last-known-good stays launchable:

- **Rollback is unchanged.** A failed v7 candidate rolls back to the exact
  persisted v6 script; only its generation line is substituted, as for every
  rollback. The engine keeps writing the compatibility file in place, so that
  script's metadata keeps advancing. This was qualified with real Liquidsoap
  and a stream client.
- **The LKG is never touched.** A v6 LKG is never rewritten, relabelled or
  discarded for using the compatibility file.
- **Placeholder.** Only a script that `file.watch()`es the compatibility file
  (`script_watches_legacy_now_playing`) gets a placeholder before launch. The
  placeholder is a complete temporary `link()`ed to the path. `link()` refuses
  to replace an existing file, so it can never overwrite or interleave with an
  engine publication. Its timestamp is `"0"`, so it never outranks one. This
  removes the r0156 check-then-write race. A v7 script needs no placeholder.
- **Diagnostics.** Group state reports `now_playing_reader`: `v7-poll`, or
  `legacy-file-watch` when a v6 script (a fallback or rollback) is running.

## Mixed versions and the update order

The protected updater order is unchanged: Gunicorn, engine, monitoring and
workers, encoders, RBDS.

| State | Behavior |
|---|---|
| Source advanced, old engine still running | Old engine writes only the compatibility file. v7 scripts or RBDS started in this window (crash restart) use it, because it is newer than any stale v2 file. |
| New engine, old (v6) encoders | v6 `file.watch()` keeps receiving in-place writes. |
| Update interrupted after the engine restart | Old encoders and RBDS keep working from the compatibility file. |
| v7 candidate fails | Rollback to the v6 LKG; metadata keeps advancing. |
| Host reboot (empty `/run`) | v7 scripts start with no file, keep no metadata, and pick up the first publication. A v6 LKG gets the race-safe placeholder. |
| Restored older release | Its engine writes the compatibility file only, and the newer-timestamp rule ignores the stale v2 file. |

## Retiring the compatibility file

The compatibility file is transitional infrastructure. Retire it, writing only
the authoritative file, once **all** of these hold:

1. No persisted last-known-good or candidate script at either station uses
   `file.watch()` of `now_playing.json`. Group state must report
   `now_playing_reader: v7-poll` everywhere, and a v6 LKG must have been
   superseded by a promoted v7 or later one.
2. No supported restore or rollback target predates r0157. A restored older
   engine must still be able to feed its own encoders.
3. External consumers have moved to `now_playing_v2.json`. One known consumer
   is syndicated-ingest's `bsky/post_now_playing.py`
   (`docs/HARDCODED_PATH_AUDIT.md`).
4. The retirement ships with an encoder format bump of its own.

r0157 retires nothing.
