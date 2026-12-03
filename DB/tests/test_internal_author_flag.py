"""Every writer of biblio.authorships.is_internal_at_ingest, offline.

The flag feeds biblio.publications_clean.internal_authors, so it is TRUE
exactly when the row is linked to a person whose app.people.person_kind is
'internal'; a row linked to an external person, or to no person, is FALSE.
Each writer sets it from the person the row ends up linked to.

No database: a scripted fake connection answers the person_kind lookup and
the authorship selects, and records every write. Set-based SQL (the merges,
the upsert's ON CONFLICT branch, the repair command) is pinned by its shape
here and runs against a database in
tests/integration/test_internal_author_classification_integration.py.
"""
from __future__ import annotations

import io
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import psycopg
import pytest

from people_pubs.db import authorships as authorships_mod
from people_pubs.db.authorships import upsert_authorship
from people_pubs.db.people import INTERNAL_PERSON_KIND, person_is_internal, person_is_internal_sql
from people_pubs.sync import attach_authorship as attach_mod
from people_pubs.sync import crossref_backfill as crossref_mod
from people_pubs.sync import merge_people as merge_people_mod
from people_pubs.sync import merge_publication_duplicates as dedup_mod
from people_pubs.sync import relink_authorships as relink_mod
from people_pubs.sync import repair_internal_flags as repair_mod

# Synthetic person ids: Ada Example is internal, Bert Example external.
ADA = 101
BERT = 102
MISSING = 999

KINDS: Dict[int, str] = {ADA: "internal", BERT: "external"}

LINKED_CASES = [
    pytest.param(ADA, True, id="internal"),
    pytest.param(BERT, False, id="external"),
]

SCHEMA_010 = Path(__file__).resolve().parents[1] / "init" / "010_ingestion_runtime_schema.sql"
RESULTING_PERSON = "COALESCE(biblio.authorships.person_id, EXCLUDED.person_id)"


def _norm(sql: str) -> str:
    return " ".join(sql.split())


class FakeCursor:
    def __init__(self, conn: "FakeConn") -> None:
        self.conn = conn
        self._rows: List[Dict[str, Any]] = []
        self.rowcount = 0

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        text = _norm(sql)
        self.conn.executed.append((text, params))
        if self.conn.fail_on and text.startswith(self.conn.fail_on):
            raise psycopg.errors.InsufficientPrivilege("permission denied for the synthetic table")
        self._rows = list(self.conn.answer(text, params))
        self.rowcount = self.conn.rowcounts.get(text.split(" ", 1)[0], len(self._rows))

    def fetchone(self) -> Optional[Dict[str, Any]]:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> List[Dict[str, Any]]:
        return list(self._rows)


class FakeConn:
    """Answers person_kind lookups from KINDS; anything else through `extra`."""

    def __init__(self, extra: Optional[Callable[[str, Any], Optional[list]]] = None) -> None:
        self.extra = extra
        self.executed: List[Tuple[str, Any]] = []
        self.commits = 0
        self.rollbacks = 0
        self.autocommit = True
        self.rowcounts: Dict[str, int] = {}
        self.fail_on: Optional[str] = None

    def cursor(self, row_factory: Any = None) -> FakeCursor:
        return FakeCursor(self)

    def answer(self, text: str, params: Any) -> list:
        if text.startswith("SELECT person_kind FROM app.people WHERE person_id"):
            kind = KINDS.get(params[0])
            return [{"person_kind": kind}] if kind else []
        if self.extra is not None:
            rows = self.extra(text, params)
            if rows is not None:
                return rows
        return []

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def writes(self, table: str = "biblio.authorships") -> List[Tuple[str, Any]]:
        return [
            (t, p)
            for t, p in self.executed
            if t.startswith(f"UPDATE {table} ") or t.startswith(f"INSERT INTO {table} ")
        ]


