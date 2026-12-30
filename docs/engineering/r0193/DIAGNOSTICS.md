# Tracing a heard gap (proposal)

Nothing here is deployed by r0193. It is ordered so that the first step needs no new code.

## What exists

| Point | Existing means | What it can show | What it cannot |
|---|---|---|---|
| Engine, mixer output | engine log; audio-gap diagnostics (`docs/audio-gap-diagnostics.md`), **off by default** | triggers, starts, ends; buffer gaps, timestamps, sink progress | silence made on purpose or by a late start is healthy transport |
| First loopback, processor input and output, second loopback | the same diagnostics, through procfs only (points A–D) | stalls, resets, runway, state other than RUNNING | whether samples are right |
| Encoder | the same diagnostics (`source.time()`), encoder log | whether its clock advanced | what a listener received |
| Off-air sound | Aircheck, when running | silence over about 50 ms after the processor | shorter faults, and which stage made them |
| Host | sysstat every ten minutes; journal | sustained load | a peak of seconds |

The ring keeps under five minutes and lives in memory. A gap noticed later is lost.

## Step 1: use what exists (settings only)

1. Switch the audio-gap diagnostics on in Admin at a planned restart. Measured cost: about 6 % of one core, no disk writes.
2. Keep an Aircheck running in the hours in which gaps are heard. It is the only record of the sound itself.
3. Report the time to the second, and FM or stream. Copy the ring at once: `analyze_audio_gap` reads it.

## Step 2: small additions (carried forward as separate roadmap work, not part of r0193)

1. **Silence log in the engine.** The program probe already sees every buffer; note each stretch below −60 dBFS over 100 ms with running time, decks and items.
   One line per event. This alone separates "the engine sent silence" from "something later did".
2. **Freeze on demand.** A button or command that copies the ring, the last ten minutes of the engine log and the host's pressure figures to disk.
3. **Host pressure in the ring.** `/proc/pressure/{cpu,io,memory}`, run-queue length and the sampler's own lateness, once a second.
4. **Stream side.** A small client that decodes the public stream *on another machine* and logs silence and reconnects. It opens no ALSA device.

## Clocks and delay

All stages on the host log the same system clock; note its NTP offset with every report. The stream runs behind by the encoder's and the player's buffers. Measure
that once per player: log the time of a distinct start in the engine and the time it is heard. Until then, search from two minutes before a stream report.

## Reading the result

| Engine silence log | Ring A–D | Aircheck | Stream client | Likely stage |
|---|---|---|---|---|
| silence | healthy | silence | silence | transition or the file itself |
| none | A or B breaks | silence | silence | engine sink, first loopback |
| none | C breaks | silence | silence | processor |
| none | D breaks | silence | silence | second loopback, encoder input |
| none | healthy | sound | silence | encoder or delivery |
| none | healthy | silence | silence | processor content; not visible in transport |
