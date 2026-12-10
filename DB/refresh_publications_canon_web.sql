\set ON_ERROR_STOP on

BEGIN;

-- biblio.refresh_serving_snapshots() refreshes every serving snapshot in this
-- ONE transaction: publication_dedup_map_web, publications_canon_web and the
-- read API's snapshots, each after those it reads. Readers keep the previous
-- snapshots until COMMIT publishes the new ones together, so the read layer
-- can never pair a newer snapshot with an older one. CONCURRENTLY keeps them
-- readable while the refresh runs, and PostgreSQL allows it inside a
-- transaction block. The function first takes a transaction-level advisory
-- lock, which serializes manual and scheduled refreshes across all hosts; a
-- failed run (psql exits on ON_ERROR_STOP) releases it together with the
-- rollback. Calling it, rather than repeating its statements, keeps this
-- file and the function from drifting apart.
SELECT biblio.refresh_serving_snapshots();

SELECT
  count(*) AS publications,
  max(snapshot_refreshed_at) AS snapshot_refreshed_at
FROM biblio.publications_canon_web;

COMMIT;
