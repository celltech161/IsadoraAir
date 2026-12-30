# r0194: what existed before (audit of r0193)

| Subject | r0193 |
|---|---|
| Collection points | Engine: pad probe before StereoTool (PTS, DISCONT, buffer age), queue level, sink progress; ALSA A/B/C/D through procfs. Encoders: Liquidsoap callback after StereoTool, written to `post_stereotool_audio.json` |
| Intervals | B/C/D 200 Hz reduced to 20 Hz records; A and the rest 20 Hz; encoder state counted in the audio callback, written 20 times a second (since r0194: 4) |
| Rotation | two JSON-lines files of 8 MiB in `/run/isadoraair`, 3,085 bytes a record, 3.7 MB a minute: about 4.5 minutes |
| Who writes | one daemon thread of the engine; the encoder process writes only its own state file |
| Fault found later | the encoder writer called `source.time()`, which takes audio away from the streams ([ENCODER_CONTINUITY](ENCODER_CONTINUITY.md)) |
| Configuration | one Admin switch on the Audio Pipeline page, read at engine and encoder start |
| Analysis | `manage.py analyze_audio_gap` over SSH, before the ring rotated |
| Mixer output | `level` element at 50 ms for the VU meters; no record of silences |
| Monitoring | service states, disk use and CPU of units in `monitoring_state.json`; no pressure or latency |
| Aircheck | HE-AAC v2 64 kb/s after both loopbacks: shows gross gaps, not defects below about 50 ms |
| Storage | `/run` is tmpfs on the station inspected; no continuous disk writes |

Kept: the thread, its sampling, the record format, the switch, the analyzer and its reading of old files. Replaced: only
the two-file ring. No second collector was added; the host record and the silence log run on the existing thread.
