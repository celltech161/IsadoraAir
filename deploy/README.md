# deploy/

systemd units, nginx site config, and misc drop-in configs for a
production IsadoraAir install. Every path or user that varies per
install is a `@@PLACEHOLDER@@` token — see below to render + install.

## Managed Update Center Phase C protected artifact

`isadoraair-updater.service`, `updater-station.example.json`, and
`updater_runtime/` are deliberately **not** part of the broad unit-install loop
below. They define an optional protected backend that must be independently
reviewed and copied with fixed root-owned `install` tooling as documented in
`docs/UPDATE_CENTER.md` and `updater_runtime/README.md`. Never point its
`ExecStart` at this checkout or the application venv. The r0004 bootstrap starts
it disarmed; update execution may be armed only after the maintenance broker is
verified and unrestricted `NOPASSWD: ALL` has been removed. The broad unit loop
below deliberately continues to exclude this root service.

## Placeholders

| Token | What to set it to | Example |
|---|---|---|
| `@@ISA_USER@@` | Linux user + group that owns the install and runs every service | `isadoraair`, or your existing `deploy` user |
| `@@ISA_ROOT@@` | Repo checkout directory (contains `manage.py`, `venv/`, `.env`) | `/opt/isadoraair` |
| `@@ISA_HOME@@` | Home directory of `@@ISA_USER@@` — only used in `isadoraair-backup.service`'s comment documenting where the backup credential file lives | `/home/isadoraair` |
| `@@SYNDICATED_ROOT@@` | Root of the separate syndicated-ingest scripts + venv | `/home/isadoraair/syndicated-ingest` |
| `@@WEATHER_ROOT@@` | Root of the weather-ingest scripts + venv -- r0048: in-tree (`weather_ingest/` inside this checkout) for a current release; the standalone companion root only for a legacy pre-r0048 install | `$ISA_ROOT/weather_ingest` (current), `/home/isadoraair/weather-ingest` (legacy) |
| `@@OGREMOTE_ROOT@@` | Root of the separate ogremote-ingest scripts + venv | `/home/isadoraair/ogremote-ingest` |

Only `ISA_USER` and `ISA_ROOT` are strictly required — if you don't
run syndicated shows, weather ingestion, ogremote polling, or the
nightly backup, you can skip installing those specific units and
never render the tokens they use.

## Install

Set the six variables, then render + install every unit file that
matches your setup. The example below installs everything; comment
out the individual `sudo tee` invocations for any subsystem you're
not using.

