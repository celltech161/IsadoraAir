# Station audio pipeline sample rates

From r0155 the station pipeline rate (Admin > Hardware > Audio Pipeline,
`AudioPipeline.sample_rate`) is **44,100 Hz or 48,000 Hz**. 48 kHz is the default
and the recommended general-purpose rate. The supported set is defined once in
`hardware/rates.py`; the Aircheck recorder's native rates
(`aircheck/manual/config.py`) are tested to match it.

## Not restricted

Imported media rates, decoding and resampling, track analysis, codec and
transport rates (for example the streaming encoders' 44.1 kHz AAC input and the
48 kHz Opus monitor return), Remote DJ transport, and StereoTool or MPX output
rates are independent of the station rate and unchanged.

## Stations that still store 32, 88.2 or 96 kHz

Nothing rewrites a stored retired rate: the migration
(`hardware.0013_audiopipeline_supported_sample_rates`) changes choices and help
text only, and the engine keeps running at the stored rate.

* The Admin page shows the real stored rate, labelled unsupported, with a
  warning.
* Saving other settings on the page keeps that rate and does not restart the
  engine.
* The only change allowed is to 44.1 or 48 kHz. That save goes through the
  existing confirmation and engine restart safeguard, like any rate change.
* The Aircheck recorder already refuses to run at a retired rate.

## Changing the station rate

A rate change is not complete when the Admin page is saved. The engine, ALSA
loopback and shared capture (`/etc/asound.conf`), streaming encoders, the
Aircheck recorder and StereoTool must all be reconciled to the new rate in a
maintenance window. The order and the open questions are in the sample-rate
audit; the procedure has not yet been verified natively and must not be treated
as a tested runbook.
