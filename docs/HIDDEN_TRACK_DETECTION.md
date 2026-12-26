# Hidden Track Detection

Reports > Hidden Tracks looks for a long quiet gap followed by sustained audio in the waveform files the analyzer has
already written. It decodes no audio, stores nothing and changes nothing. Code: `library/services/hidden_track_detection.py`.

## What decides

`detect_hidden_track_candidates` alone decides, with the thresholds on the form. Before it, `can_contain_gap` looks at the
runs of quiet windows with NumPy and drops a Track only if no quiet span is long enough and late enough, by the detector's
own arithmetic. About 99.5 % of a music library ends there. `test_hidden_track_speed` holds the two together.

## Which waveforms count as reliable

`waveform_cache.validate_payload` gives the same verdict as everywhere else: the waveform must have been made from the
Track's audio file as it is now (path, device, inode, size and times). Strict, range and incomplete-last-frame
verification all count. The audio file is only looked up, not opened.

| Waveform | Scan |
|---|---|
| Verified | Scanned |
| Readable, but not verified: audio changed or missing, older format, contradicts the Track | Scanned; any result is marked **unverified**, and the Track is listed under "not covered reliably" |
| Missing, unreadable or without usable levels | Skipped, and listed there with the reason |

Nothing is reanalyzed automatically.

The scan does not check the values of the waveform picture (`samples_left`, `samples_right`), which it does not use.

## Mono waveforms from before r0181

D4-P measured mono sources 3.01 dB too low until r0181. `stereo_analysis.threshold_shift` recognizes such a waveform, and
the scan raises its levels by that much. Digital silence (-120 dB) stays. Stereo, Legacy, corrected mono and unknown
waveforms are used as they are. Levels were rounded when they were stored, so one within a few hundredths of a dB of a
threshold can still fall on its other side.

## orjson

`orjson` parses a waveform file in about a third of the time of Python's own parser. It is pinned in `requirements.txt`.

- It is optional at run time. Without it the scan gives the same results more slowly, and the site is unaffected.
- What it refuses goes to Python's parser, so its stricter rules lose no Track.
- It is used only for `loads` on the bytes of the station's own waveform files; a test enforces that. At 3.13.0, the
  newest version when this was written, four published vulnerabilities have no fixed version. Three need `dumps` or a
  `memoryview`, which are not used. The fourth (CVE-2026-111182) lets crafted object keys be confused with others in
  `loads`. The analyzer writes the waveform files, and names that come from outside, such as a file name, are values there,
  never keys.
  Do not use orjson for uploads, requests or anything fetched, and check for a fixed version at each release.

## What a scan costs

At KOGR (SSD, 30,478 Tracks) the page took 158.5 s with r0187 and 30 s with this release. A hard disk that has to fetch every
waveform file spends its time there instead, which this release does not change; looking up each audio file adds a little.

This optional command measures 300 random Tracks. It only reads, and needs about half a minute:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' nice -n 19 ionice -c3 ./venv/bin/python -B manage.py shell -v 0 -c "exec(open('docs/hidden_track_detection/station_benchmark.py').read(), globals())"
```
