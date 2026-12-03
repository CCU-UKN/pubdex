"""The Crossref backfill remembers what it tried, and follows DOI aliases.

Crossref answers a DOI that is an alias of another with 301 ->
/works/<primary>. Without following the redirect, get_work() would raise on
every alias, and each alias row would fail every run. And a row that found no
match would keep its place at the front of the queue unless its attempt is
remembered.

Offline: the HTTP boundary is an httpx.MockTransport and the database stage is
replaced.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager

import httpx
import psycopg
import pytest

from people_pubs.sync import crossref_backfill as cb
from people_pubs.sync.scaffold import BackfillStats

ALIAS = "10.5555/old-alias"
PRIMARY = "10.5555/primary"


# --------------------------------------------------------------------------- #
# 1. DOI aliases: the 301 is followed, not raised
# --------------------------------------------------------------------------- #
def _crossref_transport(seen: list[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == f"/works/{ALIAS}":
            return httpx.Response(301, headers={"Location": f"/works/{PRIMARY}"})
        if request.url.path == f"/works/{PRIMARY}":
            return httpx.Response(200, json={"message": {"DOI": PRIMARY, "title": ["T"]}})
        return httpx.Response(404, json={"message": "Resource not found."})

    return httpx.MockTransport(handler)


def test_get_work_follows_the_alias_redirect_to_the_primary_record():
    seen: list[str] = []
    cr = cb.CrossrefHTTP(mailto=None, transport=_crossref_transport(seen))
    try:
        msg = cr.get_work(ALIAS)
    finally:
        cr.close()
    assert msg == {"DOI": PRIMARY, "title": ["T"]}
    assert seen == [f"/works/{ALIAS}", f"/works/{PRIMARY}"]


def test_get_work_still_maps_404_to_no_record():
    cr = cb.CrossrefHTTP(mailto=None, transport=_crossref_transport([]))
    try:
        assert cr.get_work("10.5555/unknown") is None
    finally:
        cr.close()


def test_an_alias_match_is_logged_and_updates_the_row_in_place(monkeypatch, caplog):
    """No row holds the primary DOI, so nothing merges; the row keeps its own
    DOI and gains the primary record's payload."""
    updates: list[dict] = []
    monkeypatch.setattr(cb, "find_pub_by_doi", lambda conn, doi: None)
    monkeypatch.setattr(cb, "update_publication_in_place", lambda conn, pub_id, **kw: updates.append(kw))

    class FakeCr:
        def get_work(self, doi):
            return {"DOI": PRIMARY, "title": ["Primary title"], "container-title": ["J"]}

        def search_best_by_title(self, title, year):
            raise AssertionError("a DOI match never searches by title")

    pub = cb.PubRow(
        pub_id=12, doi=ALIAS, title="Old title", year=2001, venue=None,
        source_of_truth="orcid", raw_json={}, is_preprint=False,
    )
    caplog.set_level(logging.INFO, logger="people_pubs.crossref_backfill")
    outcome = cb.backfill_one(
        None, FakeCr(), pub, source_token="crossref", merge_mode="doi", dry_run=True,
        refresh_authorships=False, include_department=False, stats=BackfillStats(),
        title_fallback=True,
    )
    assert outcome == "updated"
    assert f"resolved DOI alias {ALIAS} -> {PRIMARY}" in caplog.text
    assert updates and updates[0]["doi"] is None, "an existing DOI is never overwritten"
    assert updates[0]["raw_json_patch"]["crossref"]["DOI"] == PRIMARY


