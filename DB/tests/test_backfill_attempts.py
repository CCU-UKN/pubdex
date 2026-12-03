"""The attempt memory every backfill shares (activity.backfill_attempts).

One row per (backfill, publication). SQL shape and parameter tests; the SQL
runs against PostgreSQL in
tests/integration/test_crossref_backfill_attempts_integration.py.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from people_pubs.sync import backfill_attempts as attempts

SCHEMA_CHANGE = Path(__file__).resolve().parents[1] / "schema" / "0002_backfill_attempts.sql"


def test_the_join_is_per_backfill():
    sql = attempts.join_sql()
    assert sql == (
        "LEFT JOIN activity.backfill_attempts a "
        "ON a.pub_id = p.pub_id AND a.backfill = %(backfill)s"
    )
    assert "x.pub_id = q.pub_id" in attempts.join_sql(pub_alias="q", alias="x")


def test_resting_rules():
    sql = attempts.resting_sql()
    assert "%(cooldown_days)s > 0" in sql, "cooldown 0 disables resting"
    assert "a.last_outcome <> 'error'" in sql, "an error never rests"
    assert "make_interval(days => %(cooldown_days)s)" in sql
    assert attempts.ORDER_SQL == "a.last_attempt_at ASC NULLS FIRST", "never-tried first"


def test_record_sql_is_keyed_by_backfill_and_publication():
    sql = attempts.RECORD_SQL
    assert "INSERT INTO activity.backfill_attempts" in sql
    assert "ON CONFLICT (backfill, pub_id) DO UPDATE" in sql
    assert "WHERE EXISTS (SELECT 1 FROM biblio.publications WHERE pub_id = %(pub_id)s)" in sql
    assert "details         = COALESCE(EXCLUDED.details, t.details)" in sql


def test_the_outcomes_are_those_the_table_allows():
    """The table's CHECK lists the backfills' outcomes and its default."""
    text = SCHEMA_CHANGE.read_text(encoding="utf-8")
    allowed = text.split("CHECK (last_outcome IN", 1)[1].split(")", 1)[0]
    listed = {part.strip().strip("'") for part in allowed.replace("(", "").split(",")}
    assert listed == set(attempts.OUTCOMES) | {"unknown"}


def test_record_params_validate_and_wrap_details():
    params = attempts.record_params("attribution", "7", "enriched", {"missing_after": []})
    assert params["backfill"] == "attribution" and params["pub_id"] == 7
    assert params["details"].obj == {"missing_after": []}, "details travel as JSONB"
    assert attempts.record_params("datacite", 1, "no_match")["details"] is None
    with pytest.raises(ValueError):
        attempts.record_params("datacite", 1, "matched")
    for bad in ("", "DataCite", "Crossref"):
        with pytest.raises(ValueError):
            attempts.record_params(bad, 1, "updated")


def test_the_outcome_is_read_off_the_counters():
    stats = SimpleNamespace(merged=0, updated=0, skipped_no_match=0)
    marker = attempts.stats_marker(stats)
    assert attempts.outcome_since(marker, stats) == "no_new_payload"
    stats.skipped_no_match += 1
    assert attempts.outcome_since(marker, stats) == "no_match"
    stats.updated += 1
    assert attempts.outcome_since(marker, stats) == "updated"
    stats.merged += 1
    assert attempts.outcome_since(marker, stats) == "merged", "a merge also counts as an update"


class _Cur:
    def __init__(self, fail=False, rowcount=1):
        self.fail, self.rowcount, self.executed = fail, rowcount, []

    def execute(self, sql, params=None):
        if self.fail:
            raise psycopg.errors.UndefinedTable("relation does not exist")
        self.executed.append((sql, params))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def __init__(self, cur):
        self.cur, self.savepoints = cur, 0

    @contextmanager
    def transaction(self):
        self.savepoints += 1
        yield

    def cursor(self, *a, **kw):
        return self.cur


def test_record_attempt_writes_inside_a_savepoint():
    conn = _Conn(_Cur())
    assert attempts.record_attempt(conn, "semantic", 3, "updated") is True
    assert conn.savepoints == 1
    sql, params = conn.cur.executed[0]
    assert sql == attempts.RECORD_SQL and params["backfill"] == "semantic"


def test_a_merged_away_row_writes_nothing():
    assert attempts.record_attempt(_Conn(_Cur(rowcount=0)), "crossref", 3, "merged") is False


def test_a_failed_recording_is_logged_not_raised(caplog):
    caplog.set_level(logging.WARNING, logger="people_pubs.backfill_attempts")
    assert attempts.record_attempt(_Conn(_Cur(fail=True)), "openalex", 9, "no_match") is False
    assert "Could not record the openalex backfill attempt for pub_id=9" in caplog.text
