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
| Failure recovery | A partial manifest or a missing hashed file breaks individual assets. | A generation becomes visible only after it is complete and verified. Anything else falls back explicitly to the unversioned URL. |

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
   Otherwise the tree is built in a private `versions/.isadoraair-static-<random>`
   directory:
   - every file is created `O_EXCL|O_NOFOLLOW`, written and fsynced, then
     `fchmod`ed to 0644 (directories 0755);
   - every byte is re-read and verified, together with a record
     (`.isadoraair-generation.json`, listing names, digests and sizes);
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

- **Binding.** Each web worker binds its generation when it loads its code:
  `wsgi.py` calls `prime_process_generation()`, and Gunicorn has no `--preload`.
  `{% static %}` and Admin `Media` then return
  `/static/versions/<that id>/<name>`.
- **Old workers keep their own generation.** An old worker still running during
  an installation keeps naming the generation of the code it loaded, and that
  generation stays published. A worker never names a generation that a later
  collection published for different code.
- **Fallback.** If the process's generation is not published, or its record or a
  file fails the check, the URL falls back to the unversioned path and the reason
  is logged:
  - WARNING when not yet published (development, tests, before the first
    collection);
  - ERROR when present but inconsistent.

  An unpublished generation is checked again every 10 seconds. `DEBUG` always
  uses unversioned URLs.
- **Leases.** Before first naming its generation, a worker records a lease (see
  Retention).

Station media (logos, the PWA icon under `/media/ui_theme/`) is not static and is
untouched by any of this.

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

**When it runs.** Housekeeping runs after every successful publication, under an
exclusive `flock` on the `versions/` descriptor (60 s timeout). Its failures are
logged and never undo the publication. Its steps are: activate the history, clear
stale temporaries, remove dead leases, prune.

**How pruning is safe against workers.** Pruning renames the generation aside,
then re-reads the leases. A worker that leased the generation in the meantime
gets it back, because workers lease first and then re-check.

**Manual use.**
- `manage.py static_generations` lists generations read-only, with their keep
  reasons.
- `--prune` is a dry run.
- `--prune --execute` prunes.

At about 2.7 MB per generation, the policy normally keeps a few tens of MB.

## Interruption, recovery and compatibility boundaries

- **Collection fails or is interrupted.** No new generation becomes visible. The
  current generation and every retained one stay intact and are what running
  workers name. The Update Center stops at COLLECTSTATIC_FAILED (manual) as
  before. Rerunning the collection resumes cleanly.
- **Collected, but Gunicorn not yet restarted.** Old workers keep naming their
  own (retained) generation. New workers name the new one.
- **Restore or fresh installation.** Both run collectstatic, which publishes the
  generation for the restored sources. A browser page from before a
  clean-environment restore may name a generation that no longer exists; it gets
  404s until reloaded. That is the supported boundary.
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
