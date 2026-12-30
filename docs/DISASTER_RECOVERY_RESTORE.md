# Disaster recovery: restore procedure

Roadmap item 1.2, Phase 4 (2026-08-12). This is the human-readable
procedure an administrator follows during a real recovery — usable when
the original machine is dead, given: the private GitHub repositories,
one known-good `isadoraair-backup-*.tar.gz` archive, the externally
stored credentials/licenses this document inventories below, and
replacement Ubuntu 26.04 hardware. It does **not** assume access to the
dead host for anything.

See `docs/DISASTER_RECOVERY.md` for *what's backed up and why* (the
Phase 1/2 audit); this document is *how to put it back together*, built
on `deploy/restore/`'s tooling (Phase 4). `deploy/restore/README.md`
covers that tooling's own architecture/safety-mode design in detail —
this document is the operator-facing walkthrough, not a restatement of
it.

**Phase 4 built and validated this tooling in staging. Phase 5 is the
actual bare-machine proof.** Nothing here has been run against a real
clean machine yet — every stage was exercised via `--staging-root
--apply` against isolated paths, described in the Phase 4 completion
report.

## Overview

```
clean Ubuntu 26.04
  |
  v  deploy/restore/00-preflight.sh    -- OS check, validate the backup archive
  v  deploy/restore/10-packages.sh     -- apt packages (+ optional offline apt/snap closure -- see below)
  v  deploy/restore/20-application.sh  -- git clone + SHA checkout, .env + media/
  v  deploy/restore/30-postgresql.sh   -- role/DB bootstrap, pg_restore
  v  deploy/restore/40-station-content.sh -- carts/voicetracks/production-media/reports/StereoTool profile
  v  deploy/restore/60-python.sh       -- IsadoraAir venv, + in-tree weather_ingest/venv (r0048+ modern target)
  v  deploy/restore/50-native-deps.sh  -- native fdkaac (see "Runtime recovery payload" below)
  v  deploy/restore/70-tts.sh          -- Kokoro + Piper (see "Runtime recovery payload" below)
  v  deploy/restore/80-companions.sh   -- syndicated-ingest/ogremote-ingest (modern); + weather-ingest (legacy pre-r0048 target only -- see docs/WEATHER_INGEST_MONOREPO.md)
  v  deploy/restore/90-system-config.sh -- nginx + systemd units installed, NOT started
  v  deploy/restore/95-validate.sh     -- read-only final check (manage.py check,
  |                                       check_deploy_baseline, migration state)
  v
[everything below this line is MANUAL -- see "Manual checkpoints"]
  v  attach/mount persistent music storage
  v  obtain + install StereoTool binary + license
  v  controlled service bring-up (see "Service bring-up order" below)
  v  confirm sound hardware
  v  confirm transmitter/output path
  v  issue or restore certificates
```

Note 60-python now runs *before* 50-native-deps, reversing the numeric
order the filenames imply — see "Runtime recovery payload" below and
`deploy/restore/README.md`'s dependency map for why.

Run each stage with `--plan` first (always safe, never writes anything),
then `--apply` once the plan looks right. `deploy/restore/restore.sh`
chains all eleven stages if you'd rather run them in one shot; running
them individually and reviewing each is recommended for the actual
Phase 5 drill.

**Interactive recovery (r0044) is the normal way to run `restore.sh
--apply`.** You do not need to remember `--resume`, `--adopt-pre-ledger`,
`--force-env`, `--force-db`, or any stage number. Run it from a real
terminal and it inspects the target and any existing recovery session
first:

- **A prior recovery session for this exact archive/target is already
  underway** (its own small ledger under `/var/lib/isadoraair/restore/`
  says so): you're shown what's already completed and offered
  `[R] Resume recovery`, `[V] Verify completed stages`,
  `[S] Show recovery status`, or `[Q] Quit`. Resuming independently
  re-verifies every already-completed stage's real output before
  trusting it -- never a blind skip.
- **The target already shows restore progress but no session ledger
  exists** (e.g. an interrupted restore from before this ledger existed
  at all): you're shown `[A] Verify and adopt this interrupted
  recovery`, `[N] Treat this as a new recovery`, `[S] Show detected
  state`, or `[Q] Quit`. Adoption independently verifies each stage's
  durable output against the SAME archive you're pointing it at (Git
  HEAD, `.env`, database content, runtime-recovery receipts -- never
  merely "a file exists") before recording anything as done; it never
  guesses, and it fails closed if verification can't prove the prior
  work is genuine.
- **A different archive, or a corrupt/inconsistent existing session**:
  always a hard, immediate stop -- never a menu, never silently ignored.
- **Nothing exists yet**: proceeds immediately.

**Before any of the above, restore.sh also resolves recovery media
(r0045)** -- this applies even to a brand-new box with no prior restore
state, since it's the most common offline-E8 scenario. If it can find
exactly one matching frozen-media root (the same coherent `e8-inputs`
tree a real E8 export produces: backup, local apt/snap closure, pip
wheelhouse, and the IsadoraAir + companion Git mirrors) near the archive
you gave it or under `$HOME`, it says so and uses it -- Stage 10's
apt/snap install, Stage 20's clone, Stage 60/80's pip, and Stage 80's
companion clones are then all constrained to that local media, with no
Internet access needed or possible for those steps. If it finds more
than one candidate (or none), it lists what it found (or asks for a
path) and a blank/declined answer proceeds with online/default sources
instead. Non-interactive/scripted runs pass `--recovery-media-root
PATH` explicitly for the same effect, deterministically. See
`docs/DISASTER_RECOVERY_STATUS.md`'s "Recovery media (r0045)" section
for the exact directory layout and per-stage routing.

The prompt only ever decides which of the above already-safe code paths
to take -- it is never itself permission to weaken a safety check.
Piped/non-interactive input (CI, automation) never triggers a prompt at
all; pass `--non-interactive` to suppress it explicitly even from a
real terminal, and pass `--resume`/`--adopt-pre-ledger`/
`--recovery-media-root` yourself for fully deterministic, scripted runs.
See `docs/DISASTER_RECOVERY_STATUS.md`'s "Resumable restore mechanism"
and "Recovery media (r0045)" sections and `restore.sh`'s own header
comment for the full contract.

## Offline package/snap closure (E8, r0038)

**E8** is the fully offline clean-machine restore acceptance run: one
production backup plus preserved off-host recovery inputs, on a machine
with production and GitHub genuinely unreachable. `10-packages.sh`
(apt) needed two new capabilities to pass it for real, and a real E8 run
found (and this pass fixed) two closure-completeness bugs and one
Ubuntu-26.04-specific Chromium packaging trap along the way. Read this
section before attempting an authoritative E8 run — silently skipping it
and relying on Stage 10's ordinary connected behavior will hang or fall
back to the network the moment Selenium/Chromium is selected.

### Why `chromium-browser.deb` alone is not enough on Ubuntu 26.04

`chromium-browser` (part of `--with-syndicated-selenium` /
`--with-all-optional`) is, on Ubuntu 26.04, a thin **Snap Store
transition package** — installing its `.deb` does not give you a
browser. Its own `preinst` script checks whether `/run/snapd.socket`
exists and, if so, shells out to `snap info chromium` / `snap install
chromium` to fetch the real browser from the Snap Store. With E8's
network deliberately unreachable, that hangs/times out and the script
falls into an interactive debconf Retry/Abort/Skip prompt — fatal for an
unattended restore. This is true even when a working Chromium **snap**
is already installed locally: the preinst does not check "is Chromium
already usable", it unconditionally tries the store first whenever
`/run/snapd.socket` exists at all (verified directly: `timeout 15 snap
info chromium` still attempts Snap Store access and times out even with
Chromium already installed). So an offline closure needs the full snap
closure (including the `snapd` **system snap** itself — a real gap the
first E8 attempt hit, see below) installed and ack'd locally, and Stage
10 has to make `/run/snapd.socket` genuinely absent before the wrapper
`.deb`s are unpacked.

### Two apt-closure defects a real offline run found

An ad hoc, hand-built offline apt closure was NOT complete, in two
different ways:

1. **A DIRECT package already installed on the source host was silently
   omitted.** `age` (`--with-backup-encryption`) is listed directly in
   `deploy/packages-ubuntu-26.04.txt`, but because it was already
   installed on the machine the closure was built from, a naive
   `apt-get --download-only install` never re-fetched its `.deb` — apt
   only downloads what it's about to actually install, and an
   already-satisfied package isn't queued for download at all.
2. **A TRANSITIVE dependency was missing entirely** — no `.deb`, no
   `Packages` stanza, no manifest entry. `glycin-loaders -> bubblewrap`
   was never named anywhere in `packages-ubuntu-26.04.txt` (it's a
   dependency of a GNOME content-rendering library pulled in
   transitively), so a closure built only from the file's own package
   names missed it outright.

`deploy/restore/build_offline_closure.py`'s `apt-closure` step fixes
both structurally, not by special-casing `age`/`bubblewrap`: it always
runs the real download step with `--reinstall` (forces every package in
the resolved graph to be fetched regardless of current install state),
and it always takes `apt-get`'s own dependency resolver's word for the
full closure (a `--simulate` pass's `Inst <name>` lines) rather than
hand-curating which transitive packages to include. See that script's
own module docstring for the full mechanism.

### The missing `snapd` system snap

A real E8 attempt preserved `bare`, `chromium`, `core22`, `core24`,
`cups`, `gnome-46-2404`, `gtk-common-themes`, and `mesa-2404` as
`.snap`/`.assert` pairs. `bare`/`core22`/`core24` installed offline
fine, but `mesa-2404` failed trying to fetch the **`snapd` system snap**
itself from `https://api.snapcraft.io/v2/snaps/refresh` — the closure
had never captured it, because it isn't a snap anyone `snap install`s
directly; snapd fetches it lazily on first need. Once `snapd_27710.snap`
+ `snapd_27710.assert` were added and ack'd, the entire preserved stack
(`bare`, `core22`, `core24`, `snapd`, `mesa-2404`, `gtk-common-themes`,
`gnome-46-2404`, `cups`, `chromium`) installed successfully, fully
offline. `build_offline_closure.py`'s `snap-closure` step always
includes `snapd` explicitly for exactly this reason, regardless of what
snap names are requested.

