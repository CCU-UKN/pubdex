-- ============================================================================
-- Set the canon date policy (app.canon_date_policy).
--
-- When a publication's dates straddle a Membership boundary, legacy leaves
-- it undecided, a review case. online_first uses the Online or Print date
-- that demonstrably came first; an order the dates cannot show stays a
-- review case. See DB/CANON_POLICY.md.
--
-- The decision note records who decided, when and why. The table refuses a
-- blank or placeholder note for online_first; its trigger stamps updated_at.
-- Exactly one row must change, or nothing does. When the meaning of a mode
-- changes, set it again with a note recording the rule being applied.
--
-- From the repository root, using the operator's libpq connection settings:
--
--   psql -X -q -v ON_ERROR_STOP=1 -v mode=online_first \
--     -v note='Reporting board, 2026-12-01: the date a work first appeared counts' \
--     -f DB/queries/set_canon_date_policy.sql
--
-- On success it prints exactly one line, after the commit:
--   CANON_DATE_POLICY result=success mode=<mode> updated_at=<timestamptz>
--
-- Afterwards, refresh the serving snapshots and take a backup:
--   PYTHONPATH=DB python -m people_pubs.sync.attribution_rules recompute --refresh-only
--   ./DB/run_backup.sh
-- DEPLOYMENT.md and KUBERNETES.md give the container and backup commands.
-- ============================================================================
\set ON_ERROR_STOP on
\if :{?mode}
\else
  \echo 'set_canon_date_policy: pass -v mode=legacy|online_first'
  SELECT 1 / 0 AS missing_mode;
\endif
\if :{?note}
\else
  \echo 'set_canon_date_policy: pass -v note=<the decision, who, when>'
  SELECT 1 / 0 AS missing_note;
\endif

BEGIN;
WITH changed AS (
  UPDATE app.canon_date_policy
  SET mode = :'mode',
      note = :'note'
  WHERE singleton
  RETURNING 1
)
SELECT count(*) = 1 AS changed_one FROM changed \gset
\if :changed_one
\else
  \echo 'set_canon_date_policy: expected exactly one policy row; nothing changed'
  ROLLBACK;
  SELECT 1 / 0 AS no_policy_row;
\endif
COMMIT;

SELECT 'CANON_DATE_POLICY result=success mode=' || mode || ' updated_at=' || updated_at::text AS line
FROM app.canon_date_policy
WHERE singleton \gset
\echo :line
