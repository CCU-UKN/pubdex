"""The attempt memory every backfill shares: activity.backfill_attempts.

Each backfill takes a bounded batch off a queue of publications that lack its
provider's payload. Without a memory of what it tried, a row the provider
cannot match never changes, keeps its place at the front of the queue and is
served again on every run, while the rows behind it are never reached.

Every backfill records one row per processed publication, keyed by
(backfill, pub_id), with the outcome of its last attempt. Its queue serves
rows never tried first, then the longest untried, and rests rows tried within
a cooldown. An 'error' never rests: a failed lookup says nothing about what
the provider holds. A run over explicit pub ids keeps its own selection and
order, never rests a row, and still records what it tried. A dry run records
nothing.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import psycopg
from psycopg.types.json import Jsonb

LOGGER = logging.getLogger("people_pubs.backfill_attempts")

TABLE = "activity.backfill_attempts"

#: The outcomes a backfill records; the table's CHECK constraint also allows
#: 'unknown', its default, which no backfill writes.
OUTCOMES = ("updated", "merged", "no_match", "enriched", "no_new_payload", "error")

DEFAULT_COOLDOWN_DAYS = 30

#: Queue order: never tried first, then the longest untried. Callers append
#: their own tie-breakers.
ORDER_SQL = "a.last_attempt_at ASC NULLS FIRST"


def join_sql(*, pub_alias: str = "p", alias: str = "a") -> str:
    """LEFT JOIN of the attempts of the backfill bound as %(backfill)s."""
    return (
        f"LEFT JOIN {TABLE} {alias} "
        f"ON {alias}.pub_id = {pub_alias}.pub_id AND {alias}.backfill = %(backfill)s"
    )


def resting_sql(alias: str = "a") -> str:
    """True while a row rests in the cooldown bound as %(cooldown_days)s.

    A cooldown of 0 disables resting; an 'error' never rests.
    """
    return f"""(
        %(cooldown_days)s > 0
        AND {alias}.pub_id IS NOT NULL
        AND {alias}.last_outcome <> 'error'
        AND {alias}.last_attempt_at >= now() - make_interval(days => %(cooldown_days)s)
      )"""


RECORD_SQL = f"""
INSERT INTO {TABLE} AS t
  (backfill, pub_id, attempt_count, first_attempt_at, last_attempt_at, last_outcome, details)
SELECT %(backfill)s, %(pub_id)s, 1, now(), now(), %(outcome)s, %(details)s
-- A row deleted as the loser of a DOI merge has nothing left to attach to.
WHERE EXISTS (SELECT 1 FROM biblio.publications WHERE pub_id = %(pub_id)s)
ON CONFLICT (backfill, pub_id) DO UPDATE SET
  attempt_count   = t.attempt_count + 1,
  last_attempt_at = now(),
  last_outcome    = EXCLUDED.last_outcome,
  details         = COALESCE(EXCLUDED.details, t.details)
"""


def stats_marker(stats: Any) -> tuple:
    """Snapshot of a BackfillStats before one row is processed (see outcome_since)."""
    return (stats.merged, stats.updated, stats.skipped_no_match)


def outcome_since(marker: tuple, stats: Any) -> str:
    """The outcome of the row processed since marker, read off the counters
    every provider backfill keeps: a merge, an update, no record at the
    provider (no_match), or a record that added nothing (no_new_payload, for
    example an OpenAlex record whose fields a more trusted source holds)."""
    merged, updated, no_match = marker
    if stats.merged > merged:
        return "merged"
    if stats.updated > updated:
        return "updated"
    if stats.skipped_no_match > no_match:
        return "no_match"
    return "no_new_payload"


def record_params(
    backfill: str,
    pub_id: int,
    outcome: str,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Validated parameters for RECORD_SQL (also usable with executemany)."""
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown backfill attempt outcome {outcome!r}")
    if not backfill or backfill != backfill.lower():
        raise ValueError(f"backfill name must be a lower-case token, got {backfill!r}")
    return {
        "backfill": backfill,
        "pub_id": int(pub_id),
        "outcome": outcome,
        "details": Jsonb(details) if details is not None else None,
    }


def record_attempt(
    conn: psycopg.Connection,
    backfill: str,
    pub_id: int,
    outcome: str,
    details: Optional[Dict[str, Any]] = None,
) -> bool:
    """Upsert one attempt row; True if a row was written.

    Runs inside a savepoint (or a transaction of its own on an idle
    connection), so a failure to record never discards the backfill write it
    accompanies; it is logged instead. The queue selectors read the table, so
    a missing table still fails a queue run at selection time. A row deleted
    as the loser of a DOI merge writes nothing and returns False.
    """
    params = record_params(backfill, pub_id, outcome, details)
    try:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(RECORD_SQL, params)
                written = getattr(cur, "rowcount", 1)
    except psycopg.Error:
        LOGGER.warning(
            "Could not record the %s backfill attempt for pub_id=%s (outcome=%s)",
            backfill,
            pub_id,
            outcome,
            exc_info=True,
        )
        return False
    return bool(written and written > 0)
