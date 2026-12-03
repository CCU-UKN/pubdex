"""Disposable-DB results of the date readers of schema change 0005.

Pins what the readers return for synthetic payloads, not how the SQL is
written:

- biblio.date_parts_status: which [year], [year, month] and [year, month,
  day] entries are real dates, and what an ok entry states;
- the Crossref and YYYY-MM-DD readers: an interval at the precision the
  source states, with the status ok, missing, malformed or conflicting;
- the Publication date of biblio.publications_with_pub_date: the stored year
  with the month and the day of the first source that states them in a real
  date, its precision, and no date without a year of 1-9999;
- the Online date (Crossref published-online) and the Print date (Crossref
  published-print), and every date the payloads state;
- no reader raises an error on a stored value, also when PostgreSQL folds a
  literal argument while it plans the query.

Every test inserts its own uniquely titled rows inside a transaction and rolls
back.
"""
from __future__ import annotations

import os
from datetime import date
from typing import Any, Optional
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Json, Jsonb


pytestmark = pytest.mark.integration

WITH_PUB_DATE_COLUMNS = [
    ("pub_id", "bigint"), ("doi", "text"), ("title", "text"), ("year", "integer"), ("venue", "text"),
    ("source_of_truth", "text"), ("dedup_candidate_count", "bigint"), ("dedup_canonical_locked", "boolean"),
    ("dedup_confirm_decision_id", "bigint"), ("internal_authors", "text"), ("internal_affiliations", "text"),
    ("pub_date", "date"), ("pub_month", "integer"), ("pub_day", "integer"), ("pub_date_precision", "text"),
]


def _dsn() -> str:
    dsn = os.getenv("PEOPLE_PUBS_INTEGRATION_DSN") or os.getenv("PEOPLE_DB_TEST_DSN")
    if not dsn:
        pytest.skip("set PEOPLE_PUBS_INTEGRATION_DSN to run disposable-DB integration tests")
    return dsn


def _one(sql: str, params: tuple = ()) -> dict:
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        try:
            return conn.execute(sql, params).fetchone()
        finally:
            conn.rollback()


def _jsonb(value: Any) -> Optional[Jsonb]:
    """A JSON value as a jsonb parameter; None is SQL NULL, as an absent field."""
    return None if value is None else Jsonb(value)


# --- the parser ---------------------------------------------------------------

ENTRY_SQL = """
SELECT biblio.date_parts_status(%(p)s::jsonb) AS status, biblio.date_parts_precision(%(p)s::jsonb) AS precision,
       biblio.date_parts_start(%(p)s::jsonb) AS start, biblio.date_parts_end(%(p)s::jsonb) AS "end",
       biblio.date_parts_month(%(p)s::jsonb) AS month, biblio.date_parts_day(%(p)s::jsonb) AS day
"""

OK_ENTRIES = {
    "year-999": ([999], "year", date(999, 1, 1), date(999, 12, 31), None, None),
    "year-as-four-digit-string": (["0999", 1, 1], "day", date(999, 1, 1), date(999, 1, 1), 1, 1),
    "year": ([2024], "year", date(2024, 1, 1), date(2024, 12, 31), None, None),
    "month-of-a-leap-year": ([2024, 2], "month", date(2024, 2, 1), date(2024, 2, 29), 2, None),
    "leap-day": ([2024, 2, 29], "day", date(2024, 2, 29), date(2024, 2, 29), 2, 29),
    "strings": (["2023", "07", "04"], "day", date(2023, 7, 4), date(2023, 7, 4), 7, 4),
    "year-9999": ([9999, 12, 31], "day", date(9999, 12, 31), date(9999, 12, 31), 12, 31),
}


@pytest.mark.parametrize("case", sorted(OK_ENTRIES))
def test_a_real_date_and_what_it_states(case: str) -> None:
    parts, precision, start, end, month, day = OK_ENTRIES[case]
    row = _one(ENTRY_SQL, {"p": Jsonb(parts)})
    assert row == {"status": "ok", "precision": precision, "start": start, "end": end, "month": month, "day": day}


