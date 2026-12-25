# Tags in Bulk Edit: recommendation

**Deferred to a roadmap item of its own.** Bulk Edit writes the database only, by design (`library/services/track_bulk_edit.py`), up to
1,000 Tracks in one web request. Writing tags there is not a contained change.

## Why

- Each file is rewritten and then decoded once to keep its waveform verified. That is well under a second for a song, but minutes for a full
  selection, and longer on WRJE's hard disk. It cannot happen inside a request.
- After a restart it must be known which files are done. That needs a table, hence a migration, and a worker that takes part in the analyzer's lock.

## Proposed design

1. Preview, confirmation, token and stale-edit check stay. The preview adds, per Track, which chosen fields the format can hold, and
   which files cannot be written.
2. Apply writes the database as today and, in the same transaction, one row per Track in a new table: chosen fields and values, the file's
   witness, state, reason. **Only the fields chosen in this edit**, never the whole record; *clear* removes that tag.
3. The background analyzer works through them, after operators' single requests and one file at a time: Track row and path unchanged,
   `media_publication.editing`, the shared writer `_write_file_tags` (moved out of `views.py`, extended by *clear*), then `tag_edits.Edit`. A file that
   is on a deck keeps playing, because the writer's behaviour is as in Track Detail today; whether to wait for it is to be decided.
4. A file error ends that row only. The page shows both results: *Database: 480 changed. File tags: 471 written, 6 without tag support, 3 failed*, with a list and retry.
5. Ready to Air, holds and scheduling are not touched. Scheduling fields never create a row.

## Scope

One additive migration, a job service beside the integrity checks, the writer, preview and result in Bulk Edit, and tests for artwork, unrelated
tags, formats, restart and concurrent edits. About the size of the integrity-check job (r0173): one release, Gunicorn restart, analyzer
inactive during installation. No engine restart. It fits 3.11, *metadata synchronization*.
