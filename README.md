# IsadoraAir

**Open-source, browser-operated radio automation and station management for terrestrial, community/NCE, and internet stations.**

IsadoraAir runs a radio station's day-to-day operation from a web browser on a single Linux host: music library management, schedule programming and automatic log generation, a real-time dual-deck GStreamer playout engine with crossfading, live assist, studio and remote microphones, voice tracking, FX carts, streaming encoders, an independent Aircheck recorder, RBDS/RDS, weather and alert integration, station monitoring, reporting, and a trusted, managed update system.

It was built at [Oak Grove Radio](https://oakgroveradio.com) 98.5 (KOGR-LP, Minneapolis, KS) to replace a Windows-based NextKast OnAir + MagicRDS workflow. The design target is the space between lightweight desktop automation and a large traditional broadcast-automation plant: enough station-wide automation to run a real LPFM/community facility day to day, while keeping normal operation available from any browser and the source fully open.

## Screenshots

Both screenshots are the real application interface rendered with invented demonstration data (no station content, artwork, network addresses or credentials).

**Studio Console** — two playback decks with waveforms, cue/next-start markers and album art; program-level meter and listener statistics; Aircheck, microphone, Auto/Manual, calibration and Remote DJ controls; Start Next; the Coming Up queue with NEXT placement and Swap; and FX Carts.

![The IsadoraAir Studio Console showing a playing deck, an up-next deck, the Coming Up queue and the FX Carts panel](docs/screenshots/console.png)

**Music Library** — search, category and Ready-to-Air filters, sortable columns, CSV export, bulk editing (shown with three rows selected), import, and the Library Reconciliation entry point.

![The IsadoraAir Music Library with search and filter controls, a bulk-edit toolbar and a populated track table](docs/screenshots/library.png)

## Who it's for

IsadoraAir is aimed at LPFM, NCE/community, small commercial, and internet-radio operations that want station-wide automation — scheduling, playout, streaming, RDS, monitoring, reporting — without a full traditional broadcast-automation plant or a per-workstation licensing model.

It is **not** aimed at large-market or multi-studio broadcast groups that need deep hardware-plant integration, or at stations whose primary requirement is a full commercial traffic/billing system (see [Not implemented](#not-implemented-yet) and [Where IsadoraAir fits](#where-isadoraair-fits)).

## Project status

IsadoraAir is developed around, and runs, a working radio station. It is published for others to learn from, adapt and run themselves; it is **not a supported product** (see [Support & Community](#support--community)). This README distinguishes what exists in the code from what is switched on by default:

* **Implemented and in everyday use** at the reference station: the playout engine, Library, scheduling and log generation, Console, streaming encoders, RBDS, Monitoring, Reports, weather ingestion, the Update Center, and backup/restore.
* **Implemented but off by default** (a station must configure and enable them): Remote DJ, Remote DJ automatic reconnect, Hour Refill, AMBER-family alerts, the independent Aircheck recorder, web requests, native spoken/produced content types, and the native active-message airing path (which is closed until a later cutover).
* **Not implemented:** see [Not implemented yet](#not-implemented-yet).

## Features

**Playout engine**
- A standalone GStreamer process (`manage.py run_engine`) with dual-deck playout and real crossfading timed off each track's own analyzed cue-in and next-start points, not a scripted fade curve
- Automatic and manual operation: Auto follows the generated log and crossfades on its own; Manual (an operator toggle, also taken automatically while a microphone is live when enabled) holds the automatic handoff for the DJ. Pause, resume, eject and live seek per deck
- Broadcast-clock hour handoffs honor each hour's scheduled eligibility while letting the already-playing track finish or crossfade naturally; hour boundaries, including the repeated hour at the daylight-saving fall-back, are handled explicitly ([`docs/DST_FALLBACK_CONTINUITY.md`](docs/DST_FALLBACK_CONTINUITY.md))
- Recovery from USB audio-device loss and re-enumeration, with failure containment that isolates a bad playback attempt; an operator-restart safeguard that blocks an engine restart requested from the Update Center, Monitoring or the Audio Pipeline admin while a microphone or Remote DJ session is live, unless a superuser explicitly overrides ([`docs/ENGINE_RESTART_SAFEGUARD.md`](docs/ENGINE_RESTART_SAFEGUARD.md))

**Studio Console and live operation**
- Dual-deck view with click-to-seek waveform, a program-level meter and live listener statistics; the idle deck previews what is coming up
- Full-hour **Coming Up** queue with drag-to-reorder, insert-by-search, per-row **NEXT** placement and in-place **Swap** with a planned airtime preview ([`docs/QUEUE_SWAP.md`](docs/QUEUE_SWAP.md)), an Intro column, and an optional played-items display
- **Start Next** transitions, a manual playlist override (Play Now), and live studio-mic push-to-talk with optional smooth program ducking
- **FX Carts**: one-shot drops, stingers and effects with keyboard shortcuts and per-cart gain, retrigger mode and color; low-latency, polyphonic, isolated from deck playout, and synchronized across every open console; a cart's audio file is chosen by upload, by typing its path, or with the Admin's Browse Server picker ([`docs/FX_CARTS.md`](docs/FX_CARTS.md))
- **Aircheck** start/stop and elapsed time from the Console (see Aircheck below)

**Remote DJ over WebRTC** *(off by default)*
- A browser-based remote console lets a DJ connect from a phone or laptop, hear program audio on a mix-minus return, and talk over a gated remote mic, with queue authority to run a complete show remotely
- Server-enforced roles and capabilities, short-lived signaling tokens, optional scheduled TalentAssignment windows, active-session re-authorization, and administrator emergency Mute and disconnect controls
- An optional station switch (also off by default) lets the browser start a fresh session after an unexpected disconnect ([`docs/REMOTE_DJ_AUTO_RECONNECT.md`](docs/REMOTE_DJ_AUTO_RECONNECT.md))

**Music Library**
- Import from disk or drag-and-drop upload with tag reading (ID3, Vorbis, MP4/AAC, WAV RIFF LIST-INFO), plus built-in CD ripping (below)
- Waveform generation and automatic cue-in / next-start detection with per-category threshold overrides and a fast re-pick path. Each Track carries eight cue markers (Cue In, Cue Out, Next Start, Intro, Outro, Hook In, Hook Out, Segue) with operator protection so analysis cannot overwrite a hand-set value ([`docs/CUE_MARKERS.md`](docs/CUE_MARKERS.md))
- Searchable, filterable, sortable Library UI with per-track metadata, rotation weight ([`docs/ROTATION_WEIGHTS.md`](docs/ROTATION_WEIGHTS.md)), energy level, Ready-to-Air gate, blocked schedule slots, and RBDS overrides; **Export to .csv** of every Track matching the current filter ([`docs/LIBRARY_CSV_EXPORT.md`](docs/LIBRARY_CSV_EXPORT.md))
- **Bulk editing** with preview-first, single-use-token apply: metadata fields, Related Artists, primary and additional categories (optionally moving the file) and holiday tags, applied per Track so a Track changed since the preview is reported stale and left alone
- Related-artist rotation separation, so a solo cut and a duet by the same performer do not air back-to-back, and a layered album-art resolver (manual override, embedded art, station image, online lookup, station default)
- **Library reconciliation and integrity** (`manage.py reconcile_library`, or the Run Reconciliation button): a read-only scan compares the media tree with the Track database and reports missing, moved, unregistered, duplicate, category-drifted, protected and still-arriving items. From the review page an operator can, after an explicit choice, preview and confirmation: relink a missing Track to its moved file when the decoded audio provably matches; resolve an exact or decoded-audio-equivalent duplicate pair (delete through the commit-safe path); and resolve category drift by moving the file or changing the category. Nothing is repaired automatically ([`docs/LIBRARY_RECONCILIATION.md`](docs/LIBRARY_RECONCILIATION.md))

**CD ripping** (built into Library Import)
- Detect a disc, fetch MusicBrainz album/track metadata into an editable form, rip with AccurateRip verification and a configurable strictness gate; drive offset and staging are admin-editable

**Scheduling and log generation**
- Named **Schedule Profiles** with explicit active and default profiles, recurring Weekly layers and one-date overrides, a 7×24 overview, an Hour Detail editor for exact-minute Rotation or Playlist transitions, and a Past Overrides view ([`docs/SCHEDULE_PROFILES.md`](docs/SCHEDULE_PROFILES.md))
- An hour can be blank (the prior program continues) or partial (for example a lone `11:30 Rotation B`); transitions occur at natural track boundaries and never chop audio at the clock minute
- Configurable rotation weights, optional promotion of new music (off by default), and the New Music Performance and Category Health reports ([`docs/ROTATION_WEIGHTS.md`](docs/ROTATION_WEIGHTS.md))
- Rotations are ordered category slots; Playlists are hand-built ordered lists; holiday-themed weighting has configurable ramps
- The log builder generates one log per wall-clock hour with configurable recency and artist separation (including related-artist identity), lands each hour against the real next-hour boundary, and tops up short hours. Generated logs are created Approved; the Logs page lets an operator review, edit, swap items, and revert a log to draft
- **Hour Refill** (installed, *default Off*) can propose, and once separately enabled install, up to two music tracks when an eject, Start Next, request substitution, Song Swap, skipped missing media, media failure or an interrupted song after a crash leaves an hour short. It is switched on, observed and allowed to install entirely in Django Admin > Hour Refill Policy ([`docs/roadmap/2_27_GENERAL_AVAILABILITY.md`](docs/roadmap/2_27_GENERAL_AVAILABILITY.md))

**Voice tracking and production tools**
- Browser-recorded and edited intro/outro voice tracks (waveform trim, undo, peak normalize) sequenced against each track's cue markers and gated on those markers being set
- **iPortal** production workspace: validated immutable media, a shared browser recorder/editor, confined validation and a sandboxed render service ([`docs/IPORTAL.md`](docs/IPORTAL.md)). Spoken and produced content types and urgent/public-address active messages are installed but inert until a station configures them; native active-message airing is closed and the legacy ogremote path stays authoritative ([`docs/ACTIVE_MESSAGES.md`](docs/ACTIVE_MESSAGES.md))
- One engine-neutral text-to-speech interface shared by weather, road-condition and dedication speech, backed by Kokoro and optional Piper voices; an unconfigured voice fails clearly instead of falling back silently ([`docs/TTS_RUNTIME.md`](docs/TTS_RUNTIME.md))

**Streaming encoders and shared capture**
- A standalone encoder manager drives Liquidsoap to relay program audio to Icecast and Shoutcast (v1/v2) destinations, with Live365 and Radio.co presets, MP3, AAC and Ogg Vorbis formats where the protocol allows, and multiple streams grouped by input device
- Changes are validated and health-qualified before they replace a running encoder, and roll back automatically to the last known good configuration if the new one does not come up healthy
- Live now-playing metadata to every stream; silence detection surfaced to Monitoring; shared-capture admission so the encoders and the Aircheck recorder open the program-audio capture device consistently ([`docs/ENCODER_SOURCE_ADMISSION.md`](docs/ENCODER_SOURCE_ADMISSION.md))

**Aircheck recording** *(independent recorder; disabled until configured)*
- Start and stop from the cassette control on the Studio Console and, for Remote DJs a station grants Aircheck to, the Remote DJ page (gray ready, red recording, yellow finalizing, with elapsed time; the spindles turn while audio is captured). Operators stop the recordings they started; stopping anyone else's or a scheduled recording needs the confirmed, audited station override. A dedicated service (`isadoraair-manual-aircheck.service`) records the actual on-air signal from the shared capture, with no re-decode of a library file
- Scheduled program recording: rules set from the Schedule's cassette marks record a position, every airing of a Rotation or Playlist, or a clock window, following the program's actual air with the station pre-roll and post-roll. Programs are named "Rotation or Playlist Name - YYYY-MM-DD" by default, and the Recordings workspace lists every recorded file with preview, download, Add to Library, Open in Library and Delete ([`docs/SCHEDULED_RECORDING.md`](docs/SCHEDULED_RECORDING.md))
- Selectable encoder presets (HE-AACv2 64 kbps is the default; AAC-LC, MP3 and FLAC are available), staging and destination storage checks, recovery of interrupted recordings, and optional publication to the Library for review
- It needs station-specific configuration and readiness checks before activation ([`docs/MANUAL_AIRCHECK.md`](docs/MANUAL_AIRCHECK.md))

![The Schedule's recording dialog for a Thursday noon position, showing Scheduled, Inherited and Excluded rule badges and the default Program Name "Talk Hour" with the airing's date](docs/screenshots/schedule-recording.png)

*The Schedule recording dialog: the real application interface rendered with invented demonstration data.*

**Weather, severe weather and alerts**
- Native NWS ingestion of current conditions and forecasts, spoken weather products, and weather data fed to RadioText
- Active watches and warnings can fire a configured FX Cart. A single combined spoken **Weather Alert** track carries every currently valid NWS watch/warning and, when enabled, AMBER-family (IPAWS) alert, inserted at the next track boundary without interrupting or mixing over audio ([`docs/WEATHER_ALERT_COMBINED.md`](docs/WEATHER_ALERT_COMBINED.md)). AMBER-family alerts are off by default
- Road-condition ingestion (KDOT/KanDrive) generates consolidated spoken reports with coverage filters and stale-feed notification

**Now Playing, stream metadata and RBDS/RDS**
- Now-playing pushed to every stream and, through a native timer, to TuneIn AIR
- Program Service (PS) and RadioText (RT/RT+) to an RDS encoder over UECP or StereoTool's ASCII dialect, with Static, Manual or Generated PS modes, Long PS, per-category PTY/PTYN override and promo rotation; Monitoring shows the resolved PS/RT/PTY and connection state

**Monitoring**
- Service, system (disk, CPU, memory, temperature), audio-silence, encoder-group, Shoutcast listener, RBDS, weather-fetch and transmitter-telemetry checks with debounced email/SMS alerting, and guarded restart of monitored services from the dashboard
- Runtime and version-skew visibility, backup-recovery assurance (readable database catalog, provenance, remote promotion), Aircheck recorder readiness, and independent self-health so a wedged poller cannot present a stale all-clear

**Reports**
- SoundExchange NCE Report of Use, a plain-summary format and a raw-CSV audit dump, built from an append-only `PlayEvent` ledger; ISRC population at import with a MusicBrainz backfill; station-owned Tuning Hours; listener-statistics charts; hidden-track detection

**Web song requests, ogremote and syndicated programming**
- Web song requests: catalog sync, request lifecycle and recency-aware in-place queue fulfillment are native, with optional spoken dedication intros. Only the public request form lives on a separate listener-facing site ([`docs/WEB_REQUESTS_INTEGRATION.md`](docs/WEB_REQUESTS_INTEGRATION.md))
- The receiving side of the separate ogremote newsgathering tool is native
- Syndicated programming is **ingested by companion scripts outside this repository** (the repository ships the systemd units and the Library side); a native, operator-managed recurring-ingest system is not implemented ([`docs/companion-projects/README.md`](docs/companion-projects/README.md))

**Users, permissions and administration**
- Groups bind named station Roles to granular Capabilities, enforced server-side on operational endpoints; schedule-restricted talent can additionally require an active TalentAssignment window ([`docs/AUTHORIZATION.md`](docs/AUTHORIZATION.md))
- Django admin organized into Library / Traffic / Config / Logs with an editable nav menu and theme; selected operational settings editable with explicit saved-versus-running state; password-reset and invite flows, an outgoing-email audit log, and login lockout

**Trusted Update Center, backup and recovery**
- Staff can inspect release state; installation is superuser-only. Declarative release manifests from a fast-forward-only release history are validated against the checkout, schema, prerequisites and protected-runtime compatibility before an install is offered. Protected updater releases carry offline-signed attestations, and a separately installed backend re-authorizes and applies only release-declared actions. Dirty, divergent or untrustworthy state fails closed ([`docs/UPDATE_CENTER.md`](docs/UPDATE_CENTER.md))
- Nightly repo-managed backup of the database, application, configuration and recovery-critical content, uploaded off-box over SFTP, with a weekly remote round-trip verification
- Disaster recovery: a full offline whole-machine *software* restore has passed end to end on a clean Ubuntu 26.04.1 target. *Physical* bare-metal recovery is not yet fully qualified ([`docs/DISASTER_RECOVERY_STATUS.md`](docs/DISASTER_RECOVERY_STATUS.md), [`docs/DISASTER_RECOVERY_PHYSICAL_ACCEPTANCE.md`](docs/DISASTER_RECOVERY_PHYSICAL_ACCEPTANCE.md))

## Architecture

IsadoraAir is a set of cooperating long-running processes on one host, coordinated through PostgreSQL and small file-based state under `/run/isadoraair`:

```mermaid
flowchart LR
    B["Browsers<br/>Console · Library · Admin · Remote DJ"] -->|HTTPS| N["nginx"]
    N --> G["Gunicorn / Django"]
    G <--> P[("PostgreSQL")]
    G <-->|"bounded file IPC"| E["Playout engine<br/>(GStreamer)"]
    E -->|"program audio (ALSA)"| C["Shared capture"]
    C --> L["Encoder manager<br/>(Liquidsoap)"] --> S["Icecast / Shoutcast"]
    C --> A["Independent Aircheck<br/>recorder"]
    E --> R["RBDS client"] --> X["RDS encoder"]
    M["Monitoring service"] -. health checks .-> G & E & L
    U["Update Center +<br/>protected updater"] -.-> G
```

```
IsadoraAir (Django 5.2 LTS)
├── isadoraair/             # Settings, shared operational config, logical TTS voices
├── library/                # Library, scheduling, logs, Console, Remote DJ, reports
│   └── services/engine.py  # GStreamer playback engine (standalone process)
├── authz/                  # Roles, capabilities, talent windows, authorization audit
├── hardware/               # Audio I/O, ducking, stable device identity
├── encoders/               # Liquidsoap encoder manager, provider presets, LKG rollback
├── aircheck/               # Independent Aircheck recorder service and recording history
├── monitoring/             # Health checks, release skew, self-health
├── rbds/                   # UECP/ASCII RDS client
├── weather/, weather_ingest/, road_conditions/   # NWS/AMBER, forecasts, road reports
├── webrequests/, ogremote/ # Web song requests; ogremote receiving side
├── production/, spoken/, produced_content/, active_messages/   # iPortal substrate and content domains
├── updatecenter/           # Release planning and managed-update UI
├── deploy/                 # systemd units, nginx, backup/restore, release manifests, protected updater
└── docs/                   # Runtime baseline, operator runbooks, design contracts
```

## System requirements

**Demonstrated baseline** (what the code is tested and run against; [`docs/RUNTIME_BASELINE.md`](docs/RUNTIME_BASELINE.md)):

| Component | Version |
|---|---|
| Operating system | Ubuntu 26.04 LTS (the supported baseline; other Debian/Ubuntu releases may work but are not part of the reproducibility/restore baseline) |
| Python | 3.14 as shipped by Ubuntu 26.04 |
| Django | 5.2 LTS (`requirements.txt` pins the exact release) |
| PostgreSQL | 18 |
| GStreamer | 1.28.x from Ubuntu packages (PyGObject) |
| Liquidsoap | 2.4.x from Ubuntu packages |
| Also | nginx, ALSA, ffmpeg, mutagen; fdkaac for HE-AAC/AAC presets (pinned build recipe in `deploy/`) |

**Hardware.** No minimum hardware specification has been established or tested. The reference installations are single Linux hosts with ALSA audio interfaces. A USB or PCIe audio interface for the program output and microphone, and (optionally) an optical drive for CD ripping and an RDS encoder, are what the code integrates with. Treat sizing as something to measure on your own station.

**Recommended practice** (not a tested requirement): off-box backup storage, a separate persistent volume for the Library and Aircheck recordings, and public TLS in front of nginx if the console is reachable from the internet.

## Getting started

[`deploy/packages-ubuntu-26.04.txt`](deploy/packages-ubuntu-26.04.txt) is the authoritative package manifest for a production or recovery install, and [`deploy/README.md`](deploy/README.md) is the authoritative guide to systemd units, nginx and placeholders. The walkthrough below gets a fresh box to audible playback for evaluation.

### 1. System packages

```bash
# Core runtime, build tools, database, web server, and Git
sudo apt install postgresql nginx git \
  python3 python3-venv python3-dev build-essential

# GStreamer playback + Remote DJ WebRTC (gstreamer1.0-nice is required by webrtcbin)
sudo apt install python3-gi gir1.2-gstreamer-1.0 gstreamer1.0-tools \
  gstreamer1.0-alsa gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
  gstreamer1.0-plugins-bad gstreamer1.0-libav gstreamer1.0-nice

# Streaming encoders, ALSA utilities, and audio analysis
sudo apt install liquidsoap alsa-utils ffmpeg

# CD ripping toolchain -- optional if the box has no optical drive
sudo apt install whipper cdparanoia flac libdiscid0
```

`postgresql-contrib` and `libpq-dev` are not direct requirements (the project uses the `psycopg2-binary` wheel). For HE-AAC/AAC Aircheck and encoder capability, use the pinned `deploy/build_fdkaac.sh` recipe and validate it with `deploy/check_he_aac.sh`; do not substitute an unverified codec package. The manifest also defines optional groups for CD ripping, Kokoro TTS, encrypted recovery credentials and companion jobs.

### 2. ALSA loopback (only if using StereoTool or another external processor)

The engine can feed a virtual ALSA loopback that StereoTool reads from. This needs three `snd-aloop` instances at fixed indices, not just `modprobe snd-aloop`; see the header of `deploy/isadoraair-aloop.conf` and [`docs/ALSA_DEVICE_INVENTORY.md`](docs/ALSA_DEVICE_INVENTORY.md):

```bash
echo snd-aloop | sudo tee /etc/modules-load.d/snd-aloop.conf
sudo cp deploy/isadoraair-aloop.conf /etc/modprobe.d/isadoraair-aloop.conf
sudo modprobe snd-aloop
# `cat /proc/asound/cards` should show three "Loopback" entries at indices 0, 3, 4
```

### 3. PostgreSQL, runtime directories, clone and environment

```bash
sudo -u postgres psql <<'SQL'
CREATE USER isadoraair WITH PASSWORD 'change-me-in-.env';
CREATE DATABASE isadoraair OWNER isadoraair;
GRANT ALL PRIVILEGES ON DATABASE isadoraair TO isadoraair;
SQL

sudo mkdir -p /srv/isadoraair/music /srv/isadoraair/waveforms
sudo mkdir -p /var/lib/isadoraair/weather /var/lib/isadoraair/reports
sudo chown -R youruser:youruser /srv/isadoraair /var/lib/isadoraair   # the account that runs the services

sudo mkdir -p /opt/isadoraair && sudo chown youruser:youruser /opt/isadoraair
git clone https://github.com/celltech161/IsadoraAir.git /opt/isadoraair
cd /opt/isadoraair
python3 -m venv venv --system-site-packages   # keeps the OS PyGObject visible
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` and set at least `SECRET_KEY` (required in production; generate one with Django's `get_random_secret_key`), `DB_PASSWORD` (the password above), `LIBRARY_ROOT`, and a real contact address in `MUSICBRAINZ_CONTACT` if you use MusicBrainz features. After bootstrap, selected keys (SMTP, library/waveform/weather/report paths, MusicBrainz contact) can be edited from Django admin with explicit saved-versus-running state. `/run/isadoraair/` is created by the tmpfiles configuration in `deploy/` when the systemd units are installed.

### 4. Database, administrator, library and analysis

```bash
python manage.py migrate
python manage.py createsuperuser
python manage.py check_categories              # lists library folders whose Category does not exist yet
python manage.py import_songs /srv/isadoraair/music
python manage.py analyze_tracks                # waveforms and cue points; a large library can take hours
```

The Category is taken from the top-level folder under `LIBRARY_ROOT` (`Rock/Artist/Album/01 Track.mp3`). Create Categories in `/admin/library/category/` before importing; `check_categories` tells you which are missing.

### 5. Run the web app and engine

For a first-run smoke test, run them in two shells (the web server alone plays nothing):

```bash
python manage.py runserver 0.0.0.0:8000   # web UI
python manage.py run_engine               # the GStreamer playout engine
```

Open `http://<your-box>:8000/`, sign in as the superuser, and build a log. Optional long-running processes, none required for basic playback: `run_encoders` (Icecast/Shoutcast relay), `run_rbds` (RDS text), `run_monitoring` (health checks). The independent Aircheck recorder is a separate service and stays disabled until configured ([`docs/MANUAL_AIRCHECK.md`](docs/MANUAL_AIRCHECK.md)).

### 6. Production

For production, run each process as its own systemd unit, with nginx and the timer-driven jobs (analysis, backup, pruning, weather, road conditions, web requests), by following [`deploy/README.md`](deploy/README.md). Managed releases use the protected Update Center path described in [`docs/UPDATE_CENTER.md`](docs/UPDATE_CENTER.md); do not render `deploy/updater_runtime/` with the ordinary unit loop. Then run the read-only baseline preflight:

```bash
python manage.py check_deploy_baseline
```

Backup and restore: [`docs/DISASTER_RECOVERY.md`](docs/DISASTER_RECOVERY.md) and [`docs/DISASTER_RECOVERY_RESTORE.md`](docs/DISASTER_RECOVERY_RESTORE.md).

## Running tests

Tests run **only** through the guarded runner, which executes the whole run in a kernel sandbox with a disposable PostgreSQL server and no view of station storage, so a test can never touch a real database or media tree. It requires bubblewrap, the PostgreSQL server binaries and a systemd user manager ([`docs/TEST_ISOLATION.md`](docs/TEST_ISOLATION.md), [`docs/DEVELOPMENT_DATABASE.md`](docs/DEVELOPMENT_DATABASE.md)):

```bash
production/tests/run_with_validation_service.sh /path/to/venv/bin/python manage.py test webrequests
```

Do not run Django tests with a bare `manage.py test`, `manage.py shell`, or a plain `unittest` runner against a database that holds station data. Set `PYTHONUNBUFFERED=1` when redirecting the output to a file.

## Migrating from NextKast, Rivendell, or another automation system

This is a lay of the land, not an import tool. Your music library moves with you: point `import_songs` at the tree you already have (mutagen reads MP3, FLAC, WAV, M4A, Ogg, MP2, AIFF and ALAC), and the top-level folder becomes the Category. Rotations (ordered category slots filled by weighted pick with recency separation) and Playlists (curated ordered tracks) are separate concepts, roughly parallel to Rivendell's Clocks versus Logs; an exact-minute `ScheduleBlock` inside a Schedule Profile layer produces one generated log per wall-clock hour. There is no per-operator workstation install: everything is web-based, Roles and Capabilities decide what each operator may do, and an authorized operator can run a live shift through the Remote DJ console. Commercial-style traffic (underwriting, affidavits, spot rotation) is not implemented; the admin "Traffic" section is programming-side (Rotations, Playlists, ScheduleBlocks). There is no license fee or per-seat cost (AGPLv3).

## Where IsadoraAir fits

A factual comparison against systems stations evaluating IsadoraAir are likely also looking at. This is positioning, not a "better than" claim; each is a real, maintained system with its own strengths.

| System | Model / emphasis | Relative to IsadoraAir |
|---|---|---|
| **IsadoraAir** | Open-source Linux, browser-first station automation for terrestrial/community and streaming. | Integrated Remote DJ, RDS, monitoring, royalty reporting, requests, and local weather/road workflows. Commercial traffic, generalized live-source workflows and some advanced programming functions are not implemented. |
| **[Rivendell](https://www.rivendellaudio.org/)** | Open-source Linux, mature traditional broadcast automation with broad third-party plant integration. | More established in large/traditional broadcast-plant workflows and hardware integration; IsadoraAir emphasizes web operation and a smaller community-station model. |
| **[NextKast OnAir](https://www.nextkast.com/onAir/)** | Commercial all-in-one with traffic/billing, advanced scheduling, triggers, synchronization, remote tools and more. | IsadoraAir trades that breadth for an open Linux/web stack with no proprietary seat or module licensing. |
| **[PlayIt Live](https://www.playitsoftware.com/Products/Live)** | Windows automation with a free core and premium modules. | A different deployment model rather than a strict superset either way; adverts/traffic and generalized external control are not implemented in IsadoraAir. |
| **[SAM Broadcaster](https://spacial.com/sam-broadcaster-pro/)** | Windows, principally Internet-radio automation. | IsadoraAir is more oriented toward a complete terrestrial/community station workflow (scheduling, RDS, transmitter monitoring, reporting). |

## Not implemented yet

These are direction, not shipped features. In particular, the following are **not** part of the current implementation: scheduled program recording tied to `/schedule/` blocks (2.1-B), Talent Skimmer (2.1-C), further Console refinements (2.1-D), a rolling broadcast archive (2.0), and any community-television or video automation.

- Commercial traffic: underwriting, PSA scheduling and reconciliation, affidavits
- Native managed recurring/syndicated ingestion; generalized LiveSource / satellite / network-program input; external mixer integration and Studio-to-Remote-DJ talkback
- Library import-from-reconciliation and asset expiration / maximum-air rules
- Full-day log editor, advanced music-scheduling rules, overlay sweepers, audience-response weighting, bounded timing optimization, dynamic hook/teaser generation
- Portable export/import of schedules, rotations and playlists; an interactive fresh-machine installer
- A general action/trigger framework; sports and special-event override scheduling; terrestrial-versus-stream content substitution; external scheduler log import
- Dedicated STL/contribution transport outputs and a PAD/Now-Next event API; automated podcast/RSS publishing from Airchecks
- Two-node hot-standby playout; a second bare-metal restore drill to close physical recovery qualification

## Documentation

| Topic | Where |
|---|---|
| Install and deployment | [`deploy/README.md`](deploy/README.md), [`docs/RUNTIME_BASELINE.md`](docs/RUNTIME_BASELINE.md), [`docs/RUNTIME_PROVISIONING.md`](docs/RUNTIME_PROVISIONING.md) |
| Updates and protected runtime | [`docs/UPDATE_CENTER.md`](docs/UPDATE_CENTER.md) |
| Backup and disaster recovery | [`docs/DISASTER_RECOVERY.md`](docs/DISASTER_RECOVERY.md), [`docs/DISASTER_RECOVERY_STATUS.md`](docs/DISASTER_RECOVERY_STATUS.md) |
| Scheduling | [`docs/SCHEDULE_PROFILES.md`](docs/SCHEDULE_PROFILES.md) |
| Library integrity and cue markers | [`docs/LIBRARY_RECONCILIATION.md`](docs/LIBRARY_RECONCILIATION.md), [`docs/CUE_MARKERS.md`](docs/CUE_MARKERS.md) |
| Aircheck | [`docs/MANUAL_AIRCHECK.md`](docs/MANUAL_AIRCHECK.md), [`docs/SCHEDULED_RECORDING.md`](docs/SCHEDULED_RECORDING.md) |
| FX Carts | [`docs/FX_CARTS.md`](docs/FX_CARTS.md) |
| Streaming | [`docs/ENCODER_SOURCE_ADMISSION.md`](docs/ENCODER_SOURCE_ADMISSION.md), [`docs/HE_AAC_FDKAAC_PROVENANCE.md`](docs/HE_AAC_FDKAAC_PROVENANCE.md) |
| Weather and alerts | [`docs/WEATHER_ALERT_COMBINED.md`](docs/WEATHER_ALERT_COMBINED.md), [`docs/WEATHER_INGEST_MONOREPO.md`](docs/WEATHER_INGEST_MONOREPO.md) |
| Permissions | [`docs/AUTHORIZATION.md`](docs/AUTHORIZATION.md) |
| Production workspace | [`docs/IPORTAL.md`](docs/IPORTAL.md), [`docs/ACTIVE_MESSAGES.md`](docs/ACTIVE_MESSAGES.md) |
| Testing | [`docs/TEST_ISOLATION.md`](docs/TEST_ISOLATION.md), [`docs/DEVELOPMENT_DATABASE.md`](docs/DEVELOPMENT_DATABASE.md) |

## Security

For security concerns, see [SECURITY.md](SECURITY.md). Please report privately rather than opening a public issue.

## Support & Community

**Issues are for bona fide code defects only.** Reproducible bugs, crashes, factual errors in documentation and security concerns (report those privately) are on-topic. A minimal reproduction, the exact command that failed and the full traceback or log line make a report actionable.

**Support requests, "how do I set this up," and "what's the right config for my station" questions will be closed.** IsadoraAir is published for others to learn from, adapt and run themselves; it is not a supported product. The code is open, the documentation is extensive, and the Django, GStreamer, Liquidsoap and nginx upstream docs are the expected first stop.

**There is no official Discord, Slack, IRC channel, subreddit, mailing list, or forum for IsadoraAir.** If one appears, it is unaffiliated with this project, and nothing said there is guidance from the maintainer.

**Response times are best-effort.** This project is maintained around actually running a radio station. If you rely on IsadoraAir in production, plan to be able to read and patch the code yourself.

**Pull requests are welcome** and are the fastest path to seeing a change land. A working patch with a note on how you tested it is looked at before a feature-request issue with no code; small, focused PRs land faster than large sweeping ones.

## License

Licensed under the **GNU Affero General Public License v3.0**; see [LICENSE](LICENSE) for the full text.

The AGPL is a strong copyleft. In short, you can use, modify and redistribute this software (including commercially), but any modified version you run as a network-accessible service must have its source available to the users of that service. For an on-air station running an unmodified copy internally, this changes nothing.
