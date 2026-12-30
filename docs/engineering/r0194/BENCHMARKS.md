# r0194: measurements

A 12-core station host, the station's own 20 Hz records replayed, a real-time 44.1 kHz stereo GStreamer path, no load on
the live engine. CPU is a percentage of **one** core.

| | r0193 | r0194 |
|---|---|---|
| Path alone, diagnostics off | 1.05 % | 1.03 to 1.08 % |
| Diagnostics on | 6.69 % | 7.24 to 7.80 % |
| Same, limited to 15 % of one core and 400 MB | not run | 7.25 %, 20 Hz kept (worst interval 54 ms) |
| Worst lateness of an audio buffer | 20.0 ms | 20.0 to 20.2 ms (the nominal buffer; no change) |
| Lateness of the main loop | not measured | at most 2.0 ms |
| Written to a disk by the process | 0 bytes | 0 bytes |

| Part added by r0194 | Cost |
|---|---|
| 10 ms silence meter and its handling on the main loop | +0.8 % of a core (27 us a message, 120 a second instead of 20) |
| Compressing and keeping the history | 0.18 % of a core; worst single write 3.9 ms, on the diagnostic thread |
| Host record, once a second | 1.6 ms, 0.16 % of a core |

| History | |
|---|---|
| Output | 0.38 MB a minute compressed (3.7 MB raw) |
| 20 minutes | about 7.6 MB in RAM; the default limit of 32 MB leaves room for worse compression |
| Press of the button with a full history, until it is saved | 6 ms |
| Work of the collector, beside its 45 seconds of waiting | about 5 s at low priority |
| Reading the list; deleting a capture | under 1 ms; 3 ms |
| Journal of 20 minutes | about 0.2 MB |
| Package | 8 to 9 MB with a full history: 500 MB hold about 55 |

No Python runs on the streaming thread: the meter is GStreamer's own, its messages are handled on the main loop, files are
written by the diagnostic thread. Engine and collector share nothing but files: the engine never waits for a capture.
Database use: none in the engine beyond the settings read at start; the page's poll makes 3 to 5 small queries every 15 s.

The encoder side was not measured here at first, and it had the fault described in [ENCODER_CONTINUITY](ENCODER_CONTINUITY.md).

Not measured: a real station day, older station hardware (the quota above stands in for it), and analyzer or backup load
beside a capture; those run at low priority, as the collector does (nice 10).