MALFORMED_ENTRIES = {
    "year-0": [0],
    "year-0000": ["0000", 5, 1],
    "year-10000": [10000],
    "negative-year": [-1],
    "month-13": [2024, 13],
    "month-0": [2024, 0, 1],
    "day-0": [2024, 5, 0],
    "day-32": [2024, 5, 32],
    "february-30": [2024, 2, 30],
    "february-29-of-a-common-year": [2023, 2, 29],
    "month-without-a-year": [None, 5],
    "decimal-month": [2024, 5.0],
    "signed-year": ["+2024"],
    "text-year": ["2024a"],
    "year-beyond-integer-range": [99999999999],
    "month-beyond-integer-range": [2024, "99999999999"],
    "other-script-digits": ["٢٠٢٤"],
    "four-parts": [2024, 5, 1, 0],
    "empty-array": [],
    "a-number": 2024,
    "a-string": "2024-05-01",
    "an-object": {"year": 2024},
    "json-null": None,
}


@pytest.mark.parametrize("case", sorted(MALFORMED_ENTRIES))
def test_anything_else_is_malformed_and_states_nothing(case: str) -> None:
    # None is JSON null here, an entry that is not an array.
    row = _one(ENTRY_SQL, {"p": Jsonb(MALFORMED_ENTRIES[case])})
    assert row == {"status": "malformed", "precision": None, "start": None, "end": None, "month": None, "day": None}


def test_sql_null_is_no_date() -> None:
    assert _one("SELECT biblio.date_parts_status(NULL) AS s, biblio.date_parts_start(NULL) AS d") == {
        "s": "malformed", "d": None}


@pytest.mark.parametrize("literal", ["[99999999999]", "[2024, \"99999999999\"]", "[2023, 2, 30]", "[0]",
                                     "\"2024\"", "{}"])
def test_a_literal_argument_does_not_raise_while_the_query_is_planned(literal: str) -> None:
    # A literal is a constant the planner may evaluate before the query runs.
    quoted = literal.replace("'", "''")
    row = _one(f"SELECT biblio.date_parts_status('{quoted}'::jsonb) AS s, "
               f"biblio.date_parts_end('{quoted}'::jsonb) AS e, "
               f"biblio.publication_pub_date(2024, jsonb_build_object('crossref', jsonb_build_object("
               f"'issued', jsonb_build_object('date-parts', jsonb_build_array('{quoted}'::jsonb))))) AS d")
    assert row == {"s": "malformed", "e": None, "d": date(2024, 1, 1)}


# --- intervals -----------------------------------------------------------------

_JSON_NULL = object()

# (Crossref date object, (start, end, precision, status)); None is an absent field
CROSSREF_INTERVALS = {
    "absent": (None, (None, None, None, "missing")),
    "json-null": (_JSON_NULL, (None, None, None, "missing")),
    "no-date-parts": ({}, (None, None, None, "malformed")),
    "date-parts-not-an-array": ({"date-parts": "2024-05-01"}, (None, None, None, "malformed")),
    "no-entry": ({"date-parts": []}, (None, None, None, "malformed")),
    "null-entry": ({"date-parts": [[None]]}, (None, None, None, "malformed")),
    "year": ({"date-parts": [[2021]]}, (date(2021, 1, 1), date(2021, 12, 31), "year", "ok")),
    "month": ({"date-parts": [[2021, 2]]}, (date(2021, 2, 1), date(2021, 2, 28), "month", "ok")),
    "day": ({"date-parts": [[2021, 2, 3]]}, (date(2021, 2, 3), date(2021, 2, 3), "day", "ok")),
    "repeated-entry": ({"date-parts": [[2021, 3, 1], [2021, 3, 1]]},
                       (date(2021, 3, 1), date(2021, 3, 1), "day", "ok")),
    "two-dates": ({"date-parts": [[2021, 3], [2021, 4]]}, (None, None, None, "conflicting")),
    "a-month-and-a-day-of-it": ({"date-parts": [[2021, 3], [2021, 3, 1]]}, (None, None, None, "conflicting")),
    "one-bad-entry": ({"date-parts": [[2021, 3, 1], [2021, 13]]}, (None, None, None, "malformed")),
}


