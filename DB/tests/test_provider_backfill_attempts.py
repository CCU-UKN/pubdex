"""The Semantic Scholar, DataCite and OpenAlex backfills remember what they tried.

Each takes a bounded batch off a queue of publications that lack its
provider's payload. Each records one outcome per processed row in
activity.backfill_attempts, and its queue serves never-tried rows first, then
the longest untried, resting rows tried within the cooldown (errors never
rest).

One parametrized harness per backfill: the queue SQL, the outcome recorded
for each processed row, nothing recorded under --dry-run, and the command-line
flag. Offline: the database stage, the provider client and backfill_one are
replaced.
"""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Callable, Dict

import pytest

from people_pubs.sync import backfill_attempts as attempts
from people_pubs.sync import (
    datacite_backfill,
    openalex_backfill,
    semantic_scholar_backfill,
)


class _Cursor:
    def __init__(self):
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    autocommit = True

    def __init__(self):
        self.cur = _Cursor()
        self.commits = 0
        self.rollbacks = 0

    def cursor(self, *a, **kw):
        return self.cur

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class _DummyClient:
    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        pass


def _run_semantic(module, **over):
    kwargs = dict(
        dsn=None, api_key=None, max_n=150, only_pub_id=None, merge_mode="doi", sleep_s=0.0,
        dry_run=False, force=False, source_token="semantic", rewrite_sot=None,
        refresh_authorships=False, include_department=False, search_count=5,
    )
    kwargs.update(over)
    return module.run_semantic_backfill(**kwargs)


def _run_datacite(module, **over):
    kwargs = dict(
        dsn=None, token=None, max_n=200, only_pub_id=None, merge_mode="doi", sleep_s=0.0,
        dry_run=False, force=False, source_token="datacite", rewrite_sot=None,
        refresh_authorships=False, include_department=False, search_count=5,
        debug_json=False, debug_json_max_chars=0,
    )
    kwargs.update(over)
    return module.run_datacite_backfill(**kwargs)


def _run_openalex(module, **over):
    kwargs = dict(
        dsn=None, mailto=None, max_n=200, only_pub_ids=None, merge_mode="doi", sleep_s=0.0,
        dry_run=False, force=False, source_token="openalex", rewrite_sot=None,
        refresh_authorships=False, include_department=False,
    )
    kwargs.update(over)
    return module.run_openalex_backfill(**kwargs)


#: backfill name -> (module, client attribute to stub, runner)
BACKFILLS: Dict[str, tuple] = {
    "semantic": (semantic_scholar_backfill, "SemanticScholarClient", _run_semantic),
    "datacite": (datacite_backfill, "DataCiteClient", _run_datacite),
    "openalex": (openalex_backfill, "OpenAlexHTTP", _run_openalex),
}


@pytest.fixture(params=sorted(BACKFILLS))
def backfill(request):
    name = request.param
    module, client_attr, runner = BACKFILLS[name]
    return SimpleNamespace(name=name, module=module, client_attr=client_attr, run=runner)


def test_queue_mode_serves_untried_first_and_rests_recent_attempts(backfill):
    conn = _Conn()
    list(backfill.module.iter_publications_to_backfill(
        conn, only_pub_ids=None, max_n=200, force=False, cooldown_days=30,
    ))
    sql, params = conn.cur.executed[0]
    assert attempts.join_sql() in sql
    assert params["backfill"] == backfill.name and params["cooldown_days"] == 30
    assert "NOT " + attempts.resting_sql() in sql
    order = sql[sql.index("ORDER BY"):]
    assert "NULLS FIRST" in order, "never-tried rows first"
    assert order.index("a.last_attempt_at") < order.index("p.updated_at"), "then the row's age"


def test_explicit_pub_ids_never_rest(backfill):
    """backfill_all hands over its own selection; the queue rules do not apply."""
    conn = _Conn()
    list(backfill.module.iter_publications_to_backfill(
        conn, only_pub_ids=[7, 3], max_n=10, force=True, cooldown_days=30,
    ))
    sql, params = conn.cur.executed[0]
    assert ("%(pub_ids)s::bigint[] IS NOT NULL OR NOT " + attempts.resting_sql()) in sql
    assert params["pub_ids"] == [7, 3]


