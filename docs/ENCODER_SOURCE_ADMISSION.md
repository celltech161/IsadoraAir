# Shared airtap source admission (roadmap 1.26-A)

`airtap` is a dsnoop capture over one snd-aloop substream. The first program to
open it sets the loopback's format and rate. A reader that opens while the
producer is not running can set values that the producer is then refused.

The encoder manager therefore gates the `airtap` encoder group. Other input
devices behave as before.

## Before a launch

Every launch of the group passes the gate: ordinary, candidate,
last-known-good, rollback and reconciliation, including saved scripts. It reads
the ALSA configuration and `/proc` only, and never opens a device. A launch
needs all of the following:

- the producer substream is RUNNING in native FLOAT_LE stereo;
- its rate equals the station's Audio Pipeline sample rate;
- the shared capture is closed, or already open with that same format, rate and
  channel count.

At a station whose Legacy encoder converts through ALSA `plug`, the gate judges
the physical 48 kHz geometry, not the converted rate.

`airtap` may name its dsnoop or define it inline under a `plug`; both resolve to the same
capture and are gated alike. If the definition cannot be resolved, the group waits, because
an unresolved definition proves nothing about what it opens. Only a definition that
resolves to a terminal type other than dsnoop (direct hardware, null, a file, a sound
server), or to a dsnoop over a card that is not snd-aloop, is exempt. The manager logs
that once and launches as before. A wrapper such as `route` or `softvol` over the dsnoop
is not followed and therefore waits; the station check reports it.

## After a launch

Until it is verified, the new Liquidsoap child is checked every 0.1 seconds.
The manager does one thing at a time, so another group's launch or preflight
can delay a check by its own duration. At start-up the `airtap` group is
launched last. The child
is verified when that exact process holds and maps the capture device for at
least one second, while the capture carries the producer's geometry. Candidate
and rollback probation, including their deadlines, start only then.

The manager stops that child, and no other process, if:

- the producer stops, restarts or changes before verification;
- the capture is negotiated with different values; or
- no verified attachment appears within 45 seconds.

## What a source wait changes

A source wait is not a failure. It does not advance the failure backoff, reject
a candidate, fail a rollback or change the last-known-good configuration.

| Situation | Next attempt |
| --- | --- |
| Source not ready, so nothing was launched | every 5 seconds |
| A launched child was released | 5, 10, 30, 60, then every 120 seconds |
| No attachment within 45 seconds | after 120 seconds |

A running child is never stopped for a configuration change while the producer
is not ready. A candidate or rollback child that exits, or misses its deadline,
after its source changed is also treated as a source wait. A child that fails
while the source is unchanged follows the existing failure and rollback rules.

Monitoring reports a source wait as a warning for 120 seconds and as critical
after that. The Encoder admin page and the group state file give the reason.

## Station check

Run this on the station **before** installing a release that restarts the
encoder manager with this gate. The installed release may not have the command
yet, so run it as the station account from a separately verified checkout of the
target release. It needs no `.env` or database. Give it the station's Audio
Pipeline sample rate:

```bash
cd "$release_checkout" && python3 -m encoders.services.source_admission --rate "$station_rate"
```

After installation the same check, with the rate read from the database, is:

```bash
cd /opt/isadoraair && venv/bin/python manage.py check_airtap_admission
```

Both change nothing and open no audio device. `ready` or `not_applicable` means
the manager would launch now. `defer` exits with an error and states what does
not match. Resolve it first: after a restart with that verdict, this group's
destinations stay off air until the source matches. Check that the Audio
Pipeline sample rate equals the rate the producer actually uses.

## Not covered

A reader that is already attached when the producer later changes format or rate
is roadmap 1.26-B. The gate does not release or re-acquire a verified running
reader.