### Building the closure (run on a CONNECTED host)

```bash
deploy/restore/build_offline_closure.py all --out-dir /path/to/e8-closure
```

This needs real, FULL Ubuntu archive access (`archive.ubuntu.com`/
`security.ubuntu.com` or a full mirror) — not merely a host that can
reach the general Internet. `apt-closure` resolves the FULL recursive
dependency graph against an isolated, empty synthetic dpkg status (see
`build_offline_closure.py`'s own module docstring for why: this is what
makes the closure independent of whatever this builder host happens to
already have installed, the r0038 code-review fix for a
`bubblewrap`-class omission), which means even ordinary base-system
packages (e.g. `libc6`) that a real Ubuntu install already has must be
resolvable from the builder's OWN configured apt sources at build time.
A builder scoped to a small/partial local repo (as the E8 sandbox
deliberately is, for testing) will fail closed with a clear apt
dependency error rather than produce an incomplete closure — this was
verified directly against this repository's own E8 sandbox, which
intentionally has no real Ubuntu mirror configured. Run it on production,
or a throwaway Ubuntu 26.04 host with real archive access and the same
package selection, well before the E8 drill; the RESTORE side never
needs network access. It produces:

```
/path/to/e8-closure/
  apt-repo/                     .deb files + Packages/Packages.gz (a real local apt repo)
  snaps/                        .snap/.assert files + snap-manifest.json
  manifests/
    apt-closure-manifest.json   name/version/architecture/filename/sha256/direct per package
    direct-apt-packages.txt     one direct package name per line
    snap-manifest.json          (copy of snaps/snap-manifest.json)
```

Run it again whenever `deploy/packages-ubuntu-26.04.txt` changes, a new
Ubuntu 26.04 point release ships, or production's actual snap revisions
drift — it's deterministic given the same inputs and re-runnable for
Phase 6 recurring DR acceptance. No secrets or private keys are written
anywhere in this output; it's public software, not credentials. Copy the
whole `/path/to/e8-closure` directory to off-host recovery media (the
same media class as the backup archive itself).

### Consuming the closure during Stage 10

```bash
deploy/restore/10-packages.sh --apply \
  --with-syndicated-selenium \
  --apt-repo-dir /path/to/e8-closure/apt-repo \
  --snap-dir /path/to/e8-closure/snaps
```

- `--apt-repo-dir PATH` scopes every apt-get call in this stage
  EXCLUSIVELY to that local repo (`-o Dir::Etc::sourcelist=...`) — apt
  never attempts a configured online mirror, so an incomplete closure
  fails closed (apt's own dependency error) instead of a silent network
  fallback. Safe to use even when Selenium isn't selected.
- `--snap-dir PATH` is only meaningful combined with
  `--with-syndicated-selenium` (or `--with-all-optional`): it switches
  Stage 10 into **local-snap mode** for Chromium specifically. Before
  touching anything, Stage 10 runs `offline_snap_install.py`'s manifest
  verification (unprivileged, safe in both `--plan` and `--apply`) —
  any missing file, SHA256 mismatch, missing `snapd`/`chromium`, or
  invalid install order fails the WHOLE stage closed, before any
  privileged action, with no fallback to the Snap Store.
- Local-snap mode then: ack's + installs every snap in the manifest's
  authoritative order (`snap ack` — never `--dangerous`/`--devmode`),
  installing Chromium itself BEFORE the Ubuntu wrapper packages; stops
  `snapd.socket`/`snapd.service` and verifies they're genuinely
  inactive; verifies (via `ss -lxH src <socket>`, never assumed) that no
  process still holds `/run/snapd.socket` before removing the stale
  inode `systemctl stop` leaves behind; installs
  `chromium-browser`/`chromium-chromedriver` via `DEBIAN_FRONTEND=
  noninteractive dpkg -i` (unattended — no debconf prompt reachable,
  because `/run/snapd.socket` is genuinely gone by this point, not
  merely "made noninteractive"); and always restarts snapd afterward —
  including on failure partway through — to leave the host in a
  reasonable state either way.
- Validates `chromium-browser --version` / `chromedriver --version`
  after install, checks their major versions match, and runs a bounded
  (`timeout`-guarded) headless smoke test — logged either way, non-fatal
  on its own (sandbox/AppArmor warnings are expected and did not prevent
  execution during the real E8 acceptance run), while a version mismatch
  IS treated as fatal.

Without `--snap-dir`, `--with-syndicated-selenium` behaves exactly as
before r0038: `chromium-browser`/`chromium-chromedriver` go through the
ordinary `apt-get install` path — correct for an OFFLINE run only if
`/run/snapd.socket` genuinely doesn't exist on the target at all (no
snapd installed) or the operator has some other offline resolution in
place; on a normal Ubuntu 26.04 box with snapd present, this is the
connected/non-E8 path and will hit the transition-package trap above
under E8's network isolation. **There is no online fallback in
local-snap mode, ever** — this is a hard requirement, not a convenience
default.

## Runtime recovery payload (Runtime Foundation E7B/E7C)

Runtime Foundation E7C (2026-08-29, closed 2026-08-30) proved this
exact path end to end with real material on this station: a real
self-contained v3 archive, restored into a disposable, isolated target,
correctly reconstructed a working `fdkaac`/`libfdk-aac` (real AAC-LC/
HE-AAC/HE-AACv2 encode+decode) and a working Kokoro TTS venv (a real
synthesized WAV) with the stage-95 receipt gate passing for real — see
`docs/RUNTIME_BACKUP_PAYLOAD.md`'s "E7C real acceptance" section for
what was proved, the Foundation E defects it found and fixed, and one
operational finding worth knowing before staging your own drill:

- **Keep `--staging-root` short.** A fresh Kokoro venv's bundled
  `espeakng-loader` silently truncates its own data-path override once
  the venv's absolute path exceeds roughly 160 characters, and Kokoro
  synthesis then fails with a misleading error that never mentions path
  length. Confirmed safe for real canonical production paths (well
  under the threshold); only a risk for a `--staging-root` chosen under
  a long absolute path (e.g. deeply nested project directories).

`.env`'s `DB_NAME` is **not** rewritten under `--staging-root` — `.env`
must stay byte-faithful to the real backup for eventual real
restoration — but `deploy/restore/lib.sh`'s `restore_parse_common_args`
now `export`s `DB_NAME=$RESTORE_DB_NAME` itself, so every later
`manage.py` invocation in that stage's process automatically targets
the same isolated database `30-postgresql.sh` restored into, with
nothing for an operator to remember.

If `runtime-recovery-archive.json` classifies the backup as archive
format `3.0.0` / `self_contained_v3`, it positively carries a validated
`runtime-recovery/` payload satisfying a non-empty operator policy. Stages
50 and 70 use it automatically — nothing else to pass:

```bash
deploy/restore/restore.sh --archive /path/to/backup-v3.tar.gz \
  --staging-root /path/to/stage --apply
```

Each stage locates and validates the embedded payload
(`deploy/restore/lib.sh`'s `restore_locate_recovery_payload`, the one
shared contract both use), then delegates to Foundation E4's real
prepare/publish authority (native fdkaac) or Foundation E3's real
provisioner (Kokoro/Piper) — see `docs/RUNTIME_BACKUP_PAYLOAD.md`'s
"Restore integration" section for the exact mechanism. Which of Kokoro/
native fdkaac's requiredness is read from the backup's own recorded recovery
policy/bundle, never re-derived from the freshly-restored database at this
point in the restore -- the two could legitimately have diverged since backup
time, and it's the already-embedded material actually being published here
(see docs/RUNTIME_BACKUP_PAYLOAD.md's "Historical Kokoro-caller blind spot
(CLOSED r0029)" for the historical gap this reasoning originally closed, and
"Recovery-component policy" for how that policy is now resolved automatically
by default). Piper remains DB-owned: its bundle identity, payload selection
digest, and restored station model/config selection must all match before
publication; DB `not_checked` fails closed.

**If the archive has no `runtime-recovery/` payload** (every archive
taken before an operator activates E7B on the production host, and
every archive from before this checkpoint) — see "Backward
compatibility" below; each stage reports this plainly and does not
silently fall back to the network.

**Explicit connected/fresh install** (not for backup-based DR) remains
available, unchanged, as a clearly separate mode:

```bash
# Native fdkaac -- local source archives, no payload involved:
deploy/restore/50-native-deps.sh --apply --staging-root /path/to/stage \
  --source-dir /path/to/fdkaac/sources
# ...or, accepting a real network fetch:
deploy/restore/50-native-deps.sh --apply --staging-root /path/to/stage \
  --download-sources

# TTS -- the old per-engine venv + pip install path:
deploy/restore/70-tts.sh --apply --staging-root /path/to/stage \
  --legacy-connected-install
```

For the all-stage orchestrator, export the source-dir handoff without
passing a flag that unrelated stages would reject:

```bash
FDKAAC_SOURCE_DIR=/path/to/fdkaac/sources \
  deploy/restore/restore.sh --archive /path/to/backup.tar.gz --apply ...
```

### Backward compatibility — v2.x / non-self-contained archives

