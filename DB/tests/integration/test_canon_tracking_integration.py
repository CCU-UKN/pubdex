"""Disposable-DB results of the tracking path of the canonical list (schema change 0006).

Pins what biblio.publication_tracking_matches and biblio.publications_canon
return for synthetic records, not how the SQL is written. Ada Example, whom
the roster marks internal, has a Membership tracked always from 2021-03-01 to
2023-06-30; Bert Example, internal too, one tracked when_mentioned over the
same dates.

- While no Membership is tracked always, the tracking view is empty and the
  canonical list is the one the attribution rules and curators give.
- A publication Ada wrote inside her Membership, both dates included, enters
  the canonical list with canon_reason tracking_always; one before or after
  does not; a Membership without an end date, a year-only date in a boundary
  year and a publication without a year are review cases.
- Dates on both sides of a boundary: under the legacy date policy a review
  case; under online_first the date that demonstrably came first decides,
  and an order the dates cannot show stays a review case.
- A curator's exclusion still wins, a curator's inclusion and the attribution
  rules are reported as the stronger reason, the type policy and the
  preprint filter still apply, and an authorship of any duplicate counts.
- app.canon_date_policy: its default, its checks, its trigger, legacy without
  the row, and the psql date-policy query, with the SQL queries
  DB/CANON_POLICY.md shows.

The case tables set the date policy with a plain UPDATE of its row and roll
back.
"""
from __future__ import annotations

import os
import re
import subprocess
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any, Iterator, Optional
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Json


pytestmark = pytest.mark.integration

START, END = date(2021, 3, 1), date(2023, 6, 30)
POLICY_DOCUMENT = Path(__file__).resolve().parents[2] / "CANON_POLICY.md"

CANON_COLUMNS = [
    "pub_id", "doi", "title", "year", "venue", "source_of_truth", "dedup_candidate_count",
    "dedup_canonical_locked", "dedup_confirm_decision_id", "canon_scope_mode", "canon_scope_decision_id",
    "internal_authors", "internal_affiliations", "is_provisional",
]
REVIEW_VERDICTS = {
    "membership_window_missing", "missing_date", "year_only_boundary", "online_issue_boundary",
    "online_date_missing", "online_date_malformed", "online_date_conflicting", "online_print_order_unknown",
    "online_date_too_coarse", "print_date_too_coarse",
}


def _dsn() -> str:
    dsn = os.getenv("PEOPLE_PUBS_INTEGRATION_DSN") or os.getenv("PEOPLE_DB_TEST_DSN")
    if not dsn:
        pytest.skip("set PEOPLE_PUBS_INTEGRATION_DSN to run disposable-DB integration tests")
    return dsn