def _flag_param(text: str, params: Any) -> Any:
    """The value bound to is_internal_at_ingest in one recorded write."""
    if text.startswith("INSERT INTO"):
        cols = [c.strip() for c in text.split("(", 1)[1].split(")", 1)[0].split(",")]
        return params[cols.index("is_internal_at_ingest")]
    head, sep, _ = text.partition("is_internal_at_ingest = %s")
    assert sep, f"write does not bind the flag: {text}"
    return params[head.count("%s")]


# ---------------------------------------------------------------------------
# person_is_internal and its SQL form
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("person_id, expected", LINKED_CASES)
def test_person_is_internal_reads_person_kind(person_id: int, expected: bool) -> None:
    assert person_is_internal(FakeConn(), person_id) is expected


def test_unlinked_and_unknown_people_are_not_internal() -> None:
    conn = FakeConn()
    assert person_is_internal(conn, None) is False
    assert conn.executed == [], "an unlinked author needs no lookup"
    assert person_is_internal(conn, MISSING) is False


def test_only_the_internal_kind_is_internal() -> None:
    assert INTERNAL_PERSON_KIND == "internal"


def test_person_is_internal_sql_is_null_safe_and_kind_based() -> None:
    expr = person_is_internal_sql("x.person_id")
    assert expr.startswith("COALESCE((SELECT ")
    assert "person_kind::text = 'internal'" in expr
    assert "WHERE kind_p.person_id = x.person_id" in expr
    assert expr.endswith(", FALSE)")


# ---------------------------------------------------------------------------
# upsert_authorship (every importer)
# ---------------------------------------------------------------------------


def _upsert(conn: FakeConn, person_id: Optional[int], position: int = 2) -> None:
    upsert_authorship(
        conn=conn,
        publication_id=7,
        author_position=position,
        author_name="Ada Example",
        author_orcid=None,
        person_id=person_id,
        affiliations=["Synthetic Institute"],
        is_corresponding=False,
        order_tag="middle",
        equal_contrib_tag=None,
        raw_author_json={"given": "Ada", "family": "Example"},
    )


@pytest.mark.parametrize("person_id, expected", LINKED_CASES)
def test_upsert_insert_flag_follows_person_kind(person_id: int, expected: bool) -> None:
    conn = FakeConn()  # no stored row, neither by person nor by position
    _upsert(conn, person_id)
    (write,) = conn.writes()
    assert write[0].startswith("INSERT INTO biblio.authorships")
    assert _flag_param(*write) is expected


def test_upsert_unlinked_author_is_not_internal() -> None:
    conn = FakeConn()
    _upsert(conn, None)
    (write,) = conn.writes()
    assert _flag_param(*write) is False


@pytest.mark.parametrize("person_id, expected", LINKED_CASES)
def test_upsert_update_of_the_persons_row_overwrites_a_wrong_flag(person_id: int, expected: bool) -> None:
    def extra(text: str, params: Any) -> Optional[list]:
        if text.startswith("SELECT * FROM biblio.authorships WHERE pub_id = %s AND person_id = %s"):
            return [{"author_position": 2, "person_id": person_id, "is_internal_at_ingest": not expected}]
        return None

    conn = FakeConn(extra)
    _upsert(conn, person_id)
    (write,) = conn.writes()
    assert write[0].startswith("UPDATE biblio.authorships")
    assert "WHERE pub_id = %s AND person_id = %s" in write[0]
    assert _flag_param(*write) is expected


@pytest.mark.parametrize("person_id, expected", LINKED_CASES)
def test_upsert_linking_an_unlinked_position_row(person_id: int, expected: bool) -> None:
    def extra(text: str, params: Any) -> Optional[list]:
        if text.startswith("SELECT person_id, author_position FROM biblio.authorships"):
            return [{"person_id": None, "author_position": 2}]
        return None

    conn = FakeConn(extra)
    _upsert(conn, person_id)
    (write,) = conn.writes()
    assert "AND person_id IS NULL" in write[0]
    assert _flag_param(*write) is expected


