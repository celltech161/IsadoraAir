# ISRC

The ISRC identifies a recording in royalty reports. The Library takes it from the file's own tags, in one way for every import path
(`library/services/isrc.py`). Nothing here asks an online service.

## What counts as one

| Format | Read from |
|---|---|
| MP3, WAV, AIFF | ID3 `TSRC` |
| FLAC, Ogg | `ISRC` |
| M4A/MP4 | the free-form `ISRC` atom, and Apple's `xid` where it has the form `vendor:isrc:CODE` |

Any other `xid` (a UPC, a vendor number, a bare value) is ignored. Spaces, hyphens and lower case are accepted and removed:
`us-rc1-76-07839` is `USRC17607839`. The whole value counts: a code followed by anything else is not an ISRC. If a file names two different codes, or one good and one
bad value, it is ambiguous and none is used.

A well-formed code proves only its form, not that it belongs to this recording.

## When a file is imported

| The Track | The file | Result |
|---|---|---|
| has none | has one | the file's |
| has one | has none, same recording | the Track's stays |
| has one | has another, same recording | the Track's stays; the difference is reported |
| has one | proven other audio, with a code | the file's; reported |
| has one | proven other audio, without a code | empty; reported. The earlier recording's code must not count for this one |
| has one | audio not proven same or other | the Track's stays; "may not belong to the file" is reported, unless the file names the same code |

**Proven** means that the decoded audio of both files was measured: an equal result is the same recording, and a different result of the same decoder is other
audio. Another length, a Track without a waveform, an older waveform, one made by another decoder, a replacement that was not analyzed yet, or a file that does not
decode prove nothing. Check such a Track and correct its code in Django Admin, Tracks, if needed. Other audio need not be another song: a new master counts as other, too.

`sync_track_file` decides after its analysis, under the lock that deliveries and moves of the file take, with the Track's row locked. If the file or the Track was replaced, moved
or deleted meanwhile, or someone edited the ISRC, it changes nothing.

This holds for browser upload, CD ripping, `import_songs`, `sync_track_file` and registration from Library Reconciliation. "Reported" is a
line in the command's output and an event in Monitoring. A replacement through Track Detail keeps the Track's details, ISRC included, as
[before](MEDIA_REPAIR.md); the page names a differing or possibly outdated code before you approve. A conversion to FLAC is the same
recording and keeps it. A split keeps it only for the part that stays under the same artist and title.

## Filling empty ones from the files

```
python manage.py backfill_isrc                    # preview of the first 500 Tracks; changes nothing
python manage.py backfill_isrc --after-track N    # the next ones; the command says which N
python manage.py backfill_isrc --apply            # fill what is empty
```

`--missing-only` looks only at Tracks without an ISRC, `--limit 0` at all of them, `--list N` shows more examples, `--json` is for programs.
The report counts: could be filled, equal, different, only in the Library, none, invalid, ambiguous, missing, unreadable, unsupported.

- Only an empty ISRC is ever filled. A difference is listed for you to decide; neither side is assumed to be right.
- It reads tags, never decodes audio, and writes no file. It runs at low priority and pauses between files (`--pause`), for a mechanical disk.
- A Track or file that changes meanwhile is left alone and counted as changed. Run it again at any time; what is filled stays as it is.
- No update runs it.

**Royalty reports change only for later plays.** A play stores the ISRC the Track has at that moment, and earlier plays are not rewritten.
`--overwrite` of earlier releases is gone: correct a wrong code in Django Admin, Tracks.