def test_an_alias_whose_primary_another_row_holds_merges_into_it(monkeypatch):
    """With --merge-mode doi the two rows of one work become one, which holds
    the primary DOI."""
    merges: list = []
    updates: list = []
    other = cb.PubRow(
        pub_id=40, doi=PRIMARY, title="Primary title", year=2001, venue="J",
        source_of_truth="crossref", raw_json={"crossref": {"DOI": PRIMARY}}, is_preprint=False,
    )
    monkeypatch.setattr(cb, "find_pub_by_doi", lambda conn, doi: other if doi == PRIMARY else None)
    monkeypatch.setattr(cb, "_clear_publication_doi", lambda *a, **kw: None)
    monkeypatch.setattr(cb, "update_publication_in_place", lambda conn, pub_id, **kw: updates.append((pub_id, kw)))
    monkeypatch.setattr(cb, "merge_publications",
                        lambda conn, winner_pub_id, loser_pub_id, dry_run: merges.append((winner_pub_id, loser_pub_id)))

    class FakeCr:
        def get_work(self, doi):
            return {"DOI": PRIMARY, "title": ["Primary title"], "container-title": ["J"]}

    pub = cb.PubRow(
        pub_id=12, doi=ALIAS, title="Old title", year=2001, venue=None,
        source_of_truth="orcid", raw_json={}, is_preprint=False,
    )
    stats = BackfillStats()
    outcome = cb.backfill_one(
        None, FakeCr(), pub, source_token="crossref", merge_mode="doi", dry_run=True,
        refresh_authorships=False, include_department=False, stats=stats,
    )
    assert outcome == "merged" and stats.merged == 1
    assert len(merges) == 1
    winner, _loser = merges[0]
    assert updates[0][0] == winner and updates[0][1]["doi"] == PRIMARY


def test_backfill_one_reports_no_match():
    class NoRecord:
        def get_work(self, doi):
            return None

    pub = cb.PubRow(
        pub_id=1, doi="10.5555/x", title="T", year=None, venue=None,
        source_of_truth="orcid", raw_json={}, is_preprint=False,
    )
    stats = BackfillStats()
    outcome = cb.backfill_one(
        None, NoRecord(), pub, source_token="crossref", merge_mode="doi", dry_run=True,
        refresh_authorships=False, include_department=False, stats=stats,
    )
    assert outcome == "no_match" and stats.skipped_no_match == 1


# --------------------------------------------------------------------------- #
# 2. Recording an attempt
# --------------------------------------------------------------------------- #
class _RecCursor:
    def __init__(self, fail: bool) -> None:
        self.fail = fail
        self.executed: list[tuple] = []

    def execute(self, sql, params=None):
        if self.fail:
            raise psycopg.errors.UndefinedTable("relation does not exist")
        self.executed.append((sql, params))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _RecConn:
    def __init__(self, fail: bool = False) -> None:
        self.cur = _RecCursor(fail)
        self.savepoints = 0

    @contextmanager
    def transaction(self):
        self.savepoints += 1
        yield

    def cursor(self, *a, **kw):
        return self.cur


def test_record_attempt_upserts_and_guards_against_merged_away_rows():
    conn = _RecConn()
    assert cb.record_backfill_attempt(conn, 42, "no_match") is True
    sql, params = conn.cur.executed[0]
    assert "INSERT INTO activity.backfill_attempts" in sql
    assert "WHERE EXISTS (SELECT 1 FROM biblio.publications WHERE pub_id = %(pub_id)s)" in sql
    assert "ON CONFLICT (backfill, pub_id) DO UPDATE" in sql and "attempt_count + 1" in sql
    assert params == {"backfill": "crossref", "pub_id": 42, "outcome": "no_match", "details": None}
    assert conn.savepoints == 1, "recorded inside its own savepoint"


def test_record_attempt_rejects_unknown_outcomes():
    with pytest.raises(ValueError):
        cb.record_backfill_attempt(_RecConn(), 1, "matched")
    with pytest.raises(ValueError):
        # A valid outcome of another backfill, but not one Crossref records.
        cb.record_backfill_attempt(_RecConn(), 1, "enriched")


def test_a_failed_recording_is_logged_not_raised(caplog):
    """It must never discard the backfill write it accompanies."""
    caplog.set_level(logging.WARNING, logger="people_pubs.backfill_attempts")
    assert cb.record_backfill_attempt(_RecConn(fail=True), 9, "updated") is False
    assert "Could not record the crossref backfill attempt for pub_id=9" in caplog.text