class World:
    """Ada, Bert and their Memberships, in an open transaction that is rolled back."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn
        self.ada = self.person("Ada Example")
        self.bert = self.person("Bert Example")
        self.membership(self.ada, START, END, "always")
        self.membership(self.bert, START, END, "when_mentioned")

    def person(self, name: str, kind: str = "internal") -> int:
        return int(self.conn.execute(
            "INSERT INTO app.people (person_kind, display_name) VALUES (%s, %s) RETURNING person_id",
            (kind, name)).fetchone()["person_id"])

    def membership(self, person: int, start: Optional[date], end: Optional[date], policy: str) -> int:
        return int(self.conn.execute(
            """
            INSERT INTO app.employments (person_id, org_name, start_date, end_date, tracking_policy, source)
            VALUES (%s, 'Example University', %s, %s, %s, 'roster') RETURNING employment_id
            """, (person, start, end, policy)).fetchone()["employment_id"])

    def publication(self, raw_json: dict[str, Any], *, year: Optional[int], title: Optional[str] = None,
                    preprint: bool = False, author: Optional[int] = None) -> int:
        slug = uuid4().hex[:12]
        pub_id = int(self.conn.execute(
            """
            INSERT INTO biblio.publications (doi, title, year, source_of_truth, raw_json, is_preprint)
            VALUES (%s, %s, %s, 'crossref', %s, %s) RETURNING pub_id
            """,
            (f"10.5555/tracking-{slug}", title or f"canon tracking integration {slug}", year, Json(raw_json),
             preprint),
        ).fetchone()["pub_id"])
        self.author(pub_id, self.ada if author is None else author)
        return pub_id

    def author(self, pub_id: int, person: int, *, internal: bool = True) -> None:
        position = int(self.conn.execute(
            "SELECT count(*) + 1 AS n FROM biblio.authorships WHERE pub_id = %s", (pub_id,)).fetchone()["n"])
        self.conn.execute(
            """
            INSERT INTO biblio.authorships (pub_id, person_id, author_position, author_name, is_internal_at_ingest)
            VALUES (%s, %s, %s, 'Synthetic Author', %s)
            """, (pub_id, person, position, internal))

    def verdicts(self, pub_id: int) -> dict[int, str]:
        return {r["person_id"]: r["window_verdict"] for r in self.conn.execute(
            "SELECT person_id, window_verdict FROM biblio.publication_tracking_matches WHERE pub_id = %s",
            (pub_id,)).fetchall()}

    def match(self, pub_id: int) -> dict:
        [row] = self.conn.execute(
            "SELECT * FROM biblio.publication_tracking_matches WHERE pub_id = %s AND person_id = %s",
            (pub_id, self.ada)).fetchall()
        return row

    def canon(self, pub_id: int) -> Optional[dict]:
        rows = self.conn.execute(
            "SELECT canon_reason, canon_review_reasons FROM biblio.publications_canon WHERE pub_id = %s",
            (pub_id,)).fetchall()
        assert len(rows) <= 1
        return rows[0] if rows else None

    def date_policy(self, mode: str) -> None:
        cur = self.conn.execute("UPDATE app.canon_date_policy SET mode = %s, note = %s WHERE singleton",
                                (mode, "Integration test, a date policy for one case"))
        assert cur.rowcount == 1

    def attribute(self, pub_id: int) -> None:
        self.conn.execute("UPDATE biblio.publications SET institution_attributed = TRUE WHERE pub_id = %s",
                          (pub_id,))

    def decide(self, pub_id: int, mode: str) -> None:
        doi = self.conn.execute("SELECT doi FROM biblio.publications WHERE pub_id = %s",
                                (pub_id,)).fetchone()["doi"]
        self.conn.execute(
            """
            INSERT INTO biblio.canon_scope_decisions
              (scope_type, mode, subject_doi, subject_doi_key, note, created_by, active)
            VALUES ('global', %s, %s, lower(%s), 'tracking integration test', 'pytest', true)
            """, (mode, doi, doi))


@contextmanager
def _world() -> Iterator[World]:
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        conn.execute("SELECT 1")
        try:
            yield World(conn)
        finally:
            conn.rollback()


def _cr(**fields: Any) -> dict:
    """A Crossref payload with these date fields, each one date-parts entry or a list of them."""
    return {"crossref": {name.replace("_", "-"): {"date-parts": value if isinstance(value[0], list) else [value]}
                         for name, value in fields.items()}}


# --- nothing changes while no Membership is tracked always ------------------------

def test_without_an_always_membership_nothing_changes() -> None:
    with _world() as w:
        inside = w.publication(_cr(issued=[2022, 5, 10]), year=2022)
        attributed = w.publication(_cr(issued=[2022, 5, 10]), year=2022, author=w.bert)
        w.attribute(attributed)
        assert w.canon(inside)["canon_reason"] == "tracking_always", "the fixture admits on the tracking path"
        w.conn.execute("UPDATE app.employments SET tracking_policy = 'when_mentioned' WHERE tracking_policy = 'always'")
        assert w.conn.execute("SELECT count(*) AS n FROM biblio.publication_tracking_matches").fetchone()["n"] == 0
        assert w.canon(inside) is None
        assert w.canon(attributed) == {"canon_reason": "attribution_signal", "canon_review_reasons": None}
        # The canonical list is the one of the curators and the attribution rules alone.
        rows = w.conn.execute(
            """
            SELECT
              (SELECT array_agg(pub_id ORDER BY pub_id) FROM biblio.publications_canon) AS canon,
              (SELECT array_agg(pc.pub_id ORDER BY pc.pub_id)
               FROM biblio.publications_clean pc
               JOIN biblio.publications p ON p.pub_id = pc.pub_id
               LEFT JOIN biblio.canon_scope_matches sm
                 ON sm.pub_id = pc.pub_id AND sm.scope_type = 'global' AND sm.scope_person_id IS NULL
               WHERE p.is_preprint IS NOT TRUE AND COALESCE(sm.mode, '') <> 'exclude'
                 AND (sm.mode = 'include' OR EXISTS (
                   SELECT 1 FROM biblio.publication_dedup_memberships pm
                   JOIN biblio.publications a ON a.pub_id = pm.pub_id
                   WHERE pm.canonical_pub_id = pc.pub_id AND a.institution_attributed IS TRUE))) AS rules,
              (SELECT count(*) FROM biblio.publications_canon
               WHERE canon_reason = 'tracking_always' OR canon_review_reasons IS NOT NULL) AS tracked
            """).fetchone()
        assert rows["canon"] == rows["rules"] and rows["tracked"] == 0


# --- one Membership, one date ------------------------------------------------------

# (stored year, raw_json, verdict, admitted)
WINDOW_CASES = {
    "day-inside": (2022, _cr(issued=[2022, 5, 10]), "in_window", True),
    "first-day": (2021, _cr(issued=[2021, 3, 1]), "in_window", True),
    "last-day": (2023, _cr(issued=[2023, 6, 30]), "in_window", True),
    "the-day-before": (2021, _cr(issued=[2021, 2, 28]), "outside_window", False),
    "the-day-after": (2023, _cr(issued=[2023, 7, 1]), "outside_window", False),
    "years-before": (2020, _cr(issued=[2020, 12, 31]), "outside_window", False),
    "month-inside": (2023, _cr(issued=[2023, 6]), "in_window", True),
    "month-before": (2021, _cr(issued=[2021, 2]), "outside_window", False),
    "year-inside": (2022, {}, "in_window", True),
    "year-before": (2020, {}, "outside_window", False),
    "year-of-the-start-date": (2021, {}, "year_only_boundary", False),
    "year-of-the-end-date": (2023, _cr(issued=[2023]), "year_only_boundary", False),
    "no-year": (None, _cr(issued=[2022, 5, 10]), "missing_date", False),
    "year-0": (0, {}, "missing_date", False),
    "dates-on-both-sides": (2023, _cr(issued=[2023, 6, 15], published_online=[2023, 6, 15],
                                      published_print=[2023, 9]), "online_issue_boundary", False),
}


@pytest.mark.parametrize("case", sorted(WINDOW_CASES))
def test_one_membership_tracked_always(case: str) -> None:
    year, raw_json, verdict, admitted = WINDOW_CASES[case]
    with _world() as w:
        pub_id = w.publication(raw_json, year=year)
        assert w.verdicts(pub_id) == {w.ada: verdict}
        if admitted:
            assert w.canon(pub_id) == {"canon_reason": "tracking_always", "canon_review_reasons": None}
        else:
            assert w.canon(pub_id) is None
            w.attribute(pub_id)
            reasons = [verdict] if verdict in REVIEW_VERDICTS else None
            assert w.canon(pub_id) == {"canon_reason": "attribution_signal", "canon_review_reasons": reasons}


def test_precision_is_what_the_sources_state() -> None:
    with _world() as w:
        day = w.publication(_cr(issued=[2022, 5, 10]), year=2022)
        month = w.publication(_cr(issued=[2022, 5]), year=2022)
        year = w.publication({}, year=2022)
        got = {pub: (w.match(pub)["pub_date"], w.match(pub)["pub_date_precision"]) for pub in (day, month, year)}
        assert got == {day: (date(2022, 5, 10), "day"), month: (date(2022, 5, 1), "month"),
                       year: (date(2022, 1, 1), "year")}


def test_a_membership_without_an_end_or_a_start_decides_nothing() -> None:
    with _world() as w:
        open_ended = w.person("Carla Example")
        w.membership(open_ended, date(2021, 3, 1), None, "always")
        no_start = w.person("Dara Example")
        w.membership(no_start, None, date(2023, 6, 30), "always")
        pub_id = w.publication(_cr(issued=[2022, 5, 10]), year=2022, author=open_ended)
        w.author(pub_id, no_start)
        assert w.verdicts(pub_id) == {open_ended: "membership_window_missing", no_start: "membership_window_missing"}
        assert w.canon(pub_id) is None


def test_each_always_membership_decides_on_its_own() -> None:
    with _world() as w:
        w.membership(w.ada, date(2024, 1, 1), date(2024, 12, 31), "always")
        pub_id = w.publication(_cr(issued=[2024, 5, 10]), year=2024)
        assert sorted(r["window_verdict"] for r in w.conn.execute(
            "SELECT window_verdict FROM biblio.publication_tracking_matches WHERE pub_id = %s",
            (pub_id,)).fetchall()) == ["in_window", "outside_window"]
        assert w.canon(pub_id)["canon_reason"] == "tracking_always"


def test_only_internal_authors_of_always_memberships_count() -> None:
    with _world() as w:
        by_bert = w.publication(_cr(issued=[2022, 5, 10]), year=2022, author=w.bert)
        external = w.person("Erin Example", kind="external")
        w.membership(external, START, END, "always")
        by_external = w.publication(_cr(issued=[2022, 5, 10]), year=2022, author=external)
        w.conn.execute("UPDATE biblio.authorships SET is_internal_at_ingest = FALSE WHERE pub_id = %s",
                       (by_external,))
        unflagged = w.publication(_cr(issued=[2022, 5, 10]), year=2022)
        w.conn.execute("UPDATE biblio.authorships SET is_internal_at_ingest = FALSE WHERE pub_id = %s",
                       (unflagged,))
        for pub_id in (by_bert, by_external, unflagged):
            assert w.verdicts(pub_id) == {} and w.canon(pub_id) is None


# --- the date policy: dates on both sides of a boundary -----------------------------

# (raw_json, online_print_order, verdict under online_first, admitted under online_first)
SPLIT_CASES = {
    "online-inside-print-after": (
        _cr(issued=[2023, 5, 10], published_online=[2023, 5, 10], published_print=[2023, 8, 1]),
        "online_first", "online_date_inside", True),
    "print-before-online-inside": (
        _cr(issued=[2021, 1, 15], published_print=[2021, 1, 15], published_online=[2021, 4, 2]),
        "print_first", "print_date_before", False),
    "print-inside-online-after": (
        _cr(issued=[2023, 6, 20], published_print=[2023, 6, 20], published_online=[2023, 7, 5]),
        "print_first", "print_date_inside", True),
    "online-before-print-inside": (
        _cr(issued=[2021, 2, 20], published_online=[2021, 2, 20], published_print=[2021, 3, 15]),
        "online_first", "online_date_before", False),
    "online-after": (
        _cr(issued=[2023], published_online=[2023, 7, 5], published_print=[2023, 9, 1]),
        "online_first", "online_date_after", False),
    "print-after": (
        _cr(issued=[2023], published_print=[2023, 7, 5], published_online=[2023, 8, 1]),
        "print_first", "print_date_after", False),
    "online-year-straddles-the-end": (
        _cr(issued=[2023], published_online=[2023], published_print=[2024, 2]),
        "online_first", "online_date_too_coarse", False),
    # OpenAlex gives the month, so the Publication date is not year-only.
    "print-year-straddles-the-start": (
        _cr(issued=[2021], published_print=[2021], published_online=[2022, 3, 1])
        | {"openalex": {"publication_date": "2022-03-01"}},
        "print_first", "print_date_too_coarse", False),
    "no-print-date": (
        _cr(issued=[2023, 6, 20], published_online=[2023, 7, 2]),
        "unknown", "online_print_order_unknown", False),
    "overlapping-dates": (
        _cr(published_online=[2023, 6], published_print=[2023, 6, 15]) | {"openalex": {"publication_date": "2023-07-10"}},
        "unknown", "online_print_order_unknown", False),
    "an-earlier-issued-date-contradicts-the-order": (
        _cr(issued=[2021, 1, 1], published_online=[2023, 5, 10], published_print=[2023, 8, 1]),
        "contradicted", "online_print_order_unknown", False),
    "no-online-date": (
        _cr(issued=[2023, 6, 20], published_print=[2023, 7, 10]),
        "unknown", "online_date_missing", False),
    "impossible-online-date": (
        _cr(issued=[2023, 6, 20], published_online=[2023, 2, 30], published_print=[2023, 7, 10]),
        "unknown", "online_date_malformed", False),
    "two-online-dates": (
        _cr(issued=[2023, 6, 20], published_online=[[2023, 6, 1], [2023, 6, 2]], published_print=[2023, 7, 10]),
        "unknown", "online_date_conflicting", False),
}


def _year(raw_json: dict) -> int:
    return int(raw_json["crossref"].get("issued", raw_json["crossref"].get("published-online"))["date-parts"][0][0])


@pytest.mark.parametrize("case", sorted(SPLIT_CASES))
def test_dates_on_both_sides_under_each_date_policy(case: str) -> None:
    raw_json, order, verdict, admitted = SPLIT_CASES[case]
    with _world() as w:
        pub_id = w.publication(raw_json, year=_year(raw_json))
        legacy = w.match(pub_id)
        assert (legacy["date_policy"], legacy["window_verdict"]) == ("legacy", "online_issue_boundary")
        # The online rule's verdict shows under legacy too, before anyone switches.
        assert (legacy["online_print_order"], legacy["online_rule_verdict"]) == (order, verdict)
        assert w.canon(pub_id) is None, "legacy admits no row whose dates fall on both sides"

        w.date_policy("online_first")
        decided = w.match(pub_id)
        assert (decided["date_policy"], decided["window_verdict"]) == ("online_first", verdict)
        if admitted:
            assert w.canon(pub_id) == {"canon_reason": "tracking_always", "canon_review_reasons": None}
        else:
            assert w.canon(pub_id) is None
            w.attribute(pub_id)
            reasons = [verdict] if verdict in REVIEW_VERDICTS else None
            assert w.canon(pub_id) == {"canon_reason": "attribution_signal", "canon_review_reasons": reasons}


def test_online_first_decides_only_rows_the_dates_could_not() -> None:
    with _world() as w:
        w.date_policy("online_first")
        expected = {
            w.publication(_cr(issued=[2022, 5, 10], published_online=[2022, 5, 10]), year=2022): "in_window",
            w.publication(_cr(issued=[2024, 5, 1], published_online=[2024, 5, 1]), year=2024): "outside_window",
            w.publication({}, year=2021): "year_only_boundary",
            w.publication({}, year=None): "missing_date",
        }
        for pub_id, verdict in expected.items():
            row = w.match(pub_id)
            assert (row["window_verdict"], row["online_rule_verdict"]) == (verdict, None)


def test_the_online_and_print_dates_of_a_row() -> None:
    with _world() as w:
        pub_id = w.publication(_cr(issued=[2023, 5, 10], published_online=[2023, 5, 10],
                                   published_print=[2023, 8]), year=2023)
        row = w.match(pub_id)
        assert (row["online_date_start"], row["online_date_end"], row["online_date_precision"],
                row["online_date_source"], row["online_date_status"]) == (
            date(2023, 5, 10), date(2023, 5, 10), "day", "crossref.published-online", "ok")
        assert (row["print_date_start"], row["print_date_end"], row["print_date_precision"],
                row["print_date_source"], row["print_date_status"]) == (
            date(2023, 8, 1), date(2023, 8, 31), "month", "crossref.published-print", "ok")
        assert (row["employment_id"] is not None, row["start_date"], row["end_date"], row["publication_year"]) == (
            True, START, END, 2023)


# --- what else decides ----------------------------------------------------------------

def test_a_curators_exclusion_wins_and_inclusion_and_attribution_are_stronger_reasons() -> None:
    with _world() as w:
        excluded = w.publication(_cr(issued=[2022, 5, 10]), year=2022)
        included = w.publication(_cr(issued=[2022, 5, 10]), year=2022)
        attributed = w.publication(_cr(issued=[2022, 5, 10]), year=2022)
        w.decide(excluded, "exclude")
        w.decide(included, "include")
        w.attribute(attributed)
        assert w.verdicts(excluded) == {w.ada: "in_window"}
        assert w.canon(excluded) is None
        assert w.canon(included)["canon_reason"] == "curator_include"
        assert w.canon(attributed)["canon_reason"] == "attribution_signal"


def test_the_type_policy_and_the_preprint_filter_still_apply() -> None:
    with _world() as w:
        data_set = w.publication({"orcid": {"type": "data-set"}}, year=2022)
        crossref_data_set = w.publication({"crossref": {"type": "dataset", "issued": {"date-parts": [[2022, 5]]}}},
                                          year=2022)
        preprint = w.publication(_cr(issued=[2022, 5, 10]), year=2022, preprint=True)
        assert w.verdicts(data_set) == {} and w.verdicts(crossref_data_set) == {}
        assert w.verdicts(preprint) == {w.ada: "in_window"}
        for pub_id in (data_set, crossref_data_set, preprint):
            assert w.canon(pub_id) is None
        w.conn.execute("UPDATE app.canon_type_policy SET mode = 'deny', types = '{}', note = %s",
                       ("Integration test, every type",))
        assert w.canon(data_set)["canon_reason"] == "tracking_always"


def test_an_authorship_of_a_duplicate_counts_for_the_canonical_publication() -> None:
    with _world() as w:
        title = f"Canon tracking duplicate {uuid4().hex[:8]}"
        first = w.publication(_cr(issued=[2022, 5, 10]), year=2022, title=title, author=w.bert)
        second = w.publication(_cr(issued=[2022, 5, 10]), year=2022, title=title, author=w.bert)
        members = {r["pub_id"]: r["canonical_pub_id"] for r in w.conn.execute(
            "SELECT pub_id, canonical_pub_id FROM biblio.publication_dedup_memberships WHERE pub_id = ANY(%s)",
            ([first, second],)).fetchall()}
        canonical = members[first]
        assert members[second] == canonical and canonical in (first, second)
        other = second if canonical == first else first
        w.author(other, w.ada)
        assert w.verdicts(canonical) == {w.ada: "in_window"} and w.verdicts(other) == {}
        assert w.canon(canonical)["canon_reason"] == "tracking_always"


# --- the policy table and the views' columns --------------------------------------------

def test_the_seed_is_legacy_with_a_note() -> None:
    with _world() as w:
        row = w.conn.execute("SELECT mode, note FROM app.canon_date_policy").fetchall()
        assert len(row) == 1 and row[0]["mode"] == "legacy" and row[0]["note"].startswith("default: ")


@pytest.mark.parametrize(
    "statement, params, error",
    [
        ("INSERT INTO app.canon_date_policy (singleton, mode) VALUES (FALSE, 'legacy')", None,
         psycopg.errors.CheckViolation),
        ("INSERT INTO app.canon_date_policy (mode) VALUES ('legacy')", None, psycopg.errors.UniqueViolation),
        ("UPDATE app.canon_date_policy SET mode = 'print_first'", None, psycopg.errors.CheckViolation),
        ("UPDATE app.canon_date_policy SET mode = 'online_first', note = NULL", None, psycopg.errors.CheckViolation),
        ("UPDATE app.canon_date_policy SET mode = 'online_first', note = %s", ("   ",), psycopg.errors.CheckViolation),
        ("UPDATE app.canon_date_policy SET mode = 'online_first', note = %s", ("decided by <who>",),
         psycopg.errors.CheckViolation),
        ("UPDATE app.canon_date_policy SET mode = 'online_first', note = %s", ("TODO",),
         psycopg.errors.CheckViolation),
        ("UPDATE app.canon_date_policy SET mode = NULL", None, psycopg.errors.NotNullViolation),
    ],
    ids=["second-row", "duplicate-row", "unknown-mode", "online-first-without-note", "blank-note",
         "placeholder-note", "todo-note", "null-mode"],
)
def test_the_table_refuses(statement: str, params: Optional[tuple], error: type) -> None:
    with _world() as w:
        with pytest.raises(error):
            w.conn.execute(statement, params)


def test_legacy_needs_no_note_and_updating_the_row_stamps_it() -> None:
    with _world() as w:
        w.conn.execute("UPDATE app.canon_date_policy SET mode = 'legacy', note = NULL, "
                       "updated_at = '2000-01-01T00:00:00Z'")
        assert w.conn.execute("SELECT updated_at = now() AS stamped FROM app.canon_date_policy").fetchone()["stamped"]


def test_without_the_row_legacy_applies() -> None:
    with _world() as w:
        pub_id = w.publication(_cr(issued=[2023, 5, 10], published_online=[2023, 5, 10],
                                   published_print=[2023, 8, 1]), year=2023)
        w.conn.execute("DELETE FROM app.canon_date_policy")
        row = w.match(pub_id)
        assert (row["date_policy"], row["window_verdict"]) == ("legacy", "online_issue_boundary")


def test_canon_keeps_its_columns_and_appends_two_and_the_snapshot_keeps_its_own() -> None:
    def columns(conn: psycopg.Connection, relation: str) -> list[str]:
        return [r["attname"] for r in conn.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped "
            "ORDER BY attnum", (relation,)).fetchall()]

    with _world() as w:
        assert columns(w.conn, "biblio.publications_canon") == CANON_COLUMNS + ["canon_reason",
                                                                                 "canon_review_reasons"]
        assert columns(w.conn, "biblio.publications_canon_web") == CANON_COLUMNS + ["snapshot_refreshed_at"]


def test_the_roles_read_the_policy_and_the_matches_and_only_the_ingestion_role_sets_it() -> None:
    with _world() as w:
        pub_id = w.publication(_cr(issued=[2022, 5, 10]), year=2022)
        for role in ("app_readonly", "app_writer"):
            w.conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
            assert w.conn.execute("SELECT mode FROM app.canon_date_policy").fetchone()["mode"] == "legacy"
            assert w.verdicts(pub_id) == {w.ada: "in_window"}
            assert w.canon(pub_id)["canon_reason"] == "tracking_always"
            w.conn.execute("RESET ROLE")
        w.conn.execute("SET ROLE app_writer")
        w.date_policy("online_first")
        w.conn.execute("RESET ROLE")
        w.conn.execute("SET ROLE app_readonly")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            w.date_policy("legacy")


# --- updating the policy --------------------------------------------------------------------

def test_the_ingestion_role_updates_the_policy_then_refreshes_the_snapshots() -> None:
    with _world() as w:
        pub_id = w.publication(_cr(issued=[2023, 5, 10], published_online=[2023, 5, 10],
                                   published_print=[2023, 8, 1]), year=2023)
        w.conn.execute("SET ROLE app_writer")
        w.date_policy("legacy")
        w.conn.execute("SELECT biblio.refresh_serving_snapshots()")
        in_snapshot = "SELECT count(*) AS n FROM biblio.publications_canon_web WHERE pub_id = %s"
        assert w.conn.execute(in_snapshot, (pub_id,)).fetchone()["n"] == 0
        w.date_policy("online_first")
        assert w.conn.execute(in_snapshot, (pub_id,)).fetchone()["n"] == 0, "the snapshot waits for a refresh"
        w.conn.execute("SELECT biblio.refresh_serving_snapshots()")
        assert w.conn.execute(in_snapshot, (pub_id,)).fetchone()["n"] == 1


@contextmanager
def _committed_fixture() -> Iterator[int]:
    """A publication Ada wrote with an Online date inside her Membership and a Print date after it, committed;
    the date policy and the snapshots restored afterwards."""
    with psycopg.connect(_dsn(), row_factory=dict_row, autocommit=True) as conn:
        original = conn.execute("SELECT mode, note FROM app.canon_date_policy").fetchone()
        people: list[int] = []
        try:
            with conn.transaction():
                w = World(conn)
                people += [w.ada, w.bert]
                pub_id = w.publication(_cr(issued=[2023, 5, 10], published_online=[2023, 5, 10],
                                           published_print=[2023, 8, 1]), year=2023)
                conn.execute("SELECT biblio.refresh_serving_snapshots()")
            yield pub_id
        finally:
            with conn.transaction():
                conn.execute("DELETE FROM biblio.publications WHERE pub_id IN "
                             "(SELECT pub_id FROM biblio.authorships WHERE person_id = ANY(%s))", (people,))
                conn.execute("DELETE FROM app.people WHERE person_id = ANY(%s)", (people,))
                conn.execute("UPDATE app.canon_date_policy SET mode = %s, note = %s",
                             (original["mode"], original["note"]))
                conn.execute("SELECT biblio.refresh_serving_snapshots()")


def test_the_psql_date_policy_query() -> None:
    query = Path(__file__).resolve().parents[2] / "queries" / "set_canon_date_policy.sql"

    def run(*variables: str) -> subprocess.CompletedProcess:
        # The DSN stays off the command line; -X ignores personal psql settings.
        env = os.environ.copy()
        settings = psycopg.conninfo.conninfo_to_dict(_dsn())
        # libpq reads each keyword from PG plus the keyword in capitals, dbname from PGDATABASE.
        for key in ("dbname", "host", "hostaddr", "port", "user", "password", "sslmode"):
            if key in settings:
                env["PGDATABASE" if key == "dbname" else "PG" + key.upper()] = settings[key]
        return subprocess.run(["psql", "-X", "-q", *variables, "-f", str(query)], env=env,
                              capture_output=True, text=True, timeout=30)

    with _committed_fixture(), psycopg.connect(_dsn(), row_factory=dict_row, autocommit=True) as conn:
        before = conn.execute("SELECT * FROM app.canon_date_policy").fetchall()
        result = run("-v", "note=Integration test, missing mode")
        assert result.returncode != 0 and "pass -v mode=" in result.stdout
        assert conn.execute("SELECT * FROM app.canon_date_policy").fetchall() == before
        result = run("-v", "mode=online_first", "-v", "note=decided by <who>")
        assert result.returncode != 0 and "canon_date_policy_note_chk" in result.stderr
        assert conn.execute("SELECT * FROM app.canon_date_policy").fetchall() == before
        result = run("-v", "mode=online_first", "-v", "note=Integration test, online first")
        assert result.returncode == 0, result.stderr
        [row] = conn.execute("SELECT mode, note, updated_at::text AS stamp FROM app.canon_date_policy").fetchall()
        assert (row["mode"], row["note"]) == ("online_first", "Integration test, online first")
        assert result.stdout.splitlines() == [
            f"CANON_DATE_POLICY result=success mode=online_first updated_at={row['stamp']}"]
        # Both missing-variable guards and the exactly-one-row guard leave nothing changed.
        before = conn.execute("SELECT * FROM app.canon_date_policy").fetchall()
        result = run("-v", "mode=legacy")
        assert result.returncode != 0 and "pass -v note=" in result.stdout
        assert conn.execute("SELECT * FROM app.canon_date_policy").fetchall() == before
        conn.execute("DELETE FROM app.canon_date_policy")
        try:
            result = run("-v", "mode=legacy", "-v", "note=Integration test, missing row")
            assert result.returncode != 0 and "expected exactly one policy row" in result.stdout
            assert conn.execute("SELECT * FROM app.canon_date_policy").fetchall() == []
        finally:
            conn.execute("INSERT INTO app.canon_date_policy (mode, note) VALUES (%s, %s)",
                         (before[0]["mode"], before[0]["note"]))


# --- the document ----------------------------------------------------------------------

def _document_section() -> str:
    text = POLICY_DOCUMENT.read_text(encoding="utf-8")
    return text.split("\n## Publication dates and the date policy\n", 1)[1].split("\n## ", 1)[0]


def test_the_queries_of_the_policy_document_run() -> None:
    policy, matches, reviews = re.findall(r"```sql\n(.*?)```", _document_section(), re.S)
    with _world() as w:
        pub_id = w.publication(_cr(issued=[2023, 5, 10], published_online=[2023, 5, 10],
                                   published_print=[2023, 8, 1]), year=2023)
        w.attribute(pub_id)
        assert w.conn.execute(policy).fetchone()["mode"] == "legacy"
        rows = [r for r in w.conn.execute(matches).fetchall() if r["pub_id"] == pub_id]
        assert [(r["window_verdict"], r["online_rule_verdict"]) for r in rows] == [
            ("online_issue_boundary", "online_date_inside")]
        rows = [r for r in w.conn.execute(reviews).fetchall() if r["pub_id"] == pub_id]
        assert [(r["canon_reason"], r["canon_review_reasons"]) for r in rows] == [
            ("attribution_signal", ["online_issue_boundary"])]
