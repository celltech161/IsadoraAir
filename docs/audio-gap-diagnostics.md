# Audio-artifact diagnostics

## Purpose and scope

IsadoraAir includes optional, bounded diagnostics for rare sub-second program-
audio artifacts. The reported symptom may be a short blemish, stutter, or
repeated fragment lasting roughly 5-20 ms; it is not necessarily silence.

The implementation primarily measures **transport continuity**. Healthy
transport is useful negative evidence, but it is not proof that every PCM
sample was correct. StereoTool or another component can repeat, mute,
time-correct, or corrupt a short block while timestamps and ALSA pointers
continue normally.

## Signal path and live ALSA landmarks

```text
Engine
  |
  A -- Engine ALSA playback
  |    /proc/asound/Loopback/pcm0p/sub0
  |    FLOAT_LE, stereo, 44.1 kHz
  |    period 882 frames / 20.000 ms; buffer 8,820 frames / 200 ms
  v
snd_aloop (pre-StereoTool)
  |
  B -- StereoTool capture
  |    /proc/asound/Loopback/pcm1c/sub0
  |    FLOAT_LE, stereo, 44.1 kHz
  |    period 384 frames / 8.707 ms; buffer 1,920 frames / 43.537 ms
  v
StereoTool
  |
  C -- StereoTool playback
  |    /proc/asound/Loopback_1/pcm0p/sub0
  |    FLOAT_LE, stereo, 44.1 kHz
  |    period 384 frames / 8.707 ms; buffer 1,920 frames / 43.537 ms
  v
snd_aloop (post-StereoTool)
  |
  D -- Liquidsoap capture through the `airtap` dsnoop alias
  |    /proc/asound/Loopback_1/pcm1c/sub0
  |    44.1 kHz
  |    period 16,384 frames / 371.52 ms; buffer 131,072 frames / 2.97 s
  v
Liquidsoap -> encoders / distribution
```

The diagnostics never open another PCM device or add another ALSA consumer.
A, B, C, and D are read through procfs only.

## What the retained signals mean

- **PTS**: GStreamer presentation timestamp. A large unexpected delta suggests
  missing or duplicated transport time.
- **DISCONT**: GStreamer marks a buffer discontinuity. It is strong transport-
  level evidence when present.
- **Buffer progression**: count of buffers reaching the pre-StereoTool probe.
  A zero-delta run means that observation point stopped advancing.
- **Render progression**: buffers rendered by the Engine sink. It separates
  upstream delivery from sink-side progress.
- **ALSA `delay`**: queued frames. At A it is useful playback runway; a collapse
  toward the 1,764-frame diagnostic threshold is potential starvation evidence.
- **ALSA `avail`**: frames available for writing or reading, depending on stream
  direction. Interpret it with the endpoint direction and `delay`.
- **`hw_ptr`**: kernel/hardware-side PCM position. Stalls or resets can localize
  a transport interruption.
- **`appl_ptr`**: application-side PCM position. At A/B/C it provides useful
  progression context.
- **Pointer stall**: the largest unchanged-pointer interval observed inside one
  20 Hz JSON window. B/C are sampled at approximately 200 Hz and reduced in
  memory so a recovered transient remains visible in the next record.
- **Pointer reset**: pointer moved backward. This is classified as boundary
  evidence rather than ordinary timing variation.
- **State other than `RUNNING`**: ALSA endpoint left its expected running state;
  this is boundary evidence.
- **Arrival jitter**: wall-clock callback or sampler lateness. It is scheduler
  context only and is not, by itself, evidence of an audible artifact.
- **Encoder `source_time`**: the audio the encoder process has read, counted in
  frames by its own audio thread. It advances in blocks of up to about a
  second. Until r0193 it came from Liquidsoap's `source.time()`; see
  *Encoder instrumentation* below. It is advisory: it says that audio arrived,
  not that the streams carried it.

### D / dsnoop limitation

The D kernel capture PCM is owned through dsnoop. Its kernel `appl_ptr` remains
zero, and `delay`/`avail` become large cumulative values. The diagnostics mark
D's application pointer unavailable rather than deriving a false stall. D's
`state` and `hw_ptr` show post-loopback kernel progression, but do not prove
that Liquidsoap consumed every sample without duplication or corruption.

