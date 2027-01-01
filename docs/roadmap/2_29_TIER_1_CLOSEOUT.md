# 2.29 Tier 1: proposed closeout

> **Status: proposed. Tier 1 is not complete yet.** It is complete when r0197 is installed at KOGR and at WRJE and both stations have accepted it by their guides
> ([KOGR](../releases/r0197_installation_kogr.md), [WRJE](../releases/r0197_installation_wrje.md)). Until then the roadmap item stays open.

| Scope | Release | State |
|---|---|---|
| FLAC-I, FLAC-J: integrity evidence, census | r0195 | installed at both stations |
| FLAC-G: Refresh Waveform without touching a cue point | r0196 | installed at both stations |
| R9: one decode per import | r0196 | installed at both stations |
| R8: guarded WAV and AIFF conversion | r0196 | installed at both stations |
| Import of unregistered files, scan progress (3.11) | r0196 | installed at both stations |
| Retirement of the earlier analysis | r0197 | prepared |
| The analyzer's lock for `sync_track_file` | r0197 | prepared |
| Deletions that finish, deletion of unregistered files | r0197 | prepared |

## Text for the roadmap, once both stations have accepted

> Tier 1 is complete with r0197. Every file that enters the Library is decoded strictly, measured by one analysis, and recorded with the identity of its audio. Damage, replaced
> audio and incomplete files are found, shown in Media review and decided by an operator. Waveforms can be renewed without touching a cue point, WAV and AIFF are converted without loss under guard,
> unregistered files can be imported or deleted, and a deletion says what became of the file. Tiers 2 and 3 are parked.

## Open after the closeout

| What | Where |
|---|---|
| A delivery by `sync_track_file` is registered before it has been checked (with the lock, for some seconds) | 1.24 |
| Guarded publication, announcements, Active Messages and Aircheck analyze without the shared lock | 1.24 |
| A delivery that could not be checked stays off the air until an operator or the next delivery | 1.24 |
| Bidirectional Metadata Synchronization | 3.11 |
| Two unused columns of the retired setting | a later release with an engine restart |
| Files left behind before r0197 have no record | an operator, in Library Reconciliation |
| Uncertain storage and files of the same size wait for an operator | accepted as it is |

Accepted on: KOGR ________ WRJE ________