```bash
# 1. Set the values for your box
export ISA_USER=isadoraair
export ISA_ROOT=/opt/isadoraair
export ISA_HOME=/home/$ISA_USER
export SYNDICATED_ROOT=$ISA_HOME/syndicated-ingest
export WEATHER_ROOT=$ISA_ROOT/weather_ingest  # in-tree as of r0048; a legacy pre-r0048 install uses $ISA_HOME/weather-ingest instead
export OGREMOTE_ROOT=$ISA_HOME/ogremote-ingest

# 2. Render + install every deploy/*.service, *.timer, *.path, and *.conf
for f in deploy/*.service deploy/*.timer deploy/*.path deploy/*.conf; do
  [ -f "$f" ] || continue
  # Protected updater bootstrap is separate and must never ride this broad
  # application-unit loop; see updater_runtime/README.md.
  case "$(basename "$f")" in
    isadoraair-updater.service|isadoraair-tmpfiles.conf) continue ;;
  esac
  sed \
    -e "s|@@ISA_USER@@|$ISA_USER|g" \
    -e "s|@@ISA_ROOT@@|$ISA_ROOT|g" \
    -e "s|@@ISA_HOME@@|$ISA_HOME|g" \
    -e "s|@@SYNDICATED_ROOT@@|$SYNDICATED_ROOT|g" \
    -e "s|@@WEATHER_ROOT@@|$WEATHER_ROOT|g" \
    -e "s|@@OGREMOTE_ROOT@@|$OGREMOTE_ROOT|g" \
    "$f" | sudo tee "/etc/systemd/system/$(basename "$f")" > /dev/null
done

# The analyzer watcher's settings for the service it starts.
sudo install -D -m 644 -o root -g root deploy/isadoraair-analyze.service.d/10-watcher.conf \
  /etc/systemd/system/isadoraair-analyze.service.d/10-watcher.conf

# Materialize the station-owned road wakeup and TTS runtime directories.
sed -e "s|@@ISA_USER@@|$ISA_USER|g" deploy/isadoraair-tmpfiles.conf |
  sudo tee /etc/tmpfiles.d/isadoraair.conf > /dev/null
sudo systemd-tmpfiles --create /etc/tmpfiles.d/isadoraair.conf

# 3. nginx site (generic replacement-safe default vhosts) + its shared
# location-block snippet -- isadoraair.nginx `include`s this, so both
# files need to land in nginx's config tree, not just the site file.
# sites-enabled MUST be a symlink to sites-available, never a second
# copy of the file -- see this file's own "One authoritative nginx
# config" note below for why that matters.
sudo mkdir -p /etc/nginx/snippets
sed \
  -e "s|@@ISA_ROOT@@|$ISA_ROOT|g" \
  deploy/isadoraair-locations.conf | sudo tee /etc/nginx/snippets/isadoraair-locations.conf > /dev/null
sed \
  -e "s|@@ISA_ROOT@@|$ISA_ROOT|g" \
  deploy/isadoraair.nginx | sudo tee /etc/nginx/sites-available/isadoraair > /dev/null
sudo ln -sf /etc/nginx/sites-available/isadoraair /etc/nginx/sites-enabled/isadoraair

# 4. Reload + enable the units you want running
sudo systemctl daemon-reload
sudo systemctl enable --now isadoraair-validation isadoraair-gunicorn isadoraair-engine \
  isadoraair-encoders isadoraair-monitoring isadoraair-rbds
sudo systemctl enable --now isadoraair-analyze.path isadoraair-analyze.timer \
  isadoraair-prune-emaillog.timer isadoraair-prune-systemevents.timer
# Only needed if Web Requests is in use (WebRequestConfig.enabled):
sudo systemctl enable --now isadoraair-web-requests-ingest.timer \
  isadoraair-web-requests-catalog.timer \
  isadoraair-generate-dedication-intros.timer
# Road conditions (when used): the sync timer polls; the .path unit renders
# audio after a successful sync and also dispatches publication recovery.
# Keep the deprecated generation timer file installed and disabled.
# Enable the watcher first. Sync fails if the watcher is unavailable.
# For upgrades, use the release runbook before activating either job.
# sudo systemctl enable --now isadoraair-generate-road-condition-audio.path
# sudo systemctl enable --now isadoraair-sync-road-conditions.timer
# Optional: sudo systemctl enable --now isadoraair-backup.timer
# Optional: sudo systemctl enable --now 'syndicated-*.timer' 'wx-*.timer'
sudo systemctl reload nginx
```

The install loop delivers `isadoraair-manual-aircheck.service` as an inactive
unit file. The normal bring-up list leaves it disabled. For both fresh installs
and upgrades, follow the [Manual Aircheck station runbook](../docs/MANUAL_AIRCHECK.md)
for storage, dependencies and separately authorized activation.

## What each unit does

Long-running services (one process each, restarted by systemd):

| Unit | Purpose |
|---|---|
| `isadoraair-gunicorn.service` | Web/API — Django app behind nginx |
| `isadoraair-validation.service` | iPortal media validation — sole owner of every ffprobe/ffmpeg/GStreamer validator run (delegated cgroup subtree; see docs/IPORTAL.md). Without it, uploads stay unvalidated and retryable. Admission limits (admin: Production media → Validation limits; 1–4 running, 0–8 waiting) are read only at its start — restart it to apply a change; an out-of-range value keeps it from starting. |
| `isadoraair-engine.service` | Playback engine (GStreamer) + Remote-DJ WebRTC signaling |
| `isadoraair-encoders.service` | Streaming encoders (Liquidsoap → Icecast/Shoutcast) |
| `isadoraair-manual-aircheck.service` | On-demand recorder. Station administrator configuration and an explicit OS service start are required. |
| `isadoraair-rbds.service` | RBDS/RDS client to StereoTool |
| `isadoraair-monitoring.service` | System / transmitter / audio health checks + alerting |

Timer-driven jobs (fire on a schedule, exit):