def test_upsert_position_conflict_classifies_the_person_it_keeps() -> None:
    """ON CONFLICT keeps the stored person, so the flag follows that person.

    Taking EXCLUDED's flag would clear an internal author's flag on a rerun
    that matched nobody, or set it for a stored external person when this
    payload matched someone else.
    """
    conn = FakeConn()
    _upsert(conn, None)
    (write,) = conn.writes()
    conflict = write[0].split("ON CONFLICT", 1)[1]
    assert f"person_id = {RESULTING_PERSON}" in conflict
    assert f"is_internal_at_ingest = {_norm(person_is_internal_sql(RESULTING_PERSON))}" in conflict
    assert "EXCLUDED.is_internal_at_ingest" not in conflict
    assert authorships_mod._RESULTING_PERSON_IS_INTERNAL_SQL == person_is_internal_sql(RESULTING_PERSON)


# ---------------------------------------------------------------------------
# relink_authorships and attach_authorship
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("person_id, expected", LINKED_CASES)
def test_relink_flag_follows_person_kind(monkeypatch, person_id: int, expected: bool) -> None:
    def extra(text: str, params: Any) -> Optional[list]:
        if "FROM information_schema.columns" in text:
            return [
                {"column_name": c}
                for c in (
                    "pub_id", "person_id", "author_position", "display_name_at_pub",
                    "author_name", "paper_orcid", "author_orcid",
                    "is_internal_at_ingest", "updated_at",
                )
            ]
        if text.startswith("SELECT ctid, pub_id, person_id"):
            return [{
                "ctid": "(0,1)", "pub_id": 7, "person_id": None, "author_position": 2,
                "display_name_at_pub": "Ada Example", "author_name": "Ada Example",
                "paper_orcid": None, "author_orcid": None,
            }]
        return None

    conn = FakeConn(extra)

    @contextmanager
    def fake_db_conn(dsn: Any):
        yield conn

    monkeypatch.setattr(relink_mod, "db_conn", fake_db_conn)
    monkeypatch.setattr(relink_mod, "lookup_internal_person_for_author", lambda c, n, o: person_id)

    stats = relink_mod.run_relink_authorships(
        dsn=None, only_pub_id=7, max_n=10, overwrite=False, write_aliases=False, dry_run=False,
    )
    assert stats.updated == 1
    (write,) = conn.writes()
    assert write[1][0] == person_id, "the link itself is written"
    assert _flag_param(*write) is expected


@pytest.mark.parametrize("person_id, expected", LINKED_CASES)
def test_attach_flag_follows_person_kind(person_id: int, expected: bool) -> None:
    conn = FakeConn()
    attach_mod._update_authorship_person_id(
        conn, ctid="(0,1)", person_id=person_id,
        has_internal_flag=True, has_updated_at=True, dry_run=False,
    )
    (write,) = conn.writes()
    assert write[1][0] == person_id
    assert _flag_param(*write) is expected


# ---------------------------------------------------------------------------
# merge_people
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("keep_id, expected", LINKED_CASES)
def test_merge_people_moved_rows_follow_the_kept_person(keep_id: int, expected: bool) -> None:
    conn = FakeConn()
    drop_id = BERT if keep_id == ADA else ADA
    merge_people_mod._move_authorships(conn, keep_id=keep_id, drop_id=drop_id)
    (write,) = conn.writes()
    assert write[0].startswith("UPDATE biblio.authorships SET person_id = %s, is_internal_at_ingest = %s")
    assert write[1] == (keep_id, expected, drop_id)


# ---------------------------------------------------------------------------
# Publication merges (set-based SQL)
# ---------------------------------------------------------------------------


def _crossref_move_sql() -> str:
    conn = FakeConn()  # neither publication found: the provenance block is skipped
    crossref_mod.merge_publications(conn, winner_pub_id=1, loser_pub_id=2, dry_run=False)
    (write,) = conn.writes()
    return write[0]


def test_crossref_merge_neither_copies_nor_combines_stored_flags() -> None:
    """A re-ingestion's merge has to be able to clear a wrong TRUE."""
    sql = _crossref_move_sql()
    assert " OR EXCLUDED.is_internal_at_ingest" not in sql
    assert "biblio.authorships.is_internal_at_ingest" not in sql
    assert "a.is_internal_at_ingest" not in sql, "the loser's flag is not copied either"