def _patch_run(monkeypatch, backfill, effects: Dict[int, Callable[[Any], None]]):
    conn = _Conn()

    @contextmanager
    def fake_db_conn(_dsn=None):
        yield conn

    pubs = [SimpleNamespace(pub_id=pid, doi=f"10.5555/{pid}", title="T", year=None, venue=None,
                            source_of_truth="orcid", raw_json={}, is_preprint=False)
            for pid in effects]

    def fake_backfill_one(_conn, _client, pub, **kw):
        effects[pub.pub_id](kw["stats"])

    recorded = []
    monkeypatch.setattr(backfill.module, "db_conn", fake_db_conn)
    monkeypatch.setattr(backfill.module, backfill.client_attr, _DummyClient)
    monkeypatch.setattr(backfill.module, "iter_publications_to_backfill", lambda *a, **kw: iter(pubs))
    monkeypatch.setattr(backfill.module, "backfill_one", fake_backfill_one)
    monkeypatch.setattr(
        attempts, "record_attempt",
        lambda conn, name, pub_id, outcome, details=None: recorded.append((name, pub_id, outcome)) or True,
    )
    return conn, recorded


def _updated(stats):
    stats.matched += 1
    stats.updated += 1


def _no_match(stats):
    stats.skipped_no_match += 1


def _merged(stats):
    stats.matched += 1
    stats.updated += 1
    stats.merged += 1


def _nothing_new(stats):
    stats.matched += 1


def _boom(stats):
    raise RuntimeError("synthetic provider failure")


def test_every_processed_row_records_its_outcome(monkeypatch, backfill):
    conn, recorded = _patch_run(monkeypatch, backfill, {
        1: _updated, 2: _no_match, 3: _boom, 4: _merged, 5: _nothing_new,
    })
    stats = backfill.run(backfill.module)
    assert recorded == [
        (backfill.name, 1, "updated"),
        (backfill.name, 2, "no_match"),
        (backfill.name, 3, "error"),
        (backfill.name, 4, "merged"),
        (backfill.name, 5, "no_new_payload"),
    ]
    assert stats.attempts_recorded == 5 and stats.errors == 1 and stats.failed_pub_ids == {3}
    assert conn.rollbacks == 1


def test_a_dry_run_records_nothing(monkeypatch, backfill):
    _conn, recorded = _patch_run(monkeypatch, backfill, {1: _updated, 2: _no_match})
    stats = backfill.run(backfill.module, dry_run=True)
    assert recorded == [] and stats.attempts_recorded == 0


def test_the_cli_flag(backfill):
    parse = backfill.module.parse_args
    assert parse([]).attempt_cooldown_days == attempts.DEFAULT_COOLDOWN_DAYS
    assert parse(["--attempt-cooldown-days", "0"]).attempt_cooldown_days == 0
    with pytest.raises(SystemExit):
        parse(["--attempt-cooldown-days", "-1"])
    with pytest.raises(ValueError):
        backfill.run(backfill.module, attempt_cooldown_days=-1)


def test_semantic_commits_each_row_so_a_failure_keeps_earlier_work(monkeypatch):
    """A failing row's rollback must not discard an earlier row's update or
    its attempt record, so the Semantic Scholar backfill commits per row."""
    _module, client_attr, runner = BACKFILLS["semantic"]
    target = SimpleNamespace(name="semantic", module=semantic_scholar_backfill,
                             client_attr=client_attr, run=runner)
    conn, recorded = _patch_run(monkeypatch, target, {1: _updated, 2: _boom, 3: _updated})
    runner(semantic_scholar_backfill)
    # row 1 committed, row 2 rolled back then its error committed, row 3 committed, final commit
    assert conn.commits == 4 and conn.rollbacks == 1
    assert [r[2] for r in recorded] == ["updated", "error", "updated"]


def test_openalex_counts_its_errors_and_returns_its_stats(monkeypatch):
    """A failing OpenAlex row is counted and the run returns its stats. A
    record whose fields a more trusted source holds (matched, nothing written)
    rests as no_new_payload."""
    _module, client_attr, runner = BACKFILLS["openalex"]
    target = SimpleNamespace(name="openalex", module=openalex_backfill,
                             client_attr=client_attr, run=runner)
    _conn, recorded = _patch_run(monkeypatch, target, {1: _boom, 2: _nothing_new})
    stats = runner(openalex_backfill)
    assert stats.errors == 1 and stats.failed_pub_ids == {1}
    assert recorded == [("openalex", 1, "error"), ("openalex", 2, "no_new_payload")]
