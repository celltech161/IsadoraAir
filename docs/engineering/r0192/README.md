# r0192 — Restore corrections and Track Splitting polish (engineering candidate)

Baseline: r0191, `f8bf4b4c8830f8d51ac995813bef99da90fd115d`. Not a release: no number, manifest or guide is published by this branch.

## What changed

| ID | Before | Now | Where |
|---|---|---|---|
| A1 | A restored database can list an update as running. The new machine's updater never had that job, so the page could not end it and every later update was refused. | Restore stage 30 ends it right after it has loaded (or adopted) the database: *Ended by a restore* (`interrupted`, `RESTORED_FROM_ARCHIVE`), with its former state and step kept in the reason. | `deploy/restore/30-postgresql.sh`, `updatecenter/presentation.py` |
| A2 | Stage 95 reported installed GStreamer namespaces as missing. PyGObject 3.56 loads `gi.repository` namespaces only on import; the check looked for them as attributes. | The check imports them, as the engine does, with the application's own Python. Stage 95 runs the check of the *restored* release, so for archives of older releases it imports them first in the same process. | `isadoraair/deploy_baseline.py`, `deploy/restore/95-validate.sh` |
| A3 | Without `DB_PORT` in `.env`, stage 30 ended with status 1 and no message. | The port is read by the application's own rules; without the line it is 5432. A value that is no port is refused. Every failure names the operation. The `postgres` commands use the same port; before, they always used 5432. | `deploy/restore/30-postgresql.sh` |
| B1 | The headings *First part (A)* and *Second part (B)* sat on the border of their cards. | Inside, as headings of a labelled group. | `library/templates/library/track_split.html` |
| B2 | After a split the operator was back at the editor. | See below. | `library/views_split.py`, five templates |
| 1 | The Backup panel showed what was true when the page was opened. | It asks again while the page is open: every 4 seconds while a backup runs, else every 30. | `updatecenter/` |
| 2 | A complete update after which only the recovery payload was outstanding said *Needs Attention*. | *Succeeded, recovery payload refresh needed*. Anything else outstanding, or not certain, still says *Needs Attention*. | `updatecenter/presentation.py` |
| 3 | `GENERATION17.md` named the updater's Git store wrongly. | It says where the name is set, and the usual one. | document only |
| 5 | Tests of the updater, restore and backup suites that failed on r0190 as well. | Repaired, except those under "Tests that still fail". | tests only |

### A1: what is touched, and what is not

One row of the page's own table, only while a restore loads or adopts a database, and only the row that holds `active_lock = 1`. A job that this
machine's updater has a record of (a restore in place) is left alone; the page reads its end from that updater. Nothing below `/var/lib/isadoraair-updater`
is changed, neither jobs nor holds, and admission of updates is the same code as before. A second run finds nothing to do.

### B2: after a split

The three places that open the editor say where they are; the editor returns there when, and only when, it sees the operation `completed`.

- **Media Upload History:** its filters, sort order, page and open session are in its address, so the same view opens again.
- **Hidden Track Detection:** the last scan is kept in the browser tab (`sessionStorage`, per user) and shown again with its time. **Nothing is scanned again.** The Track that was split is marked.
- **Track Detail:** the Track that was kept, or the first new one if neither part kept it. This is also the way back if there is no valid origin.

The return address is accepted only if it is a path of this site that resolves to one of four known pages; the server builds the address it redirects to. The
completion page only reads: it redirects for a completed split of that Track and shows anything else on the editor, where failures and pending work stay
visible. A completed split keeps its links on the editor too, for someone who left early; a new split has to be asked for with its own button.

## Scope of a release

No protected runtime file changes (generation 17 stays, nothing to sign, no payload refresh), no migration, dependency, static file, systemd or nginx change.
Gunicorn is the only restart.

RESULTS

## Tests that still fail

They fail on r0190 and r0191 as well and are not counted as passing.

- **Real media validation in the test sandbox** (`active_messages` playout publication, 14, and other tests that need a valid upload): the test process and the
  validation service are separate sandboxes, and the service may not reopen a file of the other (`docs/TEST_ISOLATION.md`). The station has one file system
  view; there the same confinement opens the file. Repair means changing how the sandbox separates its processes, which this work may not do.
- **`WeatherDataDirDjangoImportRegressionTests`** (2): they need a child process with settings that the test-safety guard refuses.

## Left for later

- `.git/index.lock` left by an interrupted git makes an update fail after its migrations: generation 18.
- The items excluded by the workorder: update sequencing, dependency handling, managed `.path` units, pending manual actions, automatic payload refresh,
  VoiceTrack tests, tag synchronization, more split formats.