def test_crossref_merge_flag_follows_the_resulting_person() -> None:
    sql = _crossref_move_sql()
    insert_part, conflict = sql.split("ON CONFLICT", 1)
    assert f"is_internal_at_ingest = {_norm(person_is_internal_sql(RESULTING_PERSON))}" in conflict
    # A moved row keeps its person unless the winner already lists that
    # person; then the person is dropped, and with it the flag.
    flag_case = re.search(r"CASE WHEN a\.person_id IS NULL THEN FALSE (.*?) END AS is_internal_at_ingest", insert_part)
    assert flag_case, insert_part
    assert "THEN FALSE ELSE " + _norm(person_is_internal_sql("a.person_id")) in flag_case.group(0)


def _dedup_move_sql() -> Tuple[str, Any]:
    def extra(text: str, params: Any) -> Optional[list]:
        if text.startswith("SELECT pub_id, doi, year, venue, source_of_truth, raw_json, source_provenance"):
            return [
                {"pub_id": 1, "doi": None, "year": None, "venue": None, "source_of_truth": "crossref",
                 "raw_json": None, "source_provenance": None, "is_preprint": False},
                {"pub_id": 2, "doi": None, "year": None, "venue": None, "source_of_truth": "orcid",
                 "raw_json": None, "source_provenance": None, "is_preprint": False},
            ]
        return None

    conn = FakeConn(extra)
    dedup_mod.merge_publications(conn, keep_pub_id=1, drop_pub_id=2, dry_run=False)
    inserts = [(t, p) for t, p in conn.writes() if t.startswith("INSERT INTO biblio.authorships")]
    assert len(inserts) == 1
    return inserts[0]


def test_duplicate_merge_recomputes_the_flag_of_every_moved_row() -> None:
    sql, params = _dedup_move_sql()
    select_part = sql.split("SELECT", 1)[1]
    assert _norm(person_is_internal_sql("a.person_id")) in select_part
    assert "a.is_internal_at_ingest" not in select_part
    assert "a.is_corresponding, is_internal_at_ingest" not in select_part
    assert params == (1, 2)


# ---------------------------------------------------------------------------
# The curated overlay of the baseline
# ---------------------------------------------------------------------------


def test_force_person_override_follows_the_forced_persons_kind() -> None:
    text = _norm(SCHEMA_010.read_text(encoding="utf-8"))
    view = text.split("CREATE OR REPLACE VIEW biblio.authorships_curated", 1)[1]
    view = view.split("CREATE OR REPLACE VIEW", 1)[0]
    assert "WHEN mo.mode = 'force_person' THEN TRUE" not in view
    assert "WHEN mo.mode = 'force_person' THEN COALESCE(ov.person_kind = 'internal', FALSE)" in view
    assert "LEFT JOIN app.people ov ON ov.person_id = mo.override_person_id" in view


# ---------------------------------------------------------------------------
# repair_internal_flags
# ---------------------------------------------------------------------------


def test_repair_sql_compares_and_sets_the_flag_from_the_person() -> None:
    expected = _norm(person_is_internal_sql("a.person_id"))
    repair_sql = _norm(repair_mod.REPAIR_SQL)
    assert repair_sql.startswith("UPDATE biblio.authorships a SET is_internal_at_ingest = " + expected)
    assert repair_sql.endswith("WHERE a.is_internal_at_ingest IS DISTINCT FROM " + expected)
    report_sql = _norm(repair_mod.REPORT_SQL)
    assert "WHERE a.is_internal_at_ingest IS DISTINCT FROM " + expected in report_sql
    assert "display_name" not in report_sql and "author_name" not in report_sql, "the report names nobody"


def _repair_conn(counts: Dict[str, int], fixed: int) -> FakeConn:
    def extra(text: str, params: Any) -> Optional[list]:
        if text.startswith("WITH disagreeing AS"):
            return [counts]
        if text.startswith("SELECT count(*) AS publications FROM biblio.publications_canon_web"):
            return [{"publications": 5}]
        return None

    conn = FakeConn(extra)
    conn.rowcounts["UPDATE"] = fixed
    return conn


