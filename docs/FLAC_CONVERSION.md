# WAV and AIFF to FLAC (roadmap 2.29, R8)

The station keeps no WAV or AIFF: they cannot carry tags reliably. `library/services/flac_conversion.py` converts them in two situations, with
the same proof and the same recovery.

## In place: every analysis of a WAV or AIFF Track

Browser upload, `import_songs`, registration of an unregistered file, `sync_track_file` and Reanalyze Track all end in
`analyze_one_track`, and that converts. The Track stays the same Track, with its id, Ready to Air, holds, media review, cue points and their
protection, details, and everything that refers to it; its file becomes the FLAC beside the original.

1. The original is copied to private staging, and the copy converted in one strict decode, which also identifies its audio.
2. The FLAC is tagged and decoded strictly. It must hold the original's audio, sample for sample, at its sample rate, channels and precision.
   The same decode is the analysis.
3. File, Track, cue points and waveform are published together, with the journal of every guarded publication.
4. **Only when that is certain is the original deleted**, and only if it is still exactly the file that was converted and no Track names it.

A process killed at any point leaves the original with its Track and earlier waveform, or the finished FLAC; recovery deletes an original that
is left over. Until this release the original was deleted before the FLAC had been analyzed.

**Refused, with everything left as it was**, and the reason with the analysis: 32-bit and floating-point samples (until this release silently cut to
24 bits), more than two channels (their equality is not proven here), a FLAC or Track with the target's name, a file outside the Library. Such a Track
stays without an analysis until an operator replaces its file. Tried again later: too little space (twice the file is needed
for a moment), a database failure, a file or Track that changed meanwhile, an unfinished repair, and
a Track that may be on the air: a deck opens the file again after a seek, so the original stays until no deck has it. If the engine's state cannot
be read, only Tracks that were never analyzed or approved are converted.

It takes two full decodes: one to convert, one to prove and analyze the result. Before, the conversion and the analysis took as many without
any proof. With legacy analysis that has its own decodes, as before.

Both need the analyzer's lock ([ANALYSIS_JOBS.md](ANALYSIS_JOBS.md)). `sync_track_file` takes it for the conversion; if it cannot, the Track is
registered and the background analyzer converts it later, and the command reports that the analysis was not made.

## A new Track: `fix_unknown_artists`

`fix_unknown_artists --apply` gives a Track without an artist the names its title holds. A WAV or AIFF cannot carry tags reliably, so a FLAC
Track is made in its place (`library/services/flac_conversion.py`).

1. The original is copied to the private staging folder of `media_publication` and converted there, in one strict decode, which also
   gives the identity of its audio.
2. The FLAC is tagged with what the station knows; other tags of the original are kept.
3. The FLAC is decoded strictly. Its audio must be the original's, sample for sample, and its sample rate, channels and precision too.
   The same decode is its analysis.
4. File, Track, waveform, cue points and the finished analysis are published together, with the journal and recovery of every other
   guarded publication. A process killed at any point leaves either the original alone or the complete new Track.

That is two full decodes instead of four, and the new Track is never ready for air without a finished analysis.

**Carried over**: names, album, genre, year, numbers, ISRC, credits, comments, Category and additional Categories, holidays, rotation weight,
energy, vocals, ending, blocked slots, the operator's cue points with their protection, and Cue In or Next Start if an operator had locked them.
**Ready to Air** is that of the original. Until this release the new Track was always ready, also if nobody had approved the original.

**Refused, with nothing changed**: 32-bit and floating-point samples (FLAC would keep only 24 bits), more than two channels, a file outside a
Category folder of the Library, a FLAC with that name, too little free space, a file or Track that changed meanwhile, a Track on hold, managed
elsewhere or with an unfinished repair.

**The original stays**: its Track, no longer ready for air, and its file. Nothing removes them by itself. Listen to the new Track, then
delete the original in the Library; nothing else refers to it unless it was scheduled. Playlists and history keep naming the original Track.

The command takes the analyzer's lock for each conversion. While an update or the analyzer has it, that Track is not converted and the command
says so; run it again later.

Tests: `library/tests/test_flac_conversion.py`, `test_media_workflow_corrections.py`.