| Unit | Runs |
|---|---|
| `isadoraair-analyze.timer` | Every minute — waveforms + cue points for new and requested tracks. The fallback for `isadoraair-analyze.path`, which starts the same service as soon as an analysis is requested (docs/ANALYSIS_JOBS.md) |
| `isadoraair-sample-icecast.timer` | Every minute — samples streaming-server listener counts for royalty-report ATH baseline (Icecast + Shoutcast 2). No-op if no enabled outbound encoders. |
| `isadoraair-prune-royalty-ledger.timer` | Daily (04:35) — prunes PlayEvent + IcecastSample rows past retention (default 3 years each). RoyaltyReport rows and their generated files are kept forever. |
| `isadoraair-tunein-push.timer` | Every 30s — pushes now-playing to TuneIn's AIR API when the current PlayEvent id differs from the last successful push. No-op until credentials are entered at Config > TuneIn AIR and `enabled` is checked. |
| `isadoraair-generate-dedication-intros.timer` | Every 15s — synthesizes spoken dedication intros (Kokoro) for scheduled web song requests. `Nice=19`, independent of the 20s web-requests-ingest poll cycle (Kokoro+ffmpeg can take tens of seconds). Only relevant if Web Requests is enabled. |
| `isadoraair-web-requests-ingest.timer` | Every 20s — polls a station-configured public website, atomically imports new listener requests, runs the existing lifecycle refresh, and pushes authoritative statuses. No-op unless Web Requests is enabled. |
| `isadoraair-web-requests-catalog.timer` | Every 15min — sends the eligible music catalog and 168-hour availability grid to the configured public website. No-op unless Web Requests is enabled. |
| `isadoraair-aircheck-buffer.timer`, `isadoraair-aircheck-recovery.timer` | **Retired (2.1-A) — inert compatibility units.** Never due (`OnCalendar` in 2000, non-persistent) and their services are no-ops. Kept only so signed protected-updater policy generation 16 and restores still find the names; do not enable them on a fresh install. Disable on convergence per `docs/LEGACY_AIRCHECK_RETIREMENT.md`; permanent removal is deferred to the deployment/updater project. |
| `isadoraair-backup.timer` | Nightly full backup (03:30) — runs the repo-managed `deploy/backup_isadoraair.sh`; needs remote-target creds (`@@ISA_HOME@@/.iasboxbu.cred`) outside the repo |
| `isadoraair-backup-verify.timer` | **Optional** (r0060 Phase 6) — weekly (Sun 06:30) real remote round-trip re-verification of the last successful nightly backup; runs `deploy/verify_backup_roundtrip.sh`; needs the same `@@ISA_HOME@@/.iasboxbu.cred`. Not auto-enabled — enable explicitly once nightly backup receipts exist (see `docs/DISASTER_RECOVERY_STATUS.md`'s Phase 6 section) |
| `isadoraair-prune-emaillog.timer` | Daily (04:15) EmailLog retention prune, 90-day default |
| `isadoraair-prune-systemevents.timer` | Daily (04:24) SystemEvent retention prune |
| `isadoraair-mitd-prep.timer` | Weekly (Mon 10:15) MITD show file staging |
| `isadoraair-engine-boot-restart.timer` | Once, ~50s after boot — force-restarts the engine if silence is detected on first startup |
| `syndicated-*.timer` (20+) | Per-show ingestion on each source's real broadcast schedule — needs the separate syndicated-ingest scripts + venv at `@@SYNDICATED_ROOT@@` |
| `wx-*.timer` | Weather data + alert-beep checks — needs `@@WEATHER_ROOT@@`. For an existing station use `provision_iweather.py` (docs/IWEATHER_PROVISIONING.md) |
| `ogremote-poll.timer` / `ogremote-urgent-replay.timer` | Remote content polling + urgent-replay dispatch — needs `@@OGREMOTE_ROOT@@` |
| `syndicated-bsky-post.timer` | Every 2 minutes: now-playing → Bluesky |

Drop-in configs (installed as-is, no per-install variation apart from the ones already tokenized):

| File | Where it goes |
|---|---|
| `isadoraair.nginx` | `/etc/nginx/sites-available/isadoraair`, symlinked from `sites-enabled/isadoraair` |
| `isadoraair-locations.conf` | `/etc/nginx/snippets/isadoraair-locations.conf` — shared location blocks `include`d by every HTTPS server block in `isadoraair.nginx` |
| `isadoraair-tmpfiles.conf` | `/etc/tmpfiles.d/isadoraair.conf` — creates `/run/isadoraair` and its private mode-0700 `tts/` scratch directory on boot with the configured service-account owner/group |
| `needrestart-isadoraair.conf` | `/etc/needrestart/conf.d/isadoraair.conf` — auto-restarts services on library upgrades so a matplotlib/psycopg2 refresh doesn't leave the engine on the old shared object |
| `asound.conf` | `/etc/asound.conf` — ALSA loopback / dsnoop config for the studio + streaming feeds |
| `isadoraair-aloop.conf` | `/etc/modprobe.d/isadoraair-aloop.conf` — pins `snd-aloop` to three loopback cards at fixed indices 0/3/4, which `asound.conf`'s `airtap`/`airtap_ds` aliases (and StereoTool's configured device) depend on by exact card number. Also requires `/etc/modules-load.d/snd-aloop.conf` containing the single line `snd-aloop` (`echo snd-aloop \| sudo tee /etc/modules-load.d/snd-aloop.conf`) so the module loads at boot at all -- see the main `README.md`'s "ALSA loopback module" step and this file's own header comment for the full reasoning. |
| `stereotool.service.example` | Generic/manual fallback for `/etc/systemd/system/stereotool.service` when no archived live supervision unit exists. Normal backup recovery is archive-conditioned: if `etc-live/stereotool.service` is present, Stage 90 restores that station-specific unit verbatim as disabled/inactive configuration and syntax-checks it; it never enables or starts it. |