def _run_repair(monkeypatch, conn: FakeConn, apply: bool) -> Tuple[int, str]:
    @contextmanager
    def fake_db_conn(dsn: Any):
        yield conn

    monkeypatch.setattr(repair_mod, "db_conn", fake_db_conn)
    out = io.StringIO()
    status = repair_mod.run(dsn=None, apply=apply, out=out)
    return status, out.getvalue()


WRONG = {"internal_flagged_external": 1, "external_flagged_internal": 2,
         "unlinked_flagged_internal": 3, "publications": 4}


def test_repair_reports_by_cause_and_changes_nothing_without_apply(monkeypatch) -> None:
    conn = _repair_conn(WRONG, fixed=6)
    status, out = _run_repair(monkeypatch, conn, apply=False)
    assert status == 0
    assert "6 authorship row(s) on 4 publication(s) disagree with their person" in out
    assert re.search(r"linked to an internal person, flagged external: +1\n", out)
    assert re.search(r"linked to an external person, flagged internal: +2\n", out)
    assert re.search(r"linked to no person, flagged internal: +3\n", out)
    assert "report only: nothing changed" in out
    assert not any(t.startswith("UPDATE") or "refresh_serving_snapshots" in t for t, _ in conn.executed)
    assert conn.autocommit is False and conn.commits == 0 and conn.rollbacks == 1


def test_repair_with_apply_fixes_and_refreshes_in_one_transaction(monkeypatch) -> None:
    conn = _repair_conn(WRONG, fixed=6)
    status, out = _run_repair(monkeypatch, conn, apply=True)
    assert status == 0
    statements = [t for t, _ in conn.executed]
    assert [s.split(" ", 2)[:2] for s in statements] == [
        ["WITH", "disagreeing"], ["UPDATE", "biblio.authorships"],
        ["SELECT", "biblio.refresh_serving_snapshots()"], ["SELECT", "count(*)"],
    ]
    assert conn.autocommit is False and conn.commits == 1 and conn.rollbacks == 0
    assert "fixed 6 authorship row(s) and refreshed the serving snapshots: 5 canonical publication(s)" in out


@pytest.mark.parametrize("apply", [False, True], ids=["report", "apply"])
def test_repair_finds_nothing_and_refreshes_nothing(monkeypatch, apply: bool) -> None:
    conn = _repair_conn({"internal_flagged_external": 0, "external_flagged_internal": 0,
                         "unlinked_flagged_internal": 0, "publications": 0}, fixed=0)
    status, out = _run_repair(monkeypatch, conn, apply=apply)
    assert status == 0
    assert out == "internal flags: every authorship row agrees with its person; nothing to fix\n"
    assert len(conn.executed) == 1 and conn.commits == 0


def test_a_database_error_rolls_everything_back(monkeypatch, capsys) -> None:
    conn = _repair_conn(WRONG, fixed=6)
    conn.fail_on = "SELECT biblio.refresh_serving_snapshots()"
    status, out = _run_repair(monkeypatch, conn, apply=True)
    assert status == 1
    assert conn.commits == 0 and conn.rollbacks == 1
    assert "fixed" not in out
    assert "rolled back; no flag and no snapshot changed" in capsys.readouterr().err


def test_repair_options(monkeypatch) -> None:
    calls: List[Dict[str, Any]] = []
    monkeypatch.setattr(repair_mod, "run", lambda **kwargs: calls.append(kwargs) or 0)
    assert repair_mod.main([]) == 0
    assert repair_mod.main(["--apply", "--dsn", "postgresql://example.org/pubdex"]) == 0
    assert [c["apply"] for c in calls] == [False, True]
    assert calls[1]["dsn"] == "postgresql://example.org/pubdex"
    with pytest.raises(SystemExit) as exc:
        repair_mod.main(["--dry-run"])
    assert exc.value.code == 2
