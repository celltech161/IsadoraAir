# WAV and AIFF to FLAC in `fix_unknown_artists` (roadmap 2.29, R8)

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

The conversion of a WAV that is uploaded or reanalyzed (`analyze_tracks.transcode_lossless_to_flac`) is a different, older path and is unchanged.

Tests: `library/tests/test_flac_conversion.py`.
