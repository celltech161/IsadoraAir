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

## Jiter

`jiter` (Pydantic's JSON parser) parses a waveform file in about a fifth of the time of Python's own parser. It is pinned
in `requirements.txt`, has no dependencies of its own, and had no published vulnerability when this was written.

- It is optional at run time. Without it the scan gives the same results more slowly, and the site is unaffected.
- It is told to refuse NaN, Infinity and incomplete documents. What it refuses goes to Python's parser, whose verdict
  counts, so its stricter rules lose no Track.
- It can keep strings from one document for the next. That is switched off: nothing here gains from it.
- Only the scan uses it, on the station's own waveform files; a test enforces that.
- The updater does not install it: [hidden_track_detection/JITER_INSTALLATION.md](hidden_track_detection/JITER_INSTALLATION.md).

## What a scan costs

At KOGR (SSD, 30,496 Tracks) the page took 158.5 s with r0187 and 33 s with this release. A hard disk that has to fetch every
waveform file spends its time there instead, which this release does not change; looking up each audio file adds a little.

This optional command measures 300 random Tracks. It only reads, and needs about half a minute:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' nice -n 19 ionice -c3 ./venv/bin/python -B manage.py shell -v 0 -c "exec(open('docs/hidden_track_detection/station_benchmark.py').read(), globals())"
```
