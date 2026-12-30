# r0194 engineering: audio-gap diagnostics, captures, monitoring

Based on r0193. Playout is unchanged; everything new in the engine exists only while the diagnostics switch is on.

| Part | Where |
|---|---|
| 20-minute history in RAM, host record | `library/services/audio_gap_history.py` |
| Silence log, triggers for automatic captures | `library/services/audio_gap_events.py`, hooks in `engine.py` |
| Captures: request, storage, limits | `monitoring/services/gap_captures.py`, `monitoring/gap_capture_views.py` |
| Slow evidence, 45 seconds after the press | `manage.py collect_audio_gap` |
| Button, notes, list | `monitoring/templates/monitoring/gap_*.html` |
| Settings | four fields on Audio Pipeline (`hardware/0014`, additive) |
| Unavailable page, backup Git reads (own commit) | `isadoraair/web_release.py`, `isadoraair/backup_assurance.py` |

Read: [AUDIT](AUDIT.md), [BENCHMARKS](BENCHMARKS.md), [UNAVAILABLE_PAGE](UNAVAILABLE_PAGE.md), [ACCEPTANCE](ACCEPTANCE.md), and [ENCODER_CONTINUITY](ENCODER_CONTINUITY.md), and for
operators [audio-gap-diagnostics.md](../../audio-gap-diagnostics.md).

## Corrections after the first review

- **Streams skipped with diagnostics on.** Cause: `source.time()` in the encoder's diagnostic writer, in r0193 and earlier.
  Reproduced, corrected, measured: [ENCODER_CONTINUITY](ENCODER_CONTINUITY.md). A last-known-good script saved with the fault
  is launched with that one query neutralized. The encoder configuration format is 9.
- **Storage for captures.** Room is established before a capture exists, for its whole allotment, counting leftovers, failed
  deletions, unreadable folders and running captures; otherwise it is refused and nothing is deleted. The collector stops at its
  allotment or at the disk's minimum and says what is missing. A capture that is collecting cannot be deleted or packaged,
  also before its collector has started. The filter for mail addresses is bounded: one very long word could keep a collector
  busy for hours.
- **Restarts:** web, engine **and encoders**. The encoder restart ends the faulty instrumentation wherever it still runs; the
  streams drop for some seconds.

## Decisions to review

- **Migration:** the four settings need columns. They are additive with defaults; the previous code ignores them. Captures
  themselves have no table: a folder with `capture.json` is the record.
- **Permission:** the existing capability `monitoring.restart_service`. One of its own would need a data migration.
- **Collector:** a process started by the web worker or, for automatic captures, by the engine. Restarting that service
  ends it: the capture keeps its history and becomes "partly complete".
- **Automatic captures** exist, are off, and act only on transport facts. The thresholds have been checked against tests and a
  few minutes of station records, not against a real interruption.

## Limitations

- The history begins again when the station is rebooted, and reaches back only to the last start with diagnostics on.
- The log and the captures cannot show a defect inside StereoTool, on the FM output after it, or in the network.
- A silence shorter than 100 ms is not logged; edges are exact to about 10 ms.
- D (dsnoop) is recorded but never judged.

## Not included, carried forward

Continuity monitoring of the public streams from outside; pending manual actions in the Update Center; everything the
workorder excludes. The gaps of 10:42 and 10:51 on December 29 remain unexplained: this release is meant to catch the next.