## What these diagnostics cannot prove

Healthy ALSA pointers do not prove PCM sample integrity. A short audible
stutter or repeated PCM fragment can occur with healthy pointer progression,
no PTS gap, no DISCONT, no XRUN, and no silence. A roughly 5 ms content defect
may be completely invisible to transport telemetry.

In particular, the diagnostics cannot rule out StereoTool repeating samples,
duplicating a processed block, briefly muting or corrupting samples, or making
a very small resampling/time correction while transport continues.

Lossy Aircheck recordings are weak evidence for sub-20-ms waveform defects.
The normal 64 kb/s HE-AACv2 Aircheck has approximately 46.4 ms codec frames and
can transform or conceal a much shorter underlying artifact.

## Django-admin master switch

Open **Administration -> Hardware -> Audio Pipeline**, then use:

```text
Enable audio-gap diagnostics
unchecked = disabled
checked   = enabled
```

The saved checkbox is desired startup state. It never rewires a running audio
graph, and saving it restarts nothing. The program is interrupted for some
seconds when the engine restarts, the streams when the encoders restart:

```bash
sudo systemctl restart isadoraair-engine
```

```bash
sudo systemctl restart isadoraair-encoders
```

StereoTool does not require a restart. The other settings on that page:

| Setting | Default | Takes effect |
|---|---|---|
| Diagnostic history (minutes) | 20 (5 to 60) | next engine start |
| Diagnostic memory limit (MB) | 32 (8 to 256) | next engine start |
| Capture confirmed interruptions automatically | off | on: next engine start; off: at once |
| Storage for captures (MB) | 500 (100 to 10000) | at once |

When disabled at startup, the Engine creates no diagnostic daemon thread, no
200 Hz procfs sampler, no 20 Hz JSON writer, and no diagnostic pad probe.
Generated Liquidsoap omits the diagnostic callback and the recurrent diagnostic
writer. The renderer state is included in the LKG
fingerprint. Thus disabled mode retains only passive imported code and has
effectively zero active diagnostic CPU, I/O, polling, timer, or thread cost.

### Encoder instrumentation

Through r0193, diagnostics made the HD and SD streams skip like a scratched
record, while FM was clean. The diagnostic writer asked `source.time()` twenty
times a second. In Liquidsoap 2.4.0 that method, outside the audio thread, does
not just read a clock: it fetches the next piece of audio, which the encoders
then miss. Since r0194 the writer reads stored values only, four times a
second, and drops a sample when it is late.

- A running encoder process keeps the script it was started with. If
  diagnostics were on under r0193 or earlier, the skips end with the first
  encoder restart under r0194, or with diagnostics off and an encoder restart.
- Beside the button the page says what the encoders report. **No telemetry**
  means only that: it starts with an encoder restart, and the streams may be
  perfectly well without it. **Old instrumentation** asks for a restart.
- For whoever changes the script: nothing that runs beside the audio thread may
  call a source method that can produce audio (`time`, `get_frame` and the
  like). `encoders/tests/test_encoder_manager.py` holds the reviewed list, and
  `docs/engineering/r0194/ENCODER_CONTINUITY.md` the way to measure it.

### The encoder status and these diagnostics

Through r0198, turning diagnostics on could end the encoder's own status report after seconds or hours: *AirTap Audio* and *Encoder Stream Health* then
showed Unknown, although both streams were fine. Liquidsoap's atomic `file.write` prepares every file under one name in the temporary folder, so the two
writers spoiled each other's file; and a Liquidsoap task ends for good at its first uncaught error. Since r0199 each file has its own writer and its own
temporary name, with the process number in it, and a failed write is caught, logged once, tried again each second, and logged when it works again. While
it fails the file grows old, and Monitoring says Unknown: nothing pretends to be healthy. A script saved by an earlier release is corrected when it is started.

The correction takes effect with an encoder restart. Do not turn diagnostics on before that.

## When you hear a gap: Capture Audio Gap

1. Open **Monitoring** and press **Capture Audio Gap**, beside the release at
   the top. The history of the last 20 minutes is saved by the click itself.
