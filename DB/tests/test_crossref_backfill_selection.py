"""What a queue run of the Crossref backfill may put in its batch.

A queue run takes a bounded --max batch off the front of its queue. If a row
Crossref cannot match kept its place there, the same batch would be served on
every run while the rows behind it were never reached, and every run would
look like a success. Three rules prevent that: a row that cannot match is not
queued (no DOI and no title fallback), the run logs how much of the queue it
did not reach, and every attempt is recorded in activity.backfill_attempts,
so the queue serves never-tried rows first, then the longest untried, and
rests rows tried within the cooldown.

Offline: the SQL and its parameters are captured, not run; the integration
test runs them against PostgreSQL.
"""
from __future__ import annotations

from people_pubs.sync import crossref_backfill as cb


class FakeCursor:
    """Captures the SQL and params instead of running them."""

    def __init__(self, result=None):
        self.executed = []
        self._result = result if result is not None else []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return self._result

    def fetchone(self):
        # count_backfill_candidates reads (total, resting).
        return (len(self._result), 0)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeConn:
    def __init__(self, result=None):
        self.cursor_obj = FakeCursor(result)

    def cursor(self, *a, **kw):
        return self.cursor_obj


def _select(title_fallback: bool, cooldown_days: int = 0):
    conn = FakeConn()
    list(
        cb.iter_publications_to_backfill(
            conn, only_pub_ids=None, max_n=200, force=False,
            title_fallback=title_fallback, cooldown_days=cooldown_days,
        )
    )
    return conn.cursor_obj.executed[0]


def test_rows_without_a_doi_are_not_queued_when_the_fallback_is_off():
    """Without a DOI and without the title fallback there is nothing to look
    up: the row would be a certain no-match that still takes a place."""
    sql, params = _select(title_fallback=False)
    assert "p.doi IS NOT NULL" in sql, "selection must exclude DOI-less rows"
    assert params["title_fallback"] is False


def test_rows_without_a_doi_are_queued_when_the_fallback_is_on():
    _, params = _select(title_fallback=True)
    assert params["title_fallback"] is True


def test_the_guard_is_a_parameter_not_a_branch():
    """The same SQL either way: the bound parameter drives the predicate."""
    sql_off, _ = _select(title_fallback=False)
    sql_on, _ = _select(title_fallback=True)
    assert sql_off == sql_on


def test_the_queue_keeps_the_row_age_as_tie_breaker_and_a_limit():
    sql, params = _select(title_fallback=False)
    assert "ORDER BY" in sql and "p.updated_at ASC" in sql
    assert "LIMIT %(max_n)s" in sql
    assert params["max_n"] == 200


def test_the_backlog_count_ignores_the_batch_limit():
    """It answers 'how many match', not 'how many were taken'."""
    conn = FakeConn(result=[1, 2, 3])
    cb.count_backfill_candidates(conn, force=False, title_fallback=False)
    sql, params = conn.cursor_obj.executed[0]
    assert "count(*)" in sql
    assert "LIMIT" not in sql, "the backlog total must not be capped by --max"
    assert params == {"backfill": "crossref", "force": False, "title_fallback": False, "cooldown_days": 0}


def test_the_backlog_count_applies_the_same_doi_guard():
    """Otherwise the total would not match what can be worked on."""
    conn = FakeConn()
    cb.count_backfill_candidates(conn, force=False, title_fallback=False)
    sql, _ = conn.cursor_obj.executed[0]
    assert "p.doi IS NOT NULL" in sql


def test_queue_mode_rests_recent_attempts_and_serves_the_untried_first():
    sql, params = _select(title_fallback=False, cooldown_days=30)
    assert "LEFT JOIN activity.backfill_attempts a" in sql
    assert "a.backfill = %(backfill)s" in sql and params["backfill"] == "crossref"
    assert "AND NOT" in sql and "make_interval(days => %(cooldown_days)s)" in sql
    assert params["cooldown_days"] == 30
    order = sql[sql.index("ORDER BY"):]
    assert order.index("a.last_attempt_at ASC NULLS FIRST") < order.index("p.updated_at ASC")


def test_an_error_never_rests_and_a_zero_cooldown_rests_nothing():
    assert "a.last_outcome <> 'error'" in cb._RESTING_SQL
    assert "%(cooldown_days)s > 0" in cb._RESTING_SQL


def test_explicit_pub_ids_ignore_the_cooldown_and_the_attempts_table():
    """backfill_all hands over its own selection; the queue rules do not apply."""
    conn = FakeConn()
    list(
        cb.iter_publications_to_backfill(
            conn, only_pub_ids=[7, 3], max_n=10, force=True, cooldown_days=30,
        )
    )
    sql, params = conn.cursor_obj.executed[0]
    assert "backfill_attempts" not in sql
    assert "ORDER BY" not in sql and "LIMIT" not in sql
    assert "p.pub_id = ANY(%(pub_ids)s::bigint[])" in sql
    assert params["pub_ids"] == [7, 3]


def test_the_backlog_count_reports_resting_rows_by_the_same_rules():
    conn = FakeConn(result=[1, 2, 3])
    total, resting = cb.count_backfill_candidates(
        conn, force=False, title_fallback=False, cooldown_days=30
    )
    sql, params = conn.cursor_obj.executed[0]
    assert (total, resting) == (3, 0)
    assert params["cooldown_days"] == 30
    assert cb._RESTING_SQL in sql and cb._CANDIDATE_SQL in sql