@pytest.mark.parametrize("case", sorted(CROSSREF_INTERVALS))
def test_crossref_date_interval(case: str) -> None:
    field, expected = CROSSREF_INTERVALS[case]
    param = Jsonb(None) if field is _JSON_NULL else _jsonb(field)
    row = _one("SELECT * FROM biblio.crossref_date_interval(%s::jsonb)", (param,))
    assert (row["interval_start"], row["interval_end"], row["interval_precision"], row["interval_status"]) == expected


# (JSON value, (start, end, precision, status))
ISO_INTERVALS = {
    "absent": (None, (None, None, None, "missing")),
    "day": ("2024-11-23", (date(2024, 11, 23), date(2024, 11, 23), "day", "ok")),
    "impossible-day": ("2023-02-30", (None, None, None, "malformed")),
    "year-0000": ("0000-05-01", (None, None, None, "malformed")),
    "month-only": ("2024-11", (None, None, None, "malformed")),
    "surrounded-by-spaces": (" 2024-11-23", (None, None, None, "malformed")),
    "a-number": (20241123, (None, None, None, "malformed")),
}


@pytest.mark.parametrize("case", sorted(ISO_INTERVALS))
def test_iso_date_interval(case: str) -> None:
    value, expected = ISO_INTERVALS[case]
    row = _one("SELECT * FROM biblio.iso_date_interval(%s::jsonb)", (_jsonb(value),))
    assert (row["interval_start"], row["interval_end"], row["interval_precision"], row["interval_status"]) == expected


def test_an_iso_json_null_is_missing() -> None:
    assert _one("SELECT interval_status AS s FROM biblio.iso_date_interval('null'::jsonb)") == {"s": "missing"}


# --- the Publication date ------------------------------------------------------

def _insert(conn: psycopg.Connection, raw_json: dict[str, Any], *, year: Optional[int]) -> int:
    slug = uuid4().hex[:12]
    row = conn.execute(
        """
        INSERT INTO biblio.publications (doi, title, year, source_of_truth, raw_json, is_preprint)
        VALUES (%s, %s, %s, %s, %s, false)
        RETURNING pub_id
        """,
        (f"10.5555/dates-{slug}", f"publication dates integration {slug}", year,
         "+".join(sorted(raw_json)) or "manual", Json(raw_json)),
    ).fetchone()
    return int(row["pub_id"])


_ORCID_MARCH_9_WITHOUT_YEAR = {"publication-date": {"month": {"value": "03"}, "day": {"value": "09"}}}
_ORCID_MARCH_9 = {"publication-date": {"year": {"value": "2024"}, "month": {"value": "03"}, "day": {"value": "09"}}}
_OPENALEX_NOV_23 = {"publication_date": "2024-11-23"}


def _issued(*parts: Any) -> dict:
    return {"issued": {"date-parts": [list(parts)]}}