A v2.x archive, and an archive taken by the 3.0.0-capable script before an operator ever
activated a policy-satisfying recovery payload on the production host (`RECOVERY_PAYLOAD_ROOT`
is not populated there as of this writing — see
`docs/RUNTIME_BACKUP_PAYLOAD.md`'s "Persistent payload location"), are
**equivalent** for this purpose: neither is self-contained for Runtime
Foundation E TTS/native recovery. Restoring from one:

- `50-native-deps.sh`/`70-tts.sh` (default, `--archive`-driven mode)
  report `LEGACY ARCHIVE -- NOT SELF-CONTAINED FOR FOUNDATION E` and fail.
  They never fall back to `--download-sources` or `pip install`.
  `75-protected-updater.sh` reports the same and exits 0 (a legacy
  archive has no protected_updater component to recover -- see "Phase-D
  protected updater recovery" below; it has no connected/manual
  fallback of its own).
- Stages 50/70/75 record successful component recovery in a target-mapped
  receipt bound to the archive format and payload ID. `95-validate.sh`
  consumes that receipt and refuses overall PASS unless every component in
  the archive's non-empty recovery policy was actually reconstructed.
- The **only** way to actually recover TTS/native from such an archive
  is the explicit, operator-selected connected/fresh-install path shown
  above (`--source-dir`/`--download-sources` for native,
  `--legacy-connected-install` for TTS) — a conscious choice, documented
  as a "legacy/manual recovery mode," never something either stage
  reaches for on its own.
  After deliberate manual reconstruction, pass
  `--accept-legacy-runtime-recovery` to stage 95 itself; the output remains
  explicitly classified as legacy rather than backup-v3 evidence.

### Phase-D protected updater recovery (r0030)

`75-protected-updater.sh` restores a payload's `protected_updater`
component -- present only in a schema-2 (Phase-D-capable) recovery
payload, see `docs/RUNTIME_BACKUP_PAYLOAD.md`'s "Phase-D protected
updater recovery extension" -- through the same locate/validate/
publish/record-receipt shape stages 50/70 already use for their own
components. It runs immediately after `70-tts.sh` (same restored-app/
venv prerequisite, no DB dependency) and before `80-companions.sh`; see
this doc's own "Restore-order dependency map" above.

**Input:** the archive's embedded `runtime-recovery/` payload (same
`--archive`, no separate flag) — specifically its `protected-updater/`
component, if `manage.py validate_runtime_recovery_payload`'s
`components.protected_updater.state` reports `present`. If a schema-1
payload, or a schema-2 payload whose recovery policy didn't include
this component, this stage is a clean no-op PASS, exactly like 50/70's
own "component not in this archive" case — never a failure.

