-- r0162 schema-dependency preflight for library_track.file_hash. Read only.
-- Run BEFORE the migration (r0161 schema). Every section labelled MUST BE EMPTY has to return no rows.
\set ON_ERROR_STOP on
\pset footer off
BEGIN TRANSACTION READ ONLY;

\echo '== server, database and role'
SELECT version();
SELECT current_database() AS database, current_user AS role, current_setting('transaction_read_only') AS read_only;

\echo '== library migration state (expect 0106 applied, no 0107)'
SELECT name FROM django_migrations WHERE app = 'library' AND name >= '0106' ORDER BY name;

\echo '== the column (expect one row)'
SELECT format_type(atttypid, atttypmod) AS type, attnotnull AS not_null
FROM pg_attribute WHERE attrelid = 'library_track'::regclass AND attname = 'file_hash' AND NOT attisdropped;

\echo '== expected dependents: the two Django indexes and, on PostgreSQL 18, the NOT NULL constraint'
SELECT x.type, x.identity
FROM pg_depend d
JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
CROSS JOIN LATERAL pg_identify_object(d.classid, d.objid, d.objsubid) x
WHERE d.refclassid = 'pg_class'::regclass AND a.attrelid = 'library_track'::regclass AND a.attname = 'file_hash'
ORDER BY 1, 2;

\echo '== MUST BE EMPTY: any other dependent object (views, materialized views, triggers, foreign keys, extra indexes)'
SELECT x.type, x.identity
FROM pg_depend d
JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
CROSS JOIN LATERAL pg_identify_object(d.classid, d.objid, d.objsubid) x
WHERE d.refclassid = 'pg_class'::regclass AND a.attrelid = 'library_track'::regclass AND a.attname = 'file_hash'
  AND x.identity !~ '^public\.library_track_file_hash_[0-9a-f]{8}(_like)?$'
  AND x.identity !~ '^library_track_file_hash_not_null on public\.library_track$';

\echo '== MUST BE EMPTY: routines, views or triggers whose text names the column'
SELECT 'routine' AS kind, n.nspname || '.' || p.proname AS name
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND p.prosrc ~* '\mfile_hash\M'
UNION ALL
SELECT 'view', n.nspname || '.' || c.relname
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('v', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND pg_get_viewdef(c.oid) ~* '\mfile_hash\M'
UNION ALL
SELECT 'trigger', tgname FROM pg_trigger
WHERE NOT tgisinternal AND pg_get_triggerdef(oid) ~* '\mfile_hash\M';

\echo '== MUST BE EMPTY: logical publications (a downstream replica could read the column)'
SELECT pubname FROM pg_publication;

\echo '== review: other roles with privileges on library_track (each one is a possible outside reader)'
SELECT DISTINCT grantee FROM information_schema.role_table_grants
WHERE table_name = 'library_track' AND grantee <> current_user ORDER BY 1;
SELECT DISTINCT grantee FROM information_schema.column_privileges
WHERE table_name = 'library_track' AND column_name = 'file_hash' AND grantee <> current_user ORDER BY 1;

\echo '== review: database-level settings and locale (a full-restore recovery must recreate these)'
SELECT pg_encoding_to_char(encoding) AS encoding, datcollate, datctype FROM pg_database WHERE datname = current_database();
SELECT setrole::regrole AS role, setconfig FROM pg_db_role_setting
WHERE setdatabase = (SELECT oid FROM pg_database WHERE datname = current_database());

\echo '== gate: BLOCKERS counts every row in the MUST BE EMPTY sections'
SELECT 'BLOCKERS=' || (
  (SELECT count(*) FROM pg_depend d
     JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
     CROSS JOIN LATERAL pg_identify_object(d.classid, d.objid, d.objsubid) x
   WHERE d.refclassid = 'pg_class'::regclass AND a.attrelid = 'library_track'::regclass AND a.attname = 'file_hash'
     AND x.identity !~ '^public\.library_track_file_hash_[0-9a-f]{8}(_like)?$'
     AND x.identity !~ '^library_track_file_hash_not_null on public\.library_track$')
  + (SELECT count(*) FROM pg_proc pr JOIN pg_namespace n ON n.oid = pr.pronamespace
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND pr.prosrc ~* '\mfile_hash\M')
  + (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.relkind IN ('v', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
       AND pg_get_viewdef(c.oid) ~* '\mfile_hash\M')
  + (SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal AND pg_get_triggerdef(oid) ~* '\mfile_hash\M')
  + (SELECT count(*) FROM pg_publication)
) AS gate;

\echo '== information: Tracks holding a stored hash (these values are destroyed by the migration)'
SELECT count(*) AS tracks, count(*) FILTER (WHERE file_hash <> '') AS tracks_with_hash FROM library_track;

ROLLBACK;