# --------------------------------------------------------------------------- #
# 3. The run records one outcome per processed row and exits 1 on errors
# --------------------------------------------------------------------------- #
class _LoopConn:
    autocommit = True

    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def _patch_run(monkeypatch, outcomes: dict, recorded: list, *, backlog=(3, 0)):
    conn = _LoopConn()

    @contextmanager
    def fake_db_conn(_dsn=None):
        yield conn

    pubs = [
        cb.PubRow(pub_id=pid, doi=f"10.5555/{pid}", title="T", year=None, venue=None,
                  source_of_truth="orcid", raw_json={}, is_preprint=False)
        for pid in outcomes
    ]

    def fake_backfill_one(conn, cr, pub, **kw):
        result = outcomes[pub.pub_id]
        if isinstance(result, Exception):
            raise result
        return result

    class DummyCr:
        def __init__(self, **kw):
            pass

        def close(self):
            pass

    monkeypatch.setattr(cb, "db_conn", fake_db_conn)
    monkeypatch.setattr(cb, "iter_publications_to_backfill", lambda conn, **kw: iter(pubs))
    monkeypatch.setattr(cb, "count_backfill_candidates", lambda *a, **kw: backlog)
    monkeypatch.setattr(cb, "backfill_one", fake_backfill_one)
    monkeypatch.setattr(cb, "CrossrefHTTP", DummyCr)
    monkeypatch.setattr(
        cb, "record_backfill_attempt",
        lambda conn, pub_id, outcome: recorded.append((pub_id, outcome)) or True,
    )
    return conn


def _run(**over):
    kwargs = dict(
        dsn=None, mailto=None, max_n=200, only_pub_ids=None, merge_mode="doi",
        sleep_s=0.0, dry_run=False, force=False, refresh_authorships=False,
        source_token="crossref", include_department=False,
    )
    kwargs.update(over)
    return cb.run_crossref_backfill(**kwargs)


def test_every_processed_row_gets_its_outcome_and_errors_are_recorded_too(monkeypatch):
    recorded: list = []
    conn = _patch_run(
        monkeypatch,
        {1: "updated", 2: "no_match", 3: RuntimeError("synthetic failure"), 4: "merged"},
        recorded,
    )
    stats = _run()
    assert recorded == [(1, "updated"), (2, "no_match"), (3, "error"), (4, "merged")]
    assert (stats.processed, stats.errors, stats.attempts_recorded) == (4, 1, 4)
    assert stats.failed_pub_ids == {3}
    assert conn.rollbacks == 1


def test_a_dry_run_records_nothing(monkeypatch):
    recorded: list = []
    _patch_run(monkeypatch, {1: "updated", 2: "no_match"}, recorded)
    stats = _run(dry_run=True)
    assert recorded == [] and stats.attempts_recorded == 0


def test_the_backlog_line_reports_resting_and_unreached_rows(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="people_pubs.crossref_backfill")
    _patch_run(monkeypatch, {1: "no_match"}, [], backlog=(1500, 200))
    _run()
    assert "1500 candidate(s), 200 resting in the 30-day attempt cooldown, 1300 eligible, 1 examined" in caplog.text
    assert "1299 eligible candidate(s) not reached this run" in caplog.text


def test_cooldown_must_not_be_negative():
    with pytest.raises(ValueError):
        _run(attempt_cooldown_days=-1)
    with pytest.raises(SystemExit):
        cb.parse_args(["--attempt-cooldown-days", "-1"])
    assert cb.parse_args([]).attempt_cooldown_days == 30


def _main_with(monkeypatch, errors: int) -> list:
    seen: list = []

    def fake_run(**kw):
        seen.append(kw)
        stats = BackfillStats()
        stats.errors = errors
        return stats

    monkeypatch.setattr(cb, "run_crossref_backfill", fake_run)
    return seen


def test_main_exits_1_when_a_row_failed(monkeypatch):
    seen = _main_with(monkeypatch, errors=2)
    with pytest.raises(SystemExit) as exc:
        cb.main(["--max", "5"])
    assert exc.value.code == 1
    assert seen[0]["title_fallback"] is False and seen[0]["attempt_cooldown_days"] == 30


def test_main_returns_normally_without_errors(monkeypatch):
    seen = _main_with(monkeypatch, errors=0)
    cb.main(["--title-fallback", "--attempt-cooldown-days", "0"])
    assert seen[0]["title_fallback"] is True and seen[0]["attempt_cooldown_days"] == 0
