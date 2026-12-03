-- Creates activity.backfill_attempts, one attempt memory for every backfill, with the attribution backfill's attempts copied in.
-- backward-compatible: yes
--
-- Each backfill takes a bounded batch off a queue of publications that lack
-- its provider's payload. Without a memory of what it tried, a row the
-- provider cannot match keeps its place at the front of the queue and is
-- served again on every run, while the rows behind it are never reached.
-- Every backfill records one row per publication it processed, keyed by the
-- backfill's name and the publication: how often it tried, when it first and
-- last tried, and the outcome of its last attempt. Its queue serves rows
-- never tried first, then the longest untried, and rests rows tried within a
-- cooldown; a row whose last outcome is 'error' never rests
-- (people_pubs.sync.backfill_attempts).
--
-- activity.attribution_backfill_attempts, the attribution backfill's own
-- table, stays as it is: the preceding PubDex release keeps writing it after
-- an image rollback. Its rows are copied here once, as backfill
-- 'attribution', with its three own columns in details.

CREATE TABLE activity.backfill_attempts (
  backfill text NOT NULL,
  pub_id bigint NOT NULL REFERENCES biblio.publications (pub_id) ON DELETE CASCADE,
  attempt_count integer NOT NULL DEFAULT 0,
  first_attempt_at timestamptz NOT NULL DEFAULT now(),
  last_attempt_at timestamptz NOT NULL DEFAULT now(),
  last_outcome text NOT NULL DEFAULT 'unknown',
  details jsonb,
  PRIMARY KEY (backfill, pub_id),
  CONSTRAINT backfill_attempts_backfill_chk CHECK (backfill ~ '^[a-z][a-z_]*$'),
  CONSTRAINT backfill_attempts_outcome_chk CHECK (last_outcome IN
    ('updated', 'merged', 'no_match', 'enriched', 'no_new_payload', 'error', 'unknown'))
);

COMMENT ON TABLE activity.backfill_attempts IS
  'One row per backfill and publication it processed: attempts, first and last attempt, the last outcome, '
  'and details the backfill keeps. A backfill''s queue rests rows tried within its cooldown, except errors.';

CREATE INDEX idx_backfill_attempts_last ON activity.backfill_attempts (backfill, last_attempt_at);
CREATE INDEX idx_backfill_attempts_pub ON activity.backfill_attempts (pub_id);

GRANT SELECT, INSERT, UPDATE, DELETE ON activity.backfill_attempts TO app_writer;
GRANT SELECT ON activity.backfill_attempts TO app_readonly;

INSERT INTO activity.backfill_attempts
  (backfill, pub_id, attempt_count, first_attempt_at, last_attempt_at, last_outcome, details)
SELECT 'attribution', a.pub_id, a.attempt_count, a.first_attempt_at, a.last_attempt_at, a.last_outcome,
       jsonb_build_object('missing_before', to_jsonb(a.missing_before),
                          'missing_after', to_jsonb(a.missing_after),
                          'became_attributed', a.became_attributed)
FROM activity.attribution_backfill_attempts a
ON CONFLICT (backfill, pub_id) DO NOTHING;
