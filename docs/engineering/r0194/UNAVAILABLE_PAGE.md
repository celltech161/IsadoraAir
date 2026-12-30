# r0194: the "temporarily unavailable" page

**Why it appears.** A worker proves for every HTML page that source and static files are its own, before and after
rendering (r0157, `docs/STATIC_GENERATIONS.md`). It watches the checkout's `index`, `HEAD`, refs and their folder. Any
change of these between the two looks gives a 503.

**Why a backup caused it.** `git status`, run by the backup to note whether the checkout is clean, refreshes the index:
it takes `index.lock` for some milliseconds and may rewrite `index` though no file changed.

**What changed.**

1. The backup's reads use `git --no-optional-locks`: they no longer touch the index.
2. A GET or HEAD whose proof fails is rendered once more, after waiting at most 0.4 s for a lock to go. The second page
   passes exactly the same proof as the first, against the commit the worker started with, or is not sent either.
3. The page itself is dark, self-contained and tries again every 10 seconds, only for a page that was merely opened. After
   a form was sent nothing repeats by itself: the page says that the action may already have been carried out.

**What did not.** What counts as proof, the 503 status, `no-store` and `Retry-After`. A real source advance, changed
files, missing or altered static files and a held lock still give the page. No protected updater file was changed.

| Tested (`isadoraair/tests/test_web_release.py`) | Result |
|---|---|
| index refresh, fetch, or a short lock during a render | page is served |
| source advance during the first or the second render | 503 |
| edited file, altered static file, lock that stays | 503, within 1.5 s |
| POST overtaken by Git activity | 503, view ran once, no refresh |
| update interrupted between source and static files | 503 until a new worker starts (existing tests) |

This is a commit of its own and can be left out.