# (stored year, raw_json, Publication date, precision)
DATE_CASES = {
    "crossref-issued-beats-orcid-and-openalex": (
        2024, {"crossref": _issued(2024, 5, 17), "orcid": _ORCID_MARCH_9, "openalex": _OPENALEX_NOV_23},
        date(2024, 5, 17), "day"),
    "crossref-published-when-issued-is-absent": (
        2024,
        {"crossref": {"published": {"date-parts": [[2024, 6, 2]]},
                      "published-print": {"date-parts": [[2024, 8, 30]]}},
         "openalex": _OPENALEX_NOV_23},
        date(2024, 6, 2), "day"),
    "crossref-published-print-beats-orcid": (
        2024, {"crossref": {"published-print": {"date-parts": [[2024, 8, 30]]}}, "orcid": _ORCID_MARCH_9},
        date(2024, 8, 30), "day"),
    "orcid-beats-openalex-without-crossref-dates": (
        2024, {"crossref": {"type": "journal-article"}, "orcid": _ORCID_MARCH_9, "openalex": _OPENALEX_NOV_23},
        date(2024, 3, 9), "day"),
    # ORCID's month and day count only with its year: without it the ORCID
    # date is malformed and the next source decides.
    "orcid-without-a-year-is-passed-over": (
        2024,
        {"crossref": {"type": "journal-article"}, "orcid": _ORCID_MARCH_9_WITHOUT_YEAR, "openalex": _OPENALEX_NOV_23},
        date(2024, 11, 23), "day"),
    "openalex-alone": (2024, {"openalex": _OPENALEX_NOV_23}, date(2024, 11, 23), "day"),
    # Month and day are resolved independently, each in the same source order.
    "month-and-day-resolved-independently": (
        2024, {"crossref": _issued(2024, 5), "openalex": _OPENALEX_NOV_23}, date(2024, 5, 23), "day"),
    # A day of another source beyond the end of the resolved month is its last day.
    "another-sources-day-clamped-to-the-month": (
        2023, {"crossref": _issued(2023, 2), "openalex": {"publication_date": "2023-03-31"}},
        date(2023, 2, 28), "day"),
    "month-precision-from-crossref": (2024, {"crossref": _issued(2024, 5)}, date(2024, 5, 1), "month"),
    "month-precision-from-orcid": (
        2024, {"orcid": {"publication-date": {"year": {"value": "2024"}, "month": {"value": "07"}}}},
        date(2024, 7, 1), "month"),
    "orcid-month-without-a-year-is-no-month": (
        2024, {"orcid": {"publication-date": {"month": {"value": "07"}}}}, date(2024, 1, 1), "year"),
    "year-precision-when-no-payload-has-a-month": (2021, {"crossref": _issued(2021)}, date(2021, 1, 1), "year"),
    "year-precision-without-payload-dates": (2021, {"orcid": {"put-code": 1}}, date(2021, 1, 1), "year"),
    # An impossible date is malformed, not clamped into a date no source stated.
    "impossible-crossref-day-is-no-date": (2023, {"crossref": _issued(2023, 2, 31)}, date(2023, 1, 1), "year"),
    "crossref-month-13-passed-over": (
        2024, {"crossref": _issued(2024, 13, 1), "openalex": _OPENALEX_NOV_23}, date(2024, 11, 23), "day"),
    "a-bad-year-part-passes-over-the-whole-entry": (
        2024, {"crossref": {"issued": {"date-parts": [["x", 5, 1]]}, "published": {"date-parts": [[2024, 6, 2]]}}},
        date(2024, 6, 2), "day"),
    "four-parts-passed-over": (2024, {"crossref": _issued(2024, 5, 1, 7)}, date(2024, 1, 1), "year"),
    "a-part-beyond-integer-range": (2024, {"crossref": _issued(2024, "99999999999")}, date(2024, 1, 1), "year"),
    "impossible-openalex-date": (2023, {"openalex": {"publication_date": "2023-02-30"}}, date(2023, 1, 1), "year"),
    "openalex-year-0000": (2023, {"openalex": {"publication_date": "0000-05-01"}}, date(2023, 1, 1), "year"),
    "a-year-before-1000": (999, {"crossref": _issued(999, 7, 4)}, date(999, 7, 4), "day"),
    "no-year-no-date": (None, {"openalex": _OPENALEX_NOV_23}, None, None),
    "year-0-no-date": (0, {"openalex": _OPENALEX_NOV_23}, None, None),
    "negative-year-no-date": (-1, {"openalex": _OPENALEX_NOV_23}, None, None),
    "year-10000-no-date": (10000, {"openalex": _OPENALEX_NOV_23}, None, None),
}


@pytest.mark.parametrize("case", sorted(DATE_CASES))
def test_publication_date(case: str) -> None:
    year, raw_json, expected_date, expected_precision = DATE_CASES[case]
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        try:
            pub_id = _insert(conn, raw_json, year=year)
            rows = conn.execute(
                """
                SELECT pub_date, pub_month, pub_day, pub_date_precision,
                       biblio.publication_pub_date(year, %s) AS direct
                FROM biblio.publications_with_pub_date
                WHERE pub_id = %s
                """,
                (Jsonb(raw_json), pub_id),
            ).fetchall()
            assert len(rows) == 1, f"expected the publication in the view, got {len(rows)} row(s)"
            row = rows[0]
            assert row["pub_date"] == expected_date == row["direct"]
            assert row["pub_date_precision"] == expected_precision
            if expected_date is None:
                assert row["pub_month"] is None and row["pub_day"] is None
            else:
                assert (row["pub_month"], row["pub_day"]) == (expected_date.month, expected_date.day)
        finally:
            conn.rollback()