**What it does:** delegates entirely to
`isadoraair.phase_d_recovery`/`isadoraair.runtime_recovery` (via
`manage.py restore_phase_d_component`) — full Phase-D trust/signature/
descriptor/runtime-state verification, then materializes the restored
bootstrap source, service unit, active/previous A/B runtime slots,
trust policy, signer public keys, and runtime state onto the real
(`/`, via `sudo` for root-owned destinations — matching
`90-system-config.sh`'s own established pattern) or staging-mirrored
(`--staging-root`) filesystem root. Refuses -- never silently
overwrites -- any file already present at its destination, so a stale
or partial prior restore attempt stops the stage rather than producing
misleading evidence.

**What it never does:** start, enable, or reload anything; create a
new protected-runtime generation (it reconstructs exactly the
generation the backup recorded); or weaken any Phase-D trust check.
Activating the restored generation -- a real, privileged supervisor
start under genuine root-owned ancestry, with DISARMED readiness proof
-- is a deliberate, separate step outside this stage's (and this whole
automated restore sequence's) scope. **E8 and Phase 5 must not
manually reconstruct this component outside the numbered stage
sequence** -- running `75-protected-updater.sh` (directly, or via
`restore.sh`) is the only supported way to produce its receipt entry;
a hand-run `manage.py restore_phase_d_component` invocation that skips
`restore_record_recovery_components` leaves `95-validate.sh` correctly
still failing, by design.

**Success evidence:** the same `runtime-recovery.json` receipt every
other component uses (`$RESTORE_STAGING_ROOT/var/lib/isadoraair/restore/`
under staging, `/var/lib/isadoraair/restore/` for real) —
`protected_updater` appears in `recovered_components` only after the
publish step above genuinely succeeds. `95-validate.sh`'s existing
`restore_accept_recovery_receipt` call (already run for every archive,
unchanged by this stage's addition) fails closed if a schema-2 archive
required this component and it is absent from the receipt.

r0041: on a genuinely fresh machine, nothing creates
`/var/lib/isadoraair/restore` ahead of time, and an ordinary restore
operator cannot create it themselves beneath root-owned `/var/lib`.
`lib.sh`'s shared `restore_record_recovery_components` (called by
Stages 50/70/75 after each already-privileged canonical publish)
establishes ONLY that one directory's existence/ownership first —
`sudo mkdir -p` + a deterministic `chmod 0755` (independent of root's
own umask) + `chown` to the restore operator's own UID/GID, the same
idiom `40-station-content.sh`'s `ensure_dir()` already uses for
`/var/lib/isadoraair/reports` — then runs the receipt's own real
content generation (atomic write, schema validation, archive/payload
identity checks) completely unprivileged, exactly as before. A
`--staging-root` restore never escalates anything here; `95-validate.sh`'s
own `restore_accept_recovery_receipt` stays fully read-only/unprivileged
too, since by the time it runs the directory the writing stages already
established is already operator-owned.

## Manual checkpoints

These are deliberately **not** automated — the tooling makes them
obvious rather than pretending the whole restore is unattended:

| Checkpoint | Why it's manual |
|---|---|
| GitHub private-repo access | `deploy/restore/20-application.sh` (public `IsadoraAir` repo) always needs working, non-interactive `git`/SSH access. `80-companions.sh` needs it for the two remaining private companion repos on a MODERN target (`syndicated-ingest`, `ogremote-ingest` -- weather is in-tree, r0048+, no private weather-ingest GitHub access needed at all); a LEGACY target still needs all three, `weather-ingest` included. Provision an SSH key with read access to whichever set applies before starting -- see "GitHub access" below. |
| Attach/identify persistent music storage | The 717+ GB library is never part of any backup (see `docs/DISASTER_RECOVERY.md`'s "Music library" section) — mount the real disk (or its current replacement/replica) at `LIBRARY_ROOT` separately. `40-station-content.sh` only creates the empty mountpoint. |
| Recover the three companion credential files | See "Secrets and credentials inventory" and "Encrypted recovery-credential preservation" below — as of 2026-08-18 these have a verified operator-maintained off-host recovery copy; still a manual install step (decrypt-or-copy-in, `chmod 0600`), not automated. |
| Obtain StereoTool binary | Proprietary, paid software — never in Git or backups. See "StereoTool" below. |
| Certificate issuance | See "Certificates" below — this restore does not assume `acme.sh` state is recoverable. |
| Confirm sound hardware | A staging VM or spare host may not have the Topping D10s / studio card / Mixcast / transmitter path — see "Software-complete vs. audio-hardware-ready" below. |
| Confirm transmitter/output path | Physical RF chain, entirely outside this repo's scope. |

`95-validate.sh` runs the baseline check of the release that was restored.
Before that it loads GStreamer's Python namespaces, because the check of
releases before r0192 calls installed ones missing otherwise. One that cannot
be loaded is named with the reason, and the stage fails.

`30-postgresql.sh` reads `DB_HOST` and `DB_PORT` from the restored `.env`,
as the application does: without a `DB_PORT` line it is 5432. The port is
that of this machine's own cluster (`pg_lsclusters`), also for the commands
the stage runs as `postgres`. If the stage fails, its last line names the
operation it was in.

`95-validate.sh` imports `Gst`, `GstBase`, `GstSdp` and `GstWebRTC` with the
application's own Python, as the engine does. One reported as MISSING cannot
be used: install `gir1.2-gstreamer-1.0`, `gir1.2-gst-plugins-base-1.0` and
`gir1.2-gst-plugins-bad-1.0` (stage 10 does).

## GitHub access

`git@github.com:celltech161/IsadoraAir.git`,
`.../syndicated-ingest.git`, and `.../ogremote-ingest.git` are all
**private** (IsadoraAir the application repo is public as of its own
release history, but its *checkout* access for a restore is whatever
this box's own SSH setup requires either way). `.../weather-ingest.git`
is **only needed for a LEGACY (pre-r0048) target** -- weather is
in-tree for a modern one, see `docs/WEATHER_INGEST_MONOREPO.md`. A
restore needs an SSH key with read access to whichever repos its
target revision actually needs, usable non-interactively (no
passphrase prompt) — e.g.:

```bash
GIT_SSH_COMMAND="ssh -i /path/to/key -o IdentitiesOnly=yes" deploy/restore/restore.sh --archive ... --apply
```

**The `GIT_SSH_COMMAND` override above is not optional boilerplate —
verified live (2026-08-17, Phase 4.5) it is actually required.** This
box's `~/.ssh/config` sets a *default* identity for `github.com`
(`Host github.com` → `IdentityFile ~/.ssh/github_isadora_rw`), and that
default key is a **per-repository GitHub deploy key**, scoped to
`celltech161/IsadoraAir` only — confirmed by its own SSH auth banner
(`Hi celltech161/IsadoraAir!`, GitHub's deploy-key response format,
distinct from an account-level `Hi <username>!`) and by a real,
read-only `git ls-remote` against each of the three companion repos
using that identity: `syndicated-ingest` returns "Repository not
found" (the clean auth-scoped-out response); `weather-ingest` and
`ogremote-ingest` both stall. **A bare `deploy/restore/80-companions.sh
--apply` run with no `GIT_SSH_COMMAND` override — i.e. relying on
whatever `git`/SSH the operator has "already set up," per that script's
own header comment — will fail on all three companion repos on a
freshly provisioned restore host**, unless that host's `~/.ssh/config`
happens to default to a broader-scoped key.

**What does cover all four, verified live the same pass**: this
account's personal key (`~/.ssh/id_ed25519` on the current production
host, comment `celltech161@gmail.com`) authenticates at the *account*
level (`Hi celltech161!`, not a per-repo deploy-key banner) and a real
`git ls-remote HEAD` against all four repos with that identity
succeeded. Any key with equivalent account-level (or four-repo
multi-deploy-key) access works the same way — the identity used in
practice on this box happens to be the account key, not a requirement
of the tooling itself.

No credential or key is embedded anywhere in this repo or the backup
archive — provisioning the key itself (from wherever it's held outside
this station, e.g. a password manager or a second physical copy) is a
manual step this tooling assumes is already done before it runs. See
"Secrets and credentials inventory" below for this item's A/B/C
recovery classification.

## Secrets and credentials inventory

Consolidated from `docs/DISASTER_RECOVERY.md`'s "Secret reprovisioning
boundary" plus the companion projects' own credential patterns. No
values are recorded here or anywhere in this repo — names, destinations,
and (where known) an external recovery source only.

**Classification** (established 2026-08-17, extended 2026-08-18, against
the *actual* current host — file existence/owner/mode/expected key names
verified directly, values never displayed; vendor/provider workflows
verified only where a concrete mechanism was actually confirmed, never
assumed):

- **A — externally recoverable now**: a known external source
  independent of this host already exists (password manager, vendor
  account portal, operator-maintained off-host copy, etc.).
- **B — safely reprovisionable**: the original value doesn't need to
  survive — a fresh replacement can be generated through a verified
  provider/vendor workflow.
- **Not a Phase 5 blocker**: absence during recovery is an accepted,
  confirmed-tolerable degradation, not something requiring a recovery
  source at all — distinct from A/B, which both still need *something*
  external to exist. See StereoTool license below.
- **C — unresolved DR blocker**: exists only on this host, no verified
  external copy, no proven reprovisioning procedure. As of 2026-08-18,
  no row remains in this state — see "Phase 5 readiness" below.

| Secret | Purpose | Destination | Owner/mode (verified) | Class | External source / reprovision method | Needed at |
|---|---|---|---|---|---|---|
| `.env` (`SECRET_KEY`, `DB_PASSWORD`, email creds, etc.) | Django/DB/email auth | `$ISA_ROOT/.env` | `$ISA_USER`, `0600` | **A** | Inside the backup's `app.tar.gz`, restored by `20-application.sh`. `SECRET_KEY` can be freshly regenerated if ever unavailable (invalidates sessions, otherwise harmless); `DB_PASSWORD` must match whatever the restored/recreated PostgreSQL role actually has. | Automated restore (stage 20) |
| GitHub SSH access (read, all 4 private repos) | Cloning code during restore (`20-application.sh`, `80-companions.sh`) | Operator's own `~/.ssh/`, outside this repo entirely | Verified live: `id_ed25519` (celltech161 account key), `0600`, reaches all 4 repos. Default `~/.ssh/config` identity (`github_isadora_rw`, an `IsadoraAir`-only deploy key) reaches only 1 of 4. | **B** | Log into the `celltech161` GitHub account via the normal web UI (independent of any file on this host — needs only the account's own login/2FA, not this specific key) and generate a fresh SSH key or per-repo deploy key with read access to all 4 repos. See "GitHub access" above for the verified evidence. | Automated restore (stage 20 — the very first write) |
| `~/.iasboxbu.cred` (`BAK_HOST`, `BAK_USER`, `BAK_PORT`, `BAK_PATH`, `BAK_PASS`) | `backup_isadoraair.sh`'s own SFTP upload/retrieval credentials | `$ISA_HOME/.iasboxbu.cred`, verified `0600` | **A** (resolved 2026-08-18) | Operator-maintained off-host recovery copy on local PC. **This is still the sole bootstrap source** — see "Encrypted recovery-credential preservation" below for why the nightly backup's own encrypted copy of this file does NOT substitute for it (an encrypted copy inside the backup cannot retrieve the backup that contains it). | **Pre-restore** (retrieving the archive at all) and service bring-up (resuming nightly backups) |
| `~/.syndicated_ingest.cred` | Syndicated-show fetch credentials (RadioPush, per-show site logins), SFTP art upload, SMTP, Bluesky app password | syndicated-ingest's own cred file, verified `0600` | **A** (resolved 2026-08-18) | Operator-maintained off-host recovery copy on local PC. Also preserved encrypted in the nightly backup once configured — see below. | Full production readiness (syndicated-`*` timers only — IsadoraAir itself doesn't need it) |
| `~/.ogremote_ingest.cred` (`API_KEY`) | Remote-content polling auth | ogremote-ingest's own cred file, verified `0600` | **A** (resolved 2026-08-18) | Operator-maintained off-host recovery copy on local PC. Also preserved encrypted in the nightly backup once configured — see below. | Full production readiness (ogremote-`*` timers only) |
| weather-ingest config | GW3000/weather API access | **Not a file** — lives in IsadoraAir's own database (`WeatherConfig`/`AmberAlertConfig` admin singletons — verified present in `weather/models.py`; `dump_weather_config`/`dump_amber_alert_config` commands verified to exist and are the exact cross-venv calls `weather-ingest/lib/wxconfig.py` makes), reachable only once `20-application.sh`/`30-postgresql.sh`/`60-python.sh` have restored code+DB+venv | N/A | **A** | Restored as part of the database dump itself — no separate secret-recovery action needed. Re-enter manually only if the DB restore is unavailable and a fresh empty DB was created instead. | Automated restore (rides along with stage 30) |
| acme.sh / DNS-01 provider credentials (IONOS: `IONOS_PREFIX`, `IONOS_SECRET`) | Let's Encrypt cert issuance for `radio.oakgroveradio.com` | `~/.acme.sh/account.conf`, verified `0600`; DNS plugin `~/.acme.sh/dnsapi/dns_ionos.sh` present | — | **B** | These are IONOS Developer Portal API credentials (DNS scope), not a value that has to survive — a fresh `IONOS_PREFIX`/`IONOS_SECRET` pair can be generated from the IONOS account portal and re-entered for a fresh `acme.sh --issue --dns dns_ionos ...` run, provided the operator retains their own IONOS account login (a separate, much higher-stakes credential than this one — IONOS is also the domain registrar). Falls back to the self-signed cert (already restored as part of the nginx config by `90-system-config.sh`) if unavailable either way — degraded public HTTPS, never a hard blocker. | Full production readiness only (not automated restore, not service bring-up — self-signed cert covers both) |
| StereoTool license | Unlocks the processor beyond trial/demo limits | Bundled with the StereoTool install itself — no separate license file found anywhere on this host by name search | — | **Not a Phase 5 blocker** (confirmed operational behavior, 2026-08-18) | StereoTool runs and processes audio with no license entered at all — the unlicensed penalty for the feature set in use is an occasional audio watermark every few hours, an accepted tradeoff during disaster recovery. Entering the real license key once the system is operational again is a roughly one-minute manual step. **This does not mean the license itself is backed up or vendor-recoverable** — that remains genuinely unverified (this audit did not confirm StereoTool's actual reactivation mechanism); it just means its absence no longer gates Phase 5 or even controlled audio-chain validation. | Full production readiness only — genuinely not needed for software restore or for exercising the audio chain during recovery |

As of 2026-08-18, **no row above is classified C.** The three
credential-file rows moved from C to A on the operator's own decision
(an off-host copy on their local PC now exists, independent of this
host) — not because this audit discovered a new mechanism. StereoTool's
license moved out of the blocker discussion entirely, on confirmed
operational behavior (works unlicensed, degrades gracefully), not
because reprovisioning was solved. B rows (GitHub, acme.sh) were always
non-blocking in this sense — the workflow to replace them is verified
and doesn't depend on anything surviving from the dead host — but are
still worth confirming once, in a controlled setting, rather than
trusting the workflow untested during a real incident.

## Encrypted recovery-credential preservation

2026-08-18. The three credential files above now also get an
**age-encrypted** copy inside the nightly backup archive itself
(`recovery-credentials/*.age`), automatically, if configured —
`deploy/backup_isadoraair.sh` calls `deploy/encrypt_recovery_credentials.sh`
for this; see that script's own header comment for the complete
mechanism. This is **in addition to**, not a replacement for, the
operator's own off-host PC copy above.

### Why both — the security model in one picture

```
IsadoraAir host
    |
    |-- ~/.iasboxbu.cred
    |-- ~/.syndicated_ingest.cred
    |-- ~/.ogremote_ingest.cred
    |-- ~/.stereo_tool.rc
    |
    |-- recovery encryption PUBLIC key / recipient
    |   (BACKUP_RECOVERY_AGE_RECIPIENT / _FILE -- non-secret, but still
    |   configured per-install, never hardcoded)
    |
    v
nightly backup
    recovery-credentials/
        iasboxbu.cred.age
        syndicated_ingest.cred.age
        ogremote_ingest.cred.age
        stereotool_state.cred.age
```

The matching **private** age identity/decryption key is never generated
or stored on this host — it exists only where the operator keeps it
externally (their local recovery PC, and preferably a second independent
secure location). This means:

- Automatic nightly preservation if a credential file ever changes —
  no separate manual "remember to update the off-host copy" step for
  day-to-day drift, though the operator's own off-host copy is still
  the one to keep current for the bootstrap case below.
- No plaintext secret ever enters the backup archive.
- Compromising this host, or any backup archive it produces, does not
  grant decryption capability — the archive alone is not enough.

### The bootstrap rule — this does NOT solve archive retrieval

**`~/.iasboxbu.cred` is needed to reach the remote backup destination in
the first place.** An encrypted copy of it living *inside* the backup
archive cannot be used to retrieve that same archive — that would be
circular, and this design deliberately is not:

```
Need .iasboxbu.cred
        |
        v
retrieve backup
        |
        v
backup contains an encrypted CURRENT copy of .iasboxbu.cred
(for restoring it going forward, and for confirming the off-host
 bootstrap copy hasn't drifted -- NOT for the retrieval step above)
```

The operator's off-host PC copy (see the table above) is what a recovery
actually starts from. The encrypted in-archive copy exists for two
different purposes: keeping a durable, automatically-refreshed
authoritative record as these files change over time, and restoring them
onto the rebuilt host once the archive is already in hand (see "Manual
recovery: decrypting the credential files" below). Treating it as a
bootstrap source instead would silently reintroduce exactly the
circularity `docs/DISASTER_RECOVERY.md`'s original audit called out.

### Configuration

Two config inputs, both non-secret (the recipient is a PUBLIC key) but
still per-installation, never hardcoded — set as `Environment=` lines on
`isadoraair-backup.service` (see that unit's own template, which ships
both lines pre-written and commented out):

| Variable | Purpose |
|---|---|
| `BACKUP_RECOVERY_AGE_RECIPIENT_FILE` | Path to a file containing just the age recipient (`age1...`) — preferred, keeps the long string out of the unit file itself. |
| `BACKUP_RECOVERY_AGE_RECIPIENT` | The recipient string directly, if a separate file isn't wanted. |

Neither set (the default on every fresh/generic install) = feature
**disabled** — backups proceed exactly as before this feature existed,
with `~/.iasboxbu.cred`/`~/.syndicated_ingest.cred`/
`~/.ogremote_ingest.cred`/`~/.stereo_tool.rc` simply not included in any
form. Once either recipient setting is set, the
backup **fails closed** before upload on: the `age` binary missing, the
recipient failing a basic structural check, an `age` invocation failing,
or a resulting ciphertext file being empty — see
`deploy/encrypt_recovery_credentials.sh`'s header for the exact
conditions. A source credential file simply not existing on this host
(e.g. ogremote-ingest not in use) is never a failure — it's recorded as
"absent" in the manifest and the backup proceeds.

### Manual recovery: decrypting the protected recovery files

Stereo Tool's `.stereo_tool.rc` is included in this same mechanism because
the file contains durable processor runtime state and may contain
registration/license material. Its archive member is
`recovery-credentials/stereotool_state.cred.age`; plaintext
`.stereo_tool.rc` remains forbidden anywhere in the archive. After off-host
decryption, install it as `~/.stereo_tool.rc` with mode **0600** before
Stereo Tool is started. Do not treat restoration of this state as permission
to start Stereo Tool: DR hardware-binding validation remains a separate
pre-start gate. Run `venv/bin/python manage.py check_stereotool_bindings`
on the restored host before enabling or starting `stereotool.service`.


Not automated, and deliberately so — no script this repo ships ever
handles the private key. Run these on the machine that actually holds
the private key (the operator's off-host recovery PC), never on the
IsadoraAir host itself:

```bash
# 1. Extract just the encrypted credential files from the backup archive
#    (already retrieved via the off-host bootstrap copy -- see above).
tar -xzf isadoraair-backup-YYYYMMDD-HHMMSS.tar.gz ./recovery-credentials

# 2. Decrypt each one with the externally-held private key -- run on the
#    recovery PC, output written there too, nothing touches the
#    IsadoraAir host at this point:
age --decrypt -i /path/to/recovery-private-key.txt \
  -o iasboxbu.cred recovery-credentials/iasboxbu.cred.age
age --decrypt -i /path/to/recovery-private-key.txt \
  -o syndicated_ingest.cred recovery-credentials/syndicated_ingest.cred.age
age --decrypt -i /path/to/recovery-private-key.txt \
  -o ogremote_ingest.cred recovery-credentials/ogremote_ingest.cred.age
age --decrypt -i /path/to/recovery-private-key.txt \
  -o stereo_tool.rc recovery-credentials/stereotool_state.cred.age

# 3. Transfer the decrypted recovery files to the restored IsadoraAir host
#    by whatever secure channel the operator normally uses (scp over
#    the restored host's own SSH, a USB drive, etc.) -- this step is
#    intentionally not prescribed further; it's a one-time transfer of
#    three small files, not something this tooling needs to automate.

# 4. On the restored host, install at the documented paths with correct
#    ownership/mode:
mv iasboxbu.cred ~/.iasboxbu.cred
mv syndicated_ingest.cred ~/.syndicated_ingest.cred
mv ogremote_ingest.cred ~/.ogremote_ingest.cred
mv stereo_tool.rc ~/.stereo_tool.rc
chmod 0600 \
  ~/.iasboxbu.cred \
  ~/.syndicated_ingest.cred \
  ~/.ogremote_ingest.cred \
  ~/.stereo_tool.rc

# 5. Verify expected key names are present WITHOUT displaying values --
#    e.g. for .iasboxbu.cred:
grep -oE '^[A-Za-z_]+=' ~/.iasboxbu.cred
# Expect: BAK_HOST=, BAK_USER=, BAK_PORT=, BAK_PATH=, BAK_PASS= (some
# lines may use "KEY = value" with spaces -- eyeball for the five names,
# don't just trust the regex found all of them).

# 6. Only once installed and verified, enable/re-enable the associated
#    jobs: isadoraair-backup.timer, syndicated-*.timer, ogremote-*.timer.
```

This procedure is deliberately plain `age --decrypt` invocations, not a
wrapper script — the task that produced this feature considered a
decrypt helper and rejected it as unnecessary: three documented commands
are simpler and safer than tooling that would need its own guarantees
about never persisting the private key, accepting it only via explicit
operator-supplied path, and writing atomically with correct modes. If
that calculus changes later (repeated real-world friction, not just
theoretical tidiness), building one remains an option — it would need to
satisfy exactly those constraints and nothing less.

### Production activation / verification

The mechanism remains disabled by default on a fresh/generic install.
On the current production station, however, the public recipient-file
configuration has since been activated through
`BACKUP_RECOVERY_AGE_RECIPIENT_FILE`; the private age identity remains
off-host. The checklist below is retained as the required activation and
verification procedure for any new/rebuilt station:

1. Generate the age recovery keypair on an off-host machine (the
   operator's recovery PC, or another trusted machine that is not this
   server) — **never on the IsadoraAir host**.
2. Store the private key externally, in at least two independent
   locations (per the operator's own stated preference).
3. Configure only the **public** recipient on the IsadoraAir host —
   `BACKUP_RECOVERY_AGE_RECIPIENT_FILE` (or `_RECIPIENT`) on
   `isadoraair-backup.service`.
4. Run `DRY_RUN=1` `deploy/backup_isadoraair.sh` and confirm the
   "Encrypting recovery credentials..." step reports `enabled` with the
   expected per-file inclusion status.
5. Inspect the resulting local archive with
   `deploy/restore/inspect_backup.sh` and confirm the new "Recovery
   credential" checks PASS.
6. Perform a real test decrypt on the off-host recovery machine (never
   the IsadoraAir host) against that same archive, confirming the
   round-trip actually works with the real keypair before trusting it.
7. Only then let the normal nightly `isadoraair-backup.timer` run use
   the new mechanism live.

## Phase 5 readiness

**PHASE 5 READY: YES** (as of 2026-08-18, external recovery-input
readiness specifically — see the distinction below).

Every row in "Secrets and credentials inventory" above is now either
**A** (a verified external source already exists), **B** (a verified
safe reprovisioning workflow exists), or confirmed **not a Phase 5
blocker at all** (StereoTool license). No row remains unresolved-C. The
three companion credential files reached A because the operator now
maintains an off-host recovery copy independent of this host — this
audit didn't discover a new mechanism, it accepted an operator decision
as the established external source, which is exactly what Class A means.

**Two readiness questions worth keeping distinct**, so a real Phase 5
drill isn't mis-scored by conflating them:

- **Recovery-input readiness: READY.** Every external dependency a
  bare-machine restore needs (GitHub access, the backup archive itself,
  the three credential files, `.env`/DB via the archive, StereoTool
  running unlicensed) has a known, verified path to obtain it.
- **Encrypted nightly recovery-secret preservation: ACTIVE on the current
  production station.** The public recipient-file configuration is present;
  the private age identity remains off-host by design. The mechanism now
  covers the three existing credential files plus secret-bearing Stereo Tool
  runtime state (`recovery-credentials/stereotool_state.cred.age`).
  Fresh/generic installs still default to disabled until an operator provides
  a public recipient. This remains defense-in-depth rather than the bootstrap
  source for retrieving the archive itself.

Nothing in this pass discovered a new blocker requiring Phase 5 to wait
further — this conclusion should not be read as "everything is
theoretically perfect," only as "every concrete gap this and prior
Phase 4.5 audits found now has a real answer."

## Backup credential recovery

`~/.iasboxbu.cred` (`BAK_HOST`/`BAK_USER`/`BAK_PORT`/`BAK_PATH`/
`BAK_PASS`) is two related but genuinely distinct needs, not one:

1. **Retrieving an existing backup archive after total host loss.**
   Before Phase 5's automated stages can even start (`00-preflight.sh`
   needs `--archive PATH`), an operator has to get a
   `isadoraair-backup-*.tar.gz` off the remote SFTP target — which
   needs these same values.
2. **Resuming future nightly backups once the restore is complete.**
   `isadoraair-backup.timer` will run
   `deploy/backup_isadoraair.sh` on its normal schedule once services
   are back up (see "Service bring-up order" below) — that script reads
   `$HOME/.iasboxbu.cred` itself and will simply fail (loudly, exit 1 —
   see the script's own `[ ! -f "$CONFIG_FILE" ]` check) until this file
   exists again on the restored host.

**Both need the exact same values**, so resolving the external source
once covers both. Resolved (2026-08-18): an operator-maintained off-host
recovery copy on the operator's local PC, independent of this host —
see the classification table above. **This off-host copy is what both
needs above actually rely on** — the plaintext file is still, by
design, never in the backup archive at all (confirmed:
`MANIFEST.txt`'s own "Secrets NEVER included in ANY form" list names it
explicitly), and even the *encrypted* copy the archive now optionally
carries (see "Encrypted recovery-credential preservation" above) is
explicitly NOT a substitute for this off-host copy — see that section's
own "bootstrap rule" for exactly why, worth reading in full rather than
assuming the encrypted copy is enough.

## Persistent storage mount

**Generic requirement**: some persistent, writable path at
`LIBRARY_ROOT` (and its `/srv/isadoraair` siblings — see
`docs/DISASTER_RECOVERY.md`'s subtree table) must exist with correct
ownership before the services that need it start. `40-station-content.sh`
creates the directory structure (including an empty `music/` mountpoint)
but never the mount itself.

**Oak Grove production reference** (an example, not a generic default —
see `docs/DISASTER_RECOVERY.md`'s own "reference evidence, not a
requirement" framing): a dedicated 1.8 TB ext4 partition
(`/dev/nvme0n1p1`), `/etc/fstab` entry:
```
UUID=ca4da361-7210-4ed6-8e74-5ddb9c92b5c4  /srv/isadoraair  ext4  defaults,noatime,nofail  0  2
```
`nofail` matters generically, not just as Oak Grove trivia: boot must
not hang if the disk is ever missing. A fresh restore target's real
UUID will differ — `blkid` the actual replacement/replica disk and
write its own `/etc/fstab` line, then `sudo mount -a` and verify with
`mount | grep isadoraair` and `df -h /srv/isadoraair`.

**Staging without the full music disk**: `95-validate.sh` and
`check_deploy_baseline` both tolerate an empty `music/` — they report it
as a warning (see `docs/DISASTER_RECOVERY.md`'s "Music library" section
on why this is a deliberately separate readiness gate), not a failure.
A restore can proceed through every automated stage, and even through
early service bring-up (web UI, library catalog browsing), with the
disk still unattached — the station just can't actually air until the
audio content itself is present.

## StereoTool

DR-10 adds `stereotool/provenance.json` to new backups. This is a
machine-readable **identity record**, not a copy of the proprietary runtime.
It records the configured binary path, binary size/SHA-256, a safely extracted
embedded product version when available, the archived service-unit hash, every
archived `.sts` profile hash, and `.stereo_tool.rc` presence/size/SHA-256 only.
The record explicitly says `binary_bundled=false` and
`runtime_state.bundled=false`; `.stereo_tool.rc` contents are never read into
the JSON and plaintext `.stereo_tool.rc` in an archive is an inspection
failure. Old pre-DR-10 archives remain valid with a provenance warning.

The binary SHA-256 is the authoritative runtime identity. `reported_version`
is descriptive evidence extracted generically from the binary's own embedded
`Thimeo Stereo Tool <version> (for Linux)` string **without executing the
binary**. The matcher is not tied to 11.05; future versions using the same
embedded product-string form are recorded automatically. If a future vendor
build changes that string format, `reported_version` may be null while the
binary SHA-256 still provides exact identity. Actual preservation of
secret-bearing live runtime state remains DR-11/DR-12 and must use encryption
rather than plaintext backup inclusion.

The binary and license are **never** part of this repo or the backup —
proprietary. **The binary itself is still a real manual step** (obtain
from the vendor, install at the expected path) — but **the license is
NOT a Phase 5 blocker, confirmed operational behavior (2026-08-18):**
StereoTool runs and processes audio with no license entered at all. The
unlicensed penalty for the feature set in use here is an occasional
audio watermark every few hours — an accepted tradeoff during disaster
recovery, not something this restore needs to work around. Entering the
real license key once the system is operational again is a roughly
one-minute manual step, done post-restore. Phase 5's automated stages,
service bring-up, and even controlled audio-chain validation may all
proceed with StereoTool unlicensed.

This is **not** the same claim as "the license is backed up or
vendor-recoverable" — that remains genuinely unverified (this audit did
not confirm StereoTool's actual reactivation mechanism: account/
purchase-order reissue vs. hardware-fingerprint-bound single activation
vs. something else). It simply means its absence during recovery is
tolerable, so resolving the *actual* reprovisioning mechanism is
optional follow-up work, not a Phase 5 or Phase 4.5 requirement.

`40-station-content.sh` restores the `.sts` processing profile (the one
piece of this genuinely backed up) and prints a checklist:

```
[ ] Profile (.sts) restored?       -- automated by 40-station-content.sh
[ ] Binary installed?              -- manual, obtain from vendor
[ ] License entered?                -- manual, post-restore, NOT a blocker;
                                       runs unlicensed with an occasional
                                       watermark until then (~1 minute to
                                       enter once ready)
[ ] Service unit valid?            -- automated by 90-system-config.sh
                                       when the backup contains
                                       etc-live/stereotool.service: the exact
                                       archived station-specific unit is
                                       restored + syntax-checked but NEVER
                                       enabled or started. The repo's
                                       stereotool.service.example remains the
                                       manual fallback when no archived unit
                                       exists.
```
The first, second, and fourth items gate **full station readiness**;
the license does not gate anything in this tooling's own sense — track
it as a reminder, not a checkpoint that blocks proceeding. See
`deploy/stereotool.service.example`'s own header comment for the
realtime-scheduling parameters (`CPUSchedulingPolicy=fifo`, priority 80,
`LimitRTPRIO=95`) that are load-bearing for glitch-free audio once it's
running.

## Certificates

`deploy/restore/90-system-config.sh` installs the **generic** nginx
template — replacement-safe HTTP/HTTPS default vhosts using
`server_name _;`, with the self-signed certificate on HTTPS. The generic
template deliberately contains no source-host hostname or private IP.
It does not assume `acme.sh`/Let's Encrypt state is recoverable (see the
secrets table above). Three options for the public HTTPS hostname, in
order of preference:

1. **Issue a fresh certificate** — re-run `acme.sh`'s DNS-01 issuance
   against the DNS provider (IONOS, for `radio.oakgroveradio.com`) once
   its own credentials are reprovisioned. Preferred: no dependency on
   anything from the dead host.
2. **Restore externally-preserved cert material**, if a copy of the
   actual `fullchain.pem`/`privkey.pem` exists somewhere outside the
   dead host (a password manager, a separate secrets vault). Faster,
   but only as good as whatever preserved it.
3. **Run temporarily on the self-signed cert only** — LAN/local access
   works immediately (see `deploy/README.md`'s "Public HTTPS with your
   own domain" section for the exact second-`server`-block pattern to
   add once a real cert is available). Public HTTPS is degraded, not
   broken — self-signed still serves the same content.

## Service bring-up order

For a same-boot restore to an older metadata writer, clear only
`/run/isadoraair/now_playing_v2.json` and `/run/isadoraair/now_playing.json`
during the stopped-service window, before starting the restored engine and
readers. Keep the encoder LKG and all other runtime state. A reboot already
clears these files. See [Now Playing restoration](NOW_PLAYING_METADATA.md#mixed-versions-and-the-update-order).

Derived from the actual `After=` dependencies declared in `deploy/`'s
unit files (not assumed) plus each companion timer's real runtime
dependency on IsadoraAir's own DB/venv:

```
PostgreSQL (running, migrated -- stages 30 + 95 already confirmed this)
  |
  v
isadoraair-validation               (r0107+; After= network; iPortal media
  |                                  validation -- see docs/IPORTAL.md)
  |
  +--> isadoraair-render            (r0109+; After= network; spoken-content
  |      |                           renders, independent of validation --
  |      |                           see docs/SPOKEN_CONTENT.md)
  |      v
  |    isadoraair-spoken-render-worker
  |                                 (r0109+; After= network, postgresql,
  |                                  render, validation; Wants= render,
  |                                  validation; idle until a spoken type
  |                                  is enabled)
  v
isadoraair-gunicorn                 (After= network, postgresql, isadoraair-validation;
                                     Wants= isadoraair-validation)
  |
  +--> isadoraair-monitoring        (After= ...gunicorn)
  |
  +--> StereoTool (external, manual -- see "StereoTool" above;
  |     After=sound.target, no IsadoraAir-side dependency)
  |       |
  |       +--> isadoraair-engine    (After= ...gunicorn)
  |       |       |
  |       |       v
  |       |     isadoraair-rbds     (After= ...gunicorn, engine, stereotool)
  |       |
  |       +--> isadoraair-encoders  (After= ...gunicorn, stereotool)
  |
  +--> companion timers/services    (syndicated-*, wx-*, ogremote-*,
  |     isadoraair-generate-dedication-intros -- all shell out to
  |     $ISA_ROOT/venv/bin/python manage.py <command>, so need
  |     gunicorn-confirmed-healthy as a practical readiness signal even
  |     though the systemd units themselves don't declare it)
  |
  +--> isadoraair-backup.timer, prune-*.timer, isadoraair-analyze.timer + .path
  |     (low-risk, no strict ordering beyond DB+venv existing)
  |
  v
nginx (public interface -- reload only once gunicorn is confirmed
  listening on 127.0.0.1:8000; this repo's install step deliberately
  never auto-reloads nginx, see 90-system-config.sh)
```

**Reconciling with `deploy/*.service`'s own declared `After=` lines is
the source of truth if this ever needs re-deriving** — the graph above
is not the Phase 4 spec's own suggested example order verbatim; it's
what the actual units say, cross-checked.

### Protected updater activation and bounded readiness

Stage 75 deliberately restores the protected Phase-D updater **without**
starting or enabling it. Activation is a separate privileged bring-up
step. Do not treat the first failed worker-socket PING immediately after
`systemctl start` as a restore failure: the supervisor can be active
before the worker has finished binding `/run/isadoraair-updater/updater.sock`.

Resolve the controller from the active runtime slot recorded by the
restored supervisor state, start the supervisor, and poll PING for at
most 30 seconds:

```bash
UPDATER_STATE=/var/lib/isadoraair-updater-bootstrap/runtime-state.json

ACTIVE_SLOT="$(
  sudo /usr/bin/python3 -I -B -c \
    'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["active_slot"])' \
    "$UPDATER_STATE"
)"

case "$ACTIVE_SLOT" in
  A|B)
    ;;
  *)
    echo "Invalid protected-updater active slot: $ACTIVE_SLOT" >&2
    exit 1
    ;;
esac

UPDATER_CTL="/var/lib/isadoraair-updater-bootstrap/runtime-slots/$ACTIVE_SLOT/updaterctl.py"

if [ ! -f "$UPDATER_CTL" ]; then
  echo "Protected-updater controller is missing: $UPDATER_CTL" >&2
  exit 1
fi

sudo systemctl enable --now updater-bootstrapd.service

updater_ready=false
for attempt in $(seq 1 30); do
  if PING_JSON="$(
    sudo /usr/bin/python3 -I -B "$UPDATER_CTL" ping 2>&1
  )"; then
    printf '%s\n' "$PING_JSON"
    updater_ready=true
    break
  fi
  sleep 1
done

if [ "$updater_ready" = true ]; then
  echo "Protected updater readiness check succeeded"
else
  echo "Updater did not become ready within 30 seconds" >&2
  sudo systemctl --no-pager --full status updater-bootstrapd.service
  exit 1
fi

systemctl is-active updater-bootstrapd.service
systemctl is-enabled updater-bootstrapd.service
```

**Start the updater before the analyzer and before any backup** when the
restored release carries protected runtime generation 17 or later. An
archive contains no hold, no update record and no lock file, and a restore
creates none. `updater-bootstrapd` makes `analyzer.lock` and `backup.lock`
when it starts. Until then `manage.py analyze_tracks`,
`publish_media --recover` and `backup_isadoraair.sh` refuse with a message
that names the missing file; nothing is lost by that. The station's own
systemd drop-ins (for example the analyzer timer's `20-fallback.conf`) are
not in an archive and have to be put back by the operator.

**The updater's database login is not in an archive either.** If
`station.json` names a `pgpass_file`, or the application user has a
`~/.pgpass`, make that file again (mode 0600, with the values of the
restored `.env`) before the first update. Without it the update stops with
`MIGRATION_OBSERVATION_FAILED` before it changes anything.

**An update that the archive still lists as running.** The archive's
database can hold an update job that had ended, but that nobody had looked
at in the Update Center before the backup. Stage 30 ends such a job as
soon as it has loaded the database: it becomes *Ended by a restore*
(`RESTORED_FROM_ARCHIVE`), with what it said before kept in its reason, and
no longer blocks new updates. It changes only the page's own record; what is
installed is what `git log -1` in the checkout says. A job that this
machine's own updater has a record of (a restore in place) is left alone,
and the page reads its outcome from the updater. On a machine
restored by a release before r0192 the page can still say `job does not
exist` and accept no update. There, with the updater answering, end it by
hand:

```bash
cd /opt/isadoraair && sudo -u "$(stat -c %U manage.py)" venv/bin/python manage.py shell -c '
from django.utils import timezone
from updatecenter.backend_client import BackendRejectedError, UpdaterClient
from updatecenter.models import UpdateJob
for job in UpdateJob.objects.filter(active_lock=1):
    try:
        UpdaterClient().get_job_status(job.id)
        print(job.id, "is known to the updater: left alone")
    except BackendRejectedError as exc:
        if str(exc) != "job does not exist":
            raise
        job.state, job.active_lock, job.finished_at = "failed", None, timezone.now()
        job.failure_classification = "RESTORED_FROM_ARCHIVE"
        job.failure_detail = "The job came with a restored archive; this updater never had it."
        job.save()
        print(job.id, "ended")
'
```

`recover_from_backup.sh` ends with `deploy/finish_recovery.sh`, which can be run again at any time. It puts back
the companions' histories and unit files that are absent, installs and selects the archive's recovery payload, says
whether this machine can make a backup, and lists what is left: units the source had enabled, drop-ins and crontab
lines that are missing, and files or disks that settings name but this machine lacks. It enables and starts nothing.

How it ends:

| Last words | Exit status | Meaning |
|---|---|---|
| `recovery PASS` | 0 | In place and checked: application, database, companions, units, histories, the private part if the archive has one, the recovery payload. Lines marked `TO DO` are yours: other logins, the crontab, plain unit files that differ here, certificate, sound cards. |
| `PRIVATE PART PENDING` | 6 | All but the private part is in place. It is still encrypted; see below. Not a full recovery yet. |
| `restored, WITHOUT a recovery payload` | 0 (`finish_recovery.sh`: 5) | The archive never had one. Prepare one (`docs/RUNTIME_BACKUP_PAYLOAD.md`) before the first backup. |
| `recovery INCOMPLETE` | 4 | Something the archive holds could not be put back or is not valid. Each is a line marked `FAILED`. Correct it and run the same command again. |

- **A payload** is selected only after it was found whole, of the checkout's release and of the installed updater. One that is already selected is
  kept if that is true of it, and otherwise reported, never replaced.
- **A file** gets its name only when it is complete and on the disk. If one is there that differs from the archive's, and it is not known to come from this
  restore, it is a `CONFLICT` and is left alone: compare the two, move yours away, and run the command again.
- **A companion checkout** that is already there must be at the archive's commit and unchanged. Otherwise the restore ends before it changes anything.

An archive made by backup script 3.5.0 or later holds the code of all three repositories, and the script that restores it:

```bash
tar -xzO -f ARCHIVE ./app.tar.gz | tar -xzO --wildcards '*/deploy/recover_from_backup.sh' > recover_from_backup.sh
```

```bash
bash recover_from_backup.sh ARCHIVE
```

If it stops, correct the cause and run the same command again. For an older archive, or if the manifest says
`One-command restore: no`, run `deploy/make_recovery_ready_archive.sh` first. An archive of a release before r0192 is
restored with the script of a newer checkout, because the restore tools of those releases cannot finish.

What may hold a login is not in the plain part of an archive. It is in `recovery-credentials/station_private.cred.age`, if the
station has encryption set up (`BACKUP_RECOVERY_AGE_RECIPIENT_FILE`); otherwise it is not in the backup at all, and the backup and
`station-state/state.json` name it. Kept in plain are only

- units, drop-ins and a crontab in which every setting and command is understood and none can hold a login, and unit files that IsadoraAir itself publishes
  (a comment or description in doubt is left out);
- the companions' `state.json` and `state_….json`, if they hold nothing but episode numbers and dates. Histories with addresses, file names or titles are in
  the encrypted part.

After decrypting, that file is a tar. Unpack it in the home folder; everything goes to `~/station-private`. If that folder is there from another
restore or an attempt that was cut off, delete it first:

```bash
age --decrypt -i /path/to/recovery-private-key.txt recovery-credentials/station_private.cred.age | tar -x -C ~
```

Run `deploy/finish_recovery.sh ARCHIVE` again. The archive records which private files are its own. The folder is used only if it holds exactly those, whole:
if it was cut off, is damaged, has a file too many, a link, or is another archive's, none of it is used and the result is `INCOMPLETE`.
Otherwise the units and the companions' files are put in place, readable by their owner only (units: root), and nothing that is there is overwritten.
Look at `crontab.txt` in it and install it by hand. When the result is `complete`, delete `~/station-private`. Later runs know that it was put back, and
ask for it again only if one of its files is gone or empty.

If a private unit or drop-in is there already with other contents, it is left alone and the result is `INCOMPLETE`, also after `~/station-private`
was deleted, until you have decided. With `~/station-private` in place, compare the two and do one of these:

- **Use the archive's:** move this machine's file out of its folder (`sudo mv`), then run `deploy/finish_recovery.sh ARCHIVE` again.
- **Keep this machine's:** run it again with the file's name, once for each file. This is remembered for that archive:

```bash
deploy/finish_recovery.sh ARCHIVE --keep-unit NAME.service.d/FILE.conf
```

The same holds for private units made for another account's folder. They are not installed: adapt them by hand, then accept yours with `--keep-unit`.

Archives made before backup script 3.5.0 have no private part. For them nothing is asked for, and a `~/station-private` that is there is not used.

A unit that only root can read is not in this machine's next backup, which runs without root; the backup names it as `cannot be read`. To have it
in the encrypted part again, let the backup's account read it, through a group of that account alone (usually the one with its own name):

```bash
sudo chgrp "$(id -gn)" /etc/systemd/system/NAME.service
```

```bash
sudo chmod 640 /etc/systemd/system/NAME.service
```

The next backup then no longer names it as unreadable, and has it in the encrypted part only.

The restore ends with the application on `main` at the archive's release, also if the archive's `main` was further on. An existing checkout whose `main` is
elsewhere is not touched: the restore ends before it changes anything. If the application is not on `main` at the end, the result is `INCOMPLETE`.

The code bundles are made only from commits that are part of the published `main` of each repository. With unpublished work checked out, the
backup succeeds and says `One-command restore: no`.

The controller is a Python source file invoked explicitly through
`/usr/bin/python3`; it does **not** need to have its executable bit set.
Test it with `-f`, not `-x`.

A successful bounded PING establishes that the worker socket has become
reachable. Inspect the returned JSON and require the protected/config/
trusted-repository readiness fields appropriate to the restored runtime.
The execution-armed state must match the intended recovery posture; do
not change that state merely to make this acceptance step pass.

If the first few PING attempts fail because the worker socket does not
yet exist or accept connections, that is normal startup convergence.
Only failure to become healthy within the bounded window is an
acceptance failure.

### Software-complete vs. audio-hardware-ready

`95-validate.sh`'s PASS means the *software* restore is complete and
internally consistent — it does **not** mean the station can air. A
staging VM or spare host commonly lacks:

- the Topping D10s (or equivalent DAC/interface),
- the studio sound card itself,
- a Mixcast or external mixer,
- the actual transmitter path.

Services safe to bring up and exercise meaningfully **without** any of
that hardware: `isadoraair-gunicorn` (web UI, library browsing, admin),
`isadoraair-monitoring` (most checks — audio-silence detection excepted),
the companion timers (fetch/deliver into the library, independent of
playback), `nginx`. Services that need real hardware to do anything
useful: `isadoraair-engine` (GStreamer needs a real ALSA sink to produce
audible output — it may start cleanly and simply produce no sound, or
fail depending on ALSA device availability), `isadoraair-encoders`
(needs a real capture device), `isadoraair-rbds`/StereoTool (need the
real processing chain). Treat their non-function on hardware-less
staging as an expected, hardware-specific readiness gap, not a software
restore failure — this distinction matters specifically because Phase
5's drill environment may not reproduce every USB device exactly.

### Pre-engine audio-output binding gate

Before starting `isadoraair-engine` on restored or replacement hardware,
run the read-only output-binding readiness check from the restored
application root:

```bash
venv/bin/python manage.py check_audio_output_bindings
```

This command does **not** open an ALSA PCM, alter any `AudioOutput` row,
or start/restart a service. It compares the engine-owned output roles' stable `device_identity`
values with the ALSA card IDs currently present on the host. The required
`Studio Monitor` row must be configured. `Stereotool Input`, when
configured, must also use a supported stable `alsa_card_id` identity that
exists on the replacement host. Unrelated `AudioOutput` rows do not gate
engine activation.

`PASS` means the restored output identities are safe to hand to the engine;
it does not prove that the downstream analog, processor, transmitter, or RF
path is correct. A `REBIND_REQUIRED` or `UNCONFIGURED` result is an
intentional pre-start stop: use Django Admin to select the replacement
hardware and its stable ALSA card identity, rerun the command, and do not
start the engine until it passes. The command never silently falls back to
a source-machine numeric output path.

Microphone/input capability is intentionally separate from this output
gate and must not be inferred from an output-gate PASS.

### Pre-engine studio-microphone binding gate

If `Studio Microphone 1` is configured, run the read-only input-binding
readiness check before starting `isadoraair-engine`:

```bash
venv/bin/python manage.py check_audio_input_bindings
```

This command does **not** open a capture PCM, alter any `AudioInput` row,
or start/restart a service. It uses the same direction-aware ALSA discovery
as Django Admin and requires the configured stable `alsa_card_id` to be
capture-capable on `DEV=0`, matching the engine's
`plughw:CARD=<id>,DEV=0` runtime contract.

A missing or completely unconfigured `Studio Microphone 1` is reported as
`NOT_CONFIGURED` and is safe for engine bring-up: the engine already treats
that state as "local studio microphone disabled." A configured mic with only
a raw/legacy device path, a blank stable identity, or an identity that is not
capture-capable on `DEV=0` is `REBIND_REQUIRED`. In that case, use Django
Admin to select the replacement capture hardware and its stable ALSA card
identity, rerun the command, and do not start the engine until the configured
mic reports `READY`.

The first mic hardware generation now uses that same stable identity
resolution as later hotplug-recovery generations. A source-host numeric
`plughw:N,M` value therefore cannot override a configured stable identity
during cold start.

### Pre-Stereo Tool hardware-binding gate

Before enabling or starting `stereotool.service` on restored/replacement
hardware, install the recovered `~/.stereo_tool.rc` with mode **0600** and run:

```bash
venv/bin/python manage.py check_stereotool_bindings
```

The normal check is deliberately read-only: it does not open an ALSA PCM,
rewrite Stereo Tool state, write an acceptance marker, or touch the service.
Stereo Tool's Linux `Device ID` strings can contain friendly labels while still
embedding source-machine numeric ALSA coordinates such as `(hw:1,0)`. Those
`hw:N,M` coordinates are host-specific; the fact that card `N` happens to exist
on the replacement host is not proof that it is the same hardware.

Bindings with an explicit `Enabled = 0` are reported but do not block by
themselves. The primary `[Soundcard - Input]` section is intentionally
fail-closed when it has a `Device ID` but no section-local `Enabled` field:
physical production evidence showed that this state can be actively capturing.
An unknown enable value, an unrecognized device-address form, missing runtime
state, no recognized hardware bindings, or an RC mode other than `0600` also
prevents the command from passing.

For an active binding that contains the recognized Linux `(hw:N,M)` form,
`REVIEW_REQUIRED` is the expected first result after bare-metal recovery.
Inspect the reported mapping in Stereo Tool on the replacement host and either
reassign it or deliberately confirm that the saved mapping is correct. After
that operator review, record acceptance of the **current** mappings:

```bash
venv/bin/python manage.py check_stereotool_bindings --accept-current
```

`--accept-current` is the only mutating mode of this command. It still never
changes `.stereo_tool.rc`, opens a PCM, starts/stops a service, or writes the
database. It writes only the host-local
`~/.stereo_tool.bindings.accepted.json` marker with mode **0600**. That marker
contains no `Device ID` strings and no Stereo Tool registration/license,
password, token, or other processor state. It contains only a schema version,
the host's `/etc/machine-id`, a SHA-256 fingerprint of the recognized
hardware-routing fields, and a SHA-256 fingerprint of the current ALSA
card-ID-to-index inventory.

Acceptance therefore does not silently travel with a restored configuration.
It becomes invalid if the recognized hardware bindings change, if the machine
ID changes, or if ALSA cards re-enumerate/change identity. Do **not** copy the
acceptance marker from the source host or treat it as a recovery artifact.
Generate it only after reviewing the mappings on the replacement host.
`--accept-current` also refuses ambiguous/unrecognized active settings and a
saved `hw:N,M` whose card index is absent from the current host.

After acceptance, rerun the normal read-only command:

```bash
venv/bin/python manage.py check_stereotool_bindings
```

`READY` is permission to proceed to deliberate Stereo Tool activation, not
proof that audio is flowing. `NOT_CONFIGURED` means there is no usable saved
hardware configuration yet; keep Stereo Tool stopped until configuration is
established and the check passes. The validator never rewrites a `Device ID`
or silently substitutes replacement hardware.

## ALSA / snd-aloop

`90-system-config.sh` installs `deploy/isadoraair-aloop.conf` to
`/etc/modprobe.d/` and `deploy/asound.conf` to `/etc/asound.conf`. The pinned
3-instance loopback layout takes effect on the next boot; ensure `snd-aloop`
is listed under `/etc/modules-load.d/` and reboot the host after installing
the modprobe configuration. Do **not** unload `snd_aloop` on a live station
merely to apply the new options. After reboot, verify with
`cat /proc/asound/cards` — three "Loopback" entries at indices 0/3/4 alongside
real hardware — or via `manage.py check_deploy_baseline`'s own snd-aloop
check.

Physical audio outputs no longer have to follow the source machine's
numeric ALSA card order: `hardware.AudioOutput` supports stable
`alsa_card_id` identities, and the engine resolves those identities to
`plughw:CARD=<id>,DEV=0`. That solves re-enumeration of the same
identified hardware; it does not make a source-station identity valid on
materially different replacement hardware. Run
`manage.py check_audio_output_bindings` before engine activation to detect
that case and require an explicit operator rebind.

The studio microphone follows the same stable-card runtime form. Its
replacement-host gate is direction-aware: a card merely appearing in
`/proc/asound/cards` is insufficient; the configured identity must also
offer capture on `DEV=0`. Run `manage.py check_audio_input_bindings` before
engine activation whenever `Studio Microphone 1` is configured.


## After bring-up: confirming real readiness

Once services are up and hardware is attached:

```bash
sudo systemctl status isadoraair-validation isadoraair-gunicorn isadoraair-engine \
  isadoraair-encoders isadoraair-monitoring isadoraair-rbds \
  isadoraair-render isadoraair-spoken-render-worker
```
`isadoraair-render` (r0109+) must be active with
`/run/isadoraair-render/render.sock` and `status.json` present (it never
listens until its start-up cleanup and a confined toolchain probe pass;
`render_health.observe()` reports `ready`). `isadoraair-spoken-render-worker`
must stay active; with no spoken type enabled it does nothing. Restored
projected spoken Tracks keep their files under `LIBRARY_ROOT`; run
`manage.py spoken_projection reconcile --dry-run` to confirm the projection
matches the restored database.
`isadoraair-validation` (r0107+) must be active with
`/run/isadoraair-validation/validator.sock` present; it refuses to listen
until its start-up cleanup succeeds and needs the host facilities listed in
`docs/IPORTAL.md` ("Required kernel facilities"). Without it uploads stay
unvalidated (fail closed); the restored ProductionMedia under
`PRODUCTION_MEDIA_ROOT/media/` remains playable regardless.
plus a real end-to-end check from the dashboard (`https://<host>/`) —
build an hour's log, confirm the engine actually plays audio, confirm a
stream connects if encoders are enabled. `manage.py
check_deploy_baseline` is read-only and safe to re-run at any point
during this process for a fast recheck.

## Known limitations (honest, not silently assumed away)

- `MANIFEST.txt` does not currently record whether the source tree was
  clean (no uncommitted changes) at backup time — a restore checks out
  exactly the recorded SHA and cannot recover anything that was
  uncommitted when the backup ran. Extending the backup script to
  record `git status --porcelain` output (or refuse to back up a dirty
  tree) is a natural future improvement, not implemented in this pass.
- `deploy/restore/90-system-config.sh`'s `nginx -t` and snd-aloop
  verification only run meaningfully against a REAL (non-staging)
  target — an isolated staging tree has no full nginx config context or
  kernel to load a module into, so those two checks are explicitly
  skipped (not faked) under `--staging-root`.
- `manage.py check_deploy_baseline` validates THIS HOST's actual,
  already-established state -- Runtime Foundation E's own canonical
  runtime (fdkaac/Kokoro/Piper component evidence, the E5 system
  surfaces, the TTS scratch surface, package prerequisites; see
  `docs/RUNTIME_DEPLOY_BASELINE.md`), not `~/kokoro` (retired in r0029;
  no longer present at all) and not a `--staging-root`'s isolated
  copies -- during Phase 4's own staging validation this meant it was
  confirming production's real, already-correct state rather than the
  freshly-staged build/venv from earlier stages. Still a genuine,
  useful check; just not staging-root-aware by design (it's meant to
  run on the real target after a real restore).