New DR-10 backups also carry `stereotool/provenance.json`: non-secret identity metadata for the external proprietary processor (binary path/size/SHA-256/version, service/profile hashes, and `.stereo_tool.rc` presence/size/hash only). The binary and plaintext runtime state are deliberately not bundled.

### One authoritative nginx config

`sites-enabled/isadoraair` must be a **symlink** to `sites-available/isadoraair`,
never a second copy of the file. If the two ever diverge (someone edits
`sites-enabled` directly, e.g. under time pressure during an incident),
whichever one nginx is actually serving from silently becomes the only
correct copy, and anything that backs up or version-controls the *other*
one is protecting the wrong file. Confirmed to have happened for real
here — the disaster-recovery Phase 1 audit (2026-08-12) found the two
files had diverged (`sites-enabled` had picked up a second HTTPS vhost
for a public domain name + Let's Encrypt cert that `sites-available` — the
one the nightly backup was actually reading — never had), reconciled in
Phase 2 by making `sites-enabled` a proper symlink again. `nginx -t`
after any manual edit, before reloading, catches syntax errors but
**not** this kind of split — only `diff <(readlink -f sites-enabled/X)
<(echo sites-available/X)`-style checks (or just never breaking the
symlink in the first place) catch that.

### Public HTTPS with your own domain

The `isadoraair.nginx` template ships replacement-safe generic HTTP and
HTTPS default vhosts using `server_name _;`; the HTTPS fallback uses the
self-signed cert. The generic blocks deliberately contain no hostname or
private IP from the machine that produced the backup. If you also want a
real public hostname (Let's Encrypt or any other CA), add a **second**
`listen 443 ssl;` block rather than replacing the generic HTTPS fallback —
this keeps LAN/recovery access on the self-signed cert working via SNI
fallback to the `default_server` block:

```nginx
server {
    listen 443 ssl;
    server_name your.public.hostname.example;

    ssl_certificate     /path/to/your/fullchain.pem;
    ssl_certificate_key /path/to/your/privkey.pem;
    ssl_protocols       TLSv1.2 TLSv1.3;

    include snippets/isadoraair-locations.conf;
}
```

Production here uses this exact pattern with a Let's Encrypt cert issued
by `acme.sh` via DNS-01 (cron-driven, entirely outside this repo — see
`PROJECT_NOTES.md`/the disaster-recovery documentation for the station's
own specifics). Whatever ACME client or CA you use, the cert/key paths
are yours to choose; nothing in this repo assumes a particular one.

## Subsystems outside this repo

`syndicated-ingest/`, `weather-ingest/`, and `ogremote-ingest/` are
separate projects (own venvs, own creds). The units in `deploy/`
reference them but do not include their source — this repo is
IsadoraAir itself; those three ingest paths are companion projects
that produce audio + metadata IsadoraAir then plays.

Listener web-request ingestion is intentionally not on that list: it is a
native `webrequests` feature, uses this repository and virtualenv, stores its
durable state in PostgreSQL, and reads its remote-site secret from `.env`.

The backup **script** (`deploy/backup_isadoraair.sh`) is repo-managed —
`isadoraair-backup.service`'s `ExecStart` runs it directly from your
checkout (`@@ISA_ROOT@@/deploy/backup_isadoraair.sh`), same as every
other unit in this directory. Only its **credential file**
(`@@ISA_HOME@@/.iasboxbu.cred` — `BAK_HOST`/`BAK_USER`/`BAK_PORT`/
`BAK_PATH`/`BAK_PASS`, mode `0600`) lives outside the repo, since it's
a station-specific secret, not code.

If you're not running any of the above, skip enabling the
corresponding units. The core five services + the three prune/
analyze timers are all you need for a working single-box install.