2. If you like, say where you heard it (FM, HD stream, SD stream, studio
   monitor) and add notes. The time stays that of the press.
3. You may leave the page. The station collects for another 45 seconds and
   then adds journals, playout history, jobs and a summary.

**Audio Gap Captures** further down lists what was saved, with details, notes,
download and delete.

- The button is absent while diagnostics are off, and for accounts that may not
  use it: it needs the same authority as restarting a service from Monitoring
  (Station Administrator, staff). It is grey, with the reason beside it, while
  diagnostics wait for an engine restart or have stopped.
- The time recorded is that of the **press, not of the gap**. FM is heard within
  a second or two; a stream 10 to 60 seconds after the engine played it. Search
  backwards from the press.
- Another press while a capture still collects is added to it, by whoever; the
  collection then lasts longer, at most 150 seconds. No second capture is made.
- **Partly complete** means that some evidence was not available; the details
  name it. Missing evidence is not proof that everything was healthy.

A capture is a folder in `/var/lib/isadoraair/audio-gaps/captures`; no database
record belongs to it. The download is a zip with a README. Passwords, tokens,
network and mail addresses are removed from the texts, and it contains no audio,
but it does name titles, services and times: treat it as internal.

**Limits.** All captures together use at most the storage set above, and there
are at most 100. Room is made before a capture is accepted, for all it may ever
take (the history as it is, plus 24 MB): the oldest are deleted, automatic ones
first. If that is not enough, nothing is deleted and the button says why it was
refused. The same holds when the disk would keep less than 2 GB free. What a
failed deletion leaves behind still counts and is tried again. A capture that is
collecting or being downloaded is never deleted; one that runs out of room
keeps what it has and becomes **partly complete**. Nightly backups do not
include captures.

On the command line, for the running history or an unpacked download:

```bash
cd /opt/isadoraair && venv/bin/python manage.py analyze_audio_gap "YYYY-MM-DD HH:MM:SS" --window 30
```

```bash
cd /opt/isadoraair && venv/bin/python manage.py analyze_audio_gap "YYYY-MM-DD HH:MM:SS" --path /path/to/unpacked/capture
```

## The rolling history

`/run/isadoraair/audio-gap-history` holds one gzip file a minute, JSON lines, as
long as it lies in RAM (tmpfs). If it does not, nothing is recorded and the
Monitoring page says so; it is never written to a disk instead. Whole minutes
are dropped when they are older than the history setting, or when the files
exceed the memory limit or a quarter of the free space of `/run`. Each file
begins with a `session` record, so an engine restart is visible; an encoder
restart shows as a `frame_count` that starts again. `status.json` beside the
files says how far back the history reaches.

Beside the 20 Hz records of the audio chain there is one `host` record a second:
CPU, I/O and memory pressure (PSI), CPU use and runnable tasks, swap, disk
latency and activity, the longest wait of an engine thread for a CPU, how late
the engine's main loop ran, and the services that used most CPU. Jobs that ran
at the time stand in `jobs.json` of a capture. **Coincidence is not a cause.**

## Silences at the mixer output

While diagnostics are on, each silence of at least 100 ms below -60 dBFS (peak
of all channels) at the mixer output, before StereoTool, becomes one line in
`/var/lib/isadoraair/audio-gaps/silence-events.jsonl`: start, end, duration,
decks with Track, occurrence and position, Auto or Manual, and a circumstance:

| Circumstance | Meaning |
|---|---|
| `within_item` | the same items played before and after: usually the recording itself |
| `at_transition` | the decks changed during the silence |
| `nothing_playing` | Auto, and no item was playing |
| `manual_idle`, `deck_paused`, `fade_to_stop`, `engine_startup`, `engine_shutdown` | known and intended |

Such a line says that there **was** silence, never that it was a fault. A gap
heard on the air without a line here arose after the mixer. The log is bounded
to two files of 2 MB and 30 lines a minute.

## Automatic captures