def test_the_view_keeps_its_columns_and_their_types() -> None:
    with psycopg.connect(_dsn(), row_factory=dict_row, autocommit=True) as conn:
        rows = conn.execute(
            """
            SELECT attname, format_type(atttypid, atttypmod) AS type FROM pg_attribute
            WHERE attrelid = 'biblio.publications_with_pub_date'::regclass AND attnum > 0 AND NOT attisdropped
            ORDER BY attnum
            """
        ).fetchall()
    assert [(r["attname"], r["type"]) for r in rows] == WITH_PUB_DATE_COLUMNS


# --- the Online and the Print date -----------------------------------------------

def test_the_online_date_is_crossref_published_online_only() -> None:
    raw = {"crossref": {"published-online": {"date-parts": [[2022, 3, 5]]}, "issued": {"date-parts": [[2022, 1]]}}}
    row = _one("SELECT * FROM biblio.publication_online_date(%s)", (Jsonb(raw),))
    assert row == {"online_date_start": date(2022, 3, 5), "online_date_end": date(2022, 3, 5),
                   "online_date_precision": "day", "online_date_source": "crossref.published-online",
                   "online_date_status": "ok"}
    raw = {"crossref": {"issued": {"date-parts": [[2022, 1]]}, "published": {"date-parts": [[2022, 1]]}},
           "openalex": {"publication_date": "2022-01-20"}}
    row = _one("SELECT * FROM biblio.publication_online_date(%s)", (Jsonb(raw),))
    assert row == {"online_date_start": None, "online_date_end": None, "online_date_precision": None,
                   "online_date_source": None, "online_date_status": "missing"}


def test_the_print_date_is_crossref_published_print_only() -> None:
    raw = {"crossref": {"published-print": {"date-parts": [[2022, 6]]}, "issued": {"date-parts": [[2022, 3]]}}}
    row = _one("SELECT * FROM biblio.publication_print_date(%s)", (Jsonb(raw),))
    assert row == {"print_date_start": date(2022, 6, 1), "print_date_end": date(2022, 6, 30),
                   "print_date_precision": "month", "print_date_source": "crossref.published-print",
                   "print_date_status": "ok"}
    raw = {"crossref": {"issued": {"date-parts": [[2022, 3]]}, "journal-issue": {
        "published-print": {"date-parts": [[2022, 6]]}}}}
    assert _one("SELECT print_date_status AS s, print_date_source AS src FROM biblio.publication_print_date(%s)",
                (Jsonb(raw),)) == {"s": "missing", "src": None}


def test_an_unusable_online_or_print_date_names_its_source_and_status() -> None:
    raw = {"crossref": {"published-online": {"date-parts": [[2022, 2, 30]]},
                        "published-print": {"date-parts": [[2022, 6], [2022, 7]]}}}
    online = _one("SELECT * FROM biblio.publication_online_date(%s)", (Jsonb(raw),))
    printed = _one("SELECT * FROM biblio.publication_print_date(%s)", (Jsonb(raw),))
    assert (online["online_date_source"], online["online_date_status"], online["online_date_start"]) == (
        "crossref.published-online", "malformed", None)
    assert (printed["print_date_source"], printed["print_date_status"], printed["print_date_start"]) == (
        "crossref.published-print", "conflicting", None)


def test_every_date_the_payloads_state() -> None:
    raw = {"crossref": {"issued": {"date-parts": [[2024, 5]]}, "published": {"date-parts": [[2024, 5]]},
                        "published-online": {"date-parts": [[2024, 3, 5]]},
                        "published-print": {"date-parts": [[2024, 6]]},
                        "created": {"date-parts": [[2023, 12, 1]]}},
           "orcid": _ORCID_MARCH_9, "openalex": {"publication_date": "2024-05-20"}}
    row = _one("SELECT biblio.publication_date_candidates(%s) AS d", (Jsonb(raw),))
    assert row["d"] == [date(2024, 3, 5), date(2024, 5, 1), date(2024, 5, 20), date(2024, 6, 1)]
    raw = {"crossref": {"issued": {"date-parts": [[2024, 2, 30]]}}, "openalex": {"publication_date": "2024-02-30"}}
    assert _one("SELECT biblio.publication_date_candidates(%s) AS d", (Jsonb(raw),))["d"] == []
    assert _one("SELECT biblio.publication_date_candidates('{}'::jsonb) AS d")["d"] == []
