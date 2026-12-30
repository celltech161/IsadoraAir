# Static content generations (r0157, roadmap 1.29)

## Why

After the r0156 installation both stations' Consoles could pair the new r0156
HTML with the stale r0155 `aircheck/manual_console.js`. The old script wrote to a
cassette label the new markup no longer had, the null-node exception escaped
into the Console's shared `poll()`, and deck and queue rendering stopped. At
KOGR a hard refresh fixed it. At WRJE the authenticated requests kept receiving
the stale script from Cloudflare's edge until it expired, even though the
origin, `STATIC_ROOT` and local nginx all held the right bytes. The root cause
was a fixed URL, `/static/aircheck/manual_console.js`, whose contents changed
underneath every cache in front of it.

r0157 makes two changes:

1. Pages name a URL whose contents never change (this document).
2. The Aircheck control can no longer stop Console polling, whatever script a
   cache serves ([Console polling isolation](#console-polling-isolation)).

## Design choice: whole-tree generations (Option B)

| | A: hashed file names (`manual_console.48c4f770.js`) | **B: generations (`versions/<id>/aircheck/manual_console.js`)** |
|---|---|---|
| Relative CSS/JS references | Every stylesheet must be rewritten (Admin `@import`, `url()` images, adminsortable2 icons), and a rewrite changes the referrer's hash, so the rewriting is transitive. | Unchanged. The tree keeps its layout, so `url("../img/x.svg")` resolves inside the same generation. |
| Storage backend | Django's `ManifestStaticFilesStorage`/`HashedFilesMixin` work on pathnames (`path()`, `open()`, `exists()`), which r0108 removed on purpose. It would have to be reimplemented on descriptors. | Built from r0108's existing descriptor primitives. No pathname code is needed. |
| Manifest | A mutable `staticfiles.json` must be published atomically and read by every worker. | No manifest. The identity is computed from the sources, and the published tree carries its own record. |
| Unchanged files | Keep their URLs across releases (best cache reuse). | Every URL changes when any file changes. That is about 2.7 MB per generation, and the browser cache is refilled once per release. |
| Retention | Per-file. Deciding which superseded files a cached page still needs is hard. | Per generation. A page needs exactly one tree. |
| Failure recovery | A partial manifest or a missing hashed file breaks individual assets. | A generation becomes visible only after it is complete and verified. An unavailable generation pauses release page serving. |

The collected tree is small (158 files, about 2.7 MB at KOGR), so B's extra
storage and cache use is negligible. B also keeps every r0108 property with far
less new code, so **Option B was selected**. nginx needs no change: the trees
are ordinary files under the `/static/` location it already serves.

## Identity

`static_storage.generation_entries(static_sources())` lists every file
collectstatic would collect. It uses the same finders, the default ignore
patterns and first-found-wins, giving `(name, sha256 of the source bytes,
size)` sorted by name. The generation id is the first 20 hex digits of the
SHA-256 of that list's canonical JSON.

- The id depends only on logical names and contents. Timestamps, release
  labels and Git HEAD play no part.
- Identical inputs always give the same id, so an unchanged tree reuses its
  generation.

## Publication (collectstatic post-process)

1. **Unversioned tree.** Django skips a destination whose mtime looks current.
   post_process now compares every unversioned destination's bytes with its
   source and rewrites any that differ. The unversioned paths stay in place for
   compatibility, for r0156-era cached HTML and for `DEBUG`.
2. **Generation.** If `versions/<id>/` already exists, it is verified byte for
   byte against the sources and never rewritten. A mismatch is a hard
   `StaticGenerationError`, because a published URL must never change contents.
   Otherwise the tree is built beneath the 0700 `versions/.isadoraair-private/`
   directory:
   - every file is created `O_EXCL|O_NOFOLLOW`, written and fsynced, then
     `fchmod`ed to 0644 (directories 0755);
   - every byte is re-read and verified, together with a record
     (`.isadoraair-generation.json`, mode 0600, listing names, digests and sizes);
   - one `renameat` makes it visible.

   An interruption leaves only a hidden temporary, which housekeeping removes
   once it is more than an hour old.
3. Permissions are reconciled as in r0108, then housekeeping runs (below).

Other behavior:
- `--dry-run` publishes nothing.
- `--clear` clears the unversioned tree but never `versions/`.
- `--link` is still refused.

Every operation is descriptor-relative from `/` with `O_DIRECTORY|O_NOFOLLOW`
and has no pathname fallback (r0108; see `UPDATE_CENTER.md`).

## Which generation a page names

Each production Gunicorn worker captures its release revision and static
inventory at startup. Before serving generated HTML it verifies the complete
published generation and writes a lease under the generation lock. It reuses
that lease and inventory for subsequent pages.

The protected updater advances the tracked checkout before collecting static.
Workers check the captured Git revision and index boundary before and after
Django renders HTML. If source advancement overlaps rendering, the worker
discards the result and returns a short, non-cacheable 503. An incumbent
continues returning 503 for rendered pages after advancement, including if
collection fails. A new worker serves HTML once its own revision and published
generation are ready. Temporary Git activity during worker startup clears
automatically once the original revision can be verified. If a Git status
overlaps a page that was merely opened, the page is rendered once more under the
same proof (r0194); it returns 503 only if that fails too. API responses that do not render HTML remain available through
their existing paths. DEBUG continues to use unversioned URLs.

The fence covers the supported Git source advance and restore lifecycle.
Operators should continue to use the supported installation and recovery
procedures for the live checkout.

## Retention and housekeeping

The policy is fixed (`isadoraair/static_generations.py`): there are no settings,
models, services or timers. A generation is pruned only when **every** rule
allows it:

- it is not the current generation;
- it is not one of the 10 most recently superseded;
- it was superseded **at least 180 days ago**. The clock starts at
  supersession, not creation. Reactivating a generation makes it current again
  and clears its supersession time; the clock starts over when it is superseded
  again;
- no live process holds a lease on it. Leases live in
  `versions/.isadoraair-leases/` (0700 directory, 0600 files). Each records the
  pid, process start time, boot id and PID namespace, and is judged LIVE, DEAD
  or UNCERTAIN. Only DEAD leases are removed;
- its safety can be established. An untrusted or malformed history (set aside
  and rebuilt conservatively; nothing is pruned in that run), an unjudgeable or
  unreadable lease, or a generation unknown to the history (its clock starts
  now) means it is **kept, with the reason reported**.

**When it runs.** Publication and activation, manual housekeeping, and a worker's
verification and lease creation share an exclusive flock on the pinned
`versions/` descriptor. A worker unable to acquire the lock or record a lease
temporarily returns 503 for rendered pages. An ordinary collection that
cannot obtain the lock can be retried through the normal collection/recovery
path. Once publication succeeds, cleanup failures are reported separately.

**Pruning.** With the lock held, only generations that meet all retention
criteria are detached. Removal remnants stay in the private directory under
a separate name from incomplete builds. Removal never moves a leased
generation. Later housekeeping retries private cleanup. The public tree
contains readable static assets. Verification records and history use 0600,
and the 0700 lease and staging directories are excluded from public mode
reconciliation. Collection restores those private modes if an older release
widened them (see compatibility boundaries below).

**Clock limitation.** The ten most recently superseded generations are kept by
recorded activation order, even when wall time steps backward or two events
have the same timestamp. The 180-day threshold uses ordinary wall time. An
exceptional forward clock step can shorten that age window for an older,
unleased generation outside the most recent ten. Current and leased trees
stay protected. Missing or inconsistent history is retained conservatively
until a successful collection records a current generation.

**Manual use.**
- `manage.py static_generations` lists generations read-only, with their keep
  reasons.
- `--prune` is a dry run.
- `--prune --execute` prunes.

At about 2.7 MB per generation, the policy normally keeps a few tens of MB.

## Interruption, recovery and compatibility boundaries

- **Collection fails or is interrupted.** An incomplete build remains private.
  If publication already finished, its verified tree may stay in place for
  the retry. Once the source has advanced, incumbent generation-aware workers
  pause rendered pages. The
  Update Center stops at COLLECTSTATIC_FAILED (manual) as before. Rerunning
  the collection resumes cleanly.
- **Collected, but Gunicorn not yet restarted.** Incumbent generation-aware
  workers pause rendered pages until Gunicorn starts on the new source.
- **Restore or fresh installation.** Both run collectstatic, which publishes the
  generation for the restored sources. A browser page from before a
  clean-environment restore may name a generation that no longer exists; it gets
  404s until reloaded. That is the supported boundary.
- **An older release ran collectstatic over an r0157 static root.** Releases
  before r0157 do not know the private names below `versions/`. Their
  permission repair adds 0755 and 0644 to everything, widening the lease and
  staging directories and the private records. This happens when r0156 is
  restored on the same host, or in the recovery route after a failed r0157 job.
  r0157 workers refuse a widened lease directory, so rendered pages return 503
  while `/healthz/` still passes. The next r0157 collectstatic, which a
  reinstall always runs, repairs this first. Under the generation lock it
  restores 0700 on the lease and staging directories and on interrupted builds,
  and 0600 on the history, leases, generation records and staging files. It
  does this before publishing or reusing a generation, through pinned
  descriptors, and it logs what it changed. A private file with more than one
  hard link may share its inode with a file elsewhere, so its mode is left
  unchanged and logged. Workers then admit the generation
  without a restart. A private directory replaced by a symlink, or one whose
  mode cannot be restored, fails the collection. The older release itself is
  not changed, and while it runs the widened private records are readable by
  nginx. They hold internal bookkeeping only.
- **The r0156→r0157 transition itself.** r0156 workers serve unversioned URLs,
  so until Gunicorn restarts their pages behave as before. The r0157
  `manual_console.js` defines no `manualAircheckTick`, so an r0156 page's
  `window.manualAircheckTick?.()` is a no-op and that page's polling is
  unaffected.
- **Already-loaded pages and APIs.** Versioning keeps every asset consistent with
  the HTML that names it. It does not make an already-loaded page compatible
  with future API changes. Commands from a stale page remain governed by
  server-side authority: Aircheck ownership, command UUIDs and Remote DJ fencing.

## Console polling isolation

`library/templates/library/dashboard.html`'s `poll()` no longer calls Aircheck.
`aircheck/static/aircheck/manual_console.js` runs on its own guarded timer: 1 s
display refresh, 2.5 s single-flight status requests.

- Synchronous exceptions and rejected promises are contained.
- A render failure disables the control (clicks refused) until a render
  succeeds.
- Optional display elements may be missing.
- Missing endpoint or operator wiring leaves the control disabled.
- Diagnostics are rate-limited to one per 30 s.

The Monitoring dashboard's Aircheck card is contained the same way. Browser
qualification (`library/tests/render_r0157_static_artifact.py` with
`browser_r0157_static_check.py`) reproduces the r0156 incident and verifies the
fix.