Off by default. When on, only facts about the transport start one: the program
timeline jumped or GStreamer marked a discontinuity (A), the state of A, B or C
left `RUNNING`, or the pointer of B or C went back or stood still for 100 ms or
more. Silence, fades, pauses and mere lateness never do; D never does, because
dsnoop hides its application side. Nothing counts in the first 30 seconds after
a start. At most one in 15 minutes and six a day.

## Interpreting analyzer output

- **Pre-StereoTool evidence** covers PTS continuity, DISCONT, Engine buffer
  progress, sink rendering, queue runway, and A.
- **A/B/C/D telemetry** reports state, pointer deltas and resets, delay/avail
  extrema, fast-sample read errors, and the largest pointer stall retained
  inside each JSON interval.
- **ALSA runway evidence** applies most directly to A's playback queue.
- **B discontinuity with healthy A** points toward pre-ST snd_aloop capture or
  StereoTool input.
- **C discontinuity with healthy A/B** points toward StereoTool processing or
  output.
- **D discontinuity with healthy A/B/C** points toward the post-ST loopback or
  Liquidsoap input boundary, subject to the dsnoop limitation above.
- **Arrival jitter and sampler lateness** are advisory scheduling context.
  Arrival jitter alone is not an audible-artifact diagnosis.
- **Notable samples and journal correlation** identify exact timestamps worth
  comparing with service jobs, errors, or operator reports. Temporal proximity
  alone does not establish causation. Since r0194 the encoder's audio is read where it arrives in blocks of about a
  second; ordinary blocks are not notable. The encoder is listed when nothing arrived for 2.5 s, and
  `encoder audio fell behind by … ms` names a moment after which its audio stayed at least 250 ms behind the clock, as
  after a loss. Losses under about 300 ms are not reliably visible in this telemetry. A list of more than 80 samples keeps the 80 nearest
  to the time asked for.

`No transport-level discontinuity evidence detected` means exactly that. It
does not mean `no audible artifact occurred` and does not establish PCM-content
integrity.

## Resource cost

Measured on a 12-core station with its own records, r0193 beside r0194:

| | r0193 | r0194 |
|---|---|---|
| Diagnostics off | nothing added | nothing added |
| Diagnostics on, CPU of one core | 5.6 % | 6.2 to 6.8 % |
| History | about 4.5 minutes | 20 minutes |
| RAM for the history | 16 MB | about 8 MB, never above the limit |
| Written to disk continuously | nothing | nothing (one short line per silence) |

Details: `docs/engineering/r0194/BENCHMARKS.md`.

## 2026-09-26 11:15 CDT incident

The first naturally heard incident after r0087 activation occurred at
approximately 11:15 CDT. Retained evidence showed continuous Engine/GStreamer
PTS, no DISCONT, advancing Engine and sink buffers, ALSA A in `RUNNING`, and a
minimum A delay of 7,728 frames (about 175.24 ms). There was no A starvation,
pointer reset, XRUN, Engine recovery, or track boundary. This materially
disfavors Engine producer starvation and Engine-side playback underrun.

It does not exclude B/C/D behavior, StereoTool processing, PCM-content defects,
FM-only output behavior, or downstream distribution. The post-ST Aircheck
(recorded by the then Liquidsoap-hosted Legacy Aircheck, since retired) showed no gross collapse but was lossy HE-AACv2 and cannot exclude a 5-20 ms
underlying artifact.

The preserved evidence archive is stored durably at:

```text
/var/lib/isadoraair/reports/isadoraair-audio-gap-20260926-111500-CDT-evidence-final.tar.gz
SHA-256 ca6777e0bf82ef4b8074fd7df14523158e650a481c6c6af6a95610f1bab44e59
```

## Open hypotheses

The evidence still permits:

- snd_aloop capture-side timing;
- StereoTool internal processing or resampling/time correction;
- post-ST ALSA transport behavior;
- CPU P-state/C-state interaction with a timing-sensitive boundary;
- snd_aloop timer-source behavior;
- an FM-only D10s/USB output-path artifact; and
- downstream encoder, distribution, or monitoring behavior.

A track transition, weather/road generation, metadata update, database task, or
other short workload may be a stimulus without being the root cause. The 11:15
incident occurred mid-song, so track transitions cannot explain every event.
