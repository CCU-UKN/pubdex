"""Disposable-DB results of the publication read views.

Pins down what the views return for synthetic records, not how the SQL is
written:

- type exclusion in biblio.publication_dedup_memberships (and therefore
  biblio.publications_clean): Crossref type evidence decides when present,
  OpenAlex type evidence only when Crossref carries no type;
- the identifier kinds of app.person_key_type on a fresh bootstrap.

Every test inserts its own uniquely titled rows inside a transaction and rolls
back, so the views see each row as its own canonical publication.
"""
from __future__ import annotations

import os
from typing import Any, Optional
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Json


pytestmark = pytest.mark.integration


def _dsn() -> str:
    dsn = os.getenv("PEOPLE_PUBS_INTEGRATION_DSN") or os.getenv("PEOPLE_DB_TEST_DSN")
    if not dsn:
        pytest.skip("set PEOPLE_PUBS_INTEGRATION_DSN to run disposable-DB integration tests")
    return dsn


def _insert(
    conn: psycopg.Connection,
    raw_json: dict[str, Any],
    *,
    year: Optional[int] = 2024,
) -> int:
    slug = uuid4().hex[:12]
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO biblio.publications
              (doi, title, year, source_of_truth, raw_json, is_preprint)
            VALUES (%s, %s, %s, %s, %s, false)
            RETURNING pub_id
            """,
            (
                f"10.5555/views-{slug}",
                f"publication views integration {slug}",
                year,
                "+".join(sorted(raw_json)) or "manual",
                Json(raw_json),
            ),
        )
        return int(cur.fetchone()["pub_id"])


def _present(conn: psycopg.Connection, relation: str, pub_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS n FROM {relation} WHERE pub_id = %s", (pub_id,))
        return int(cur.fetchone()["n"]) == 1


# (raw_json, retained)
TYPE_CASES = {
    "crossref-excluded-type": ({"crossref": {"type": "dataset"}}, False),
    "crossref-ordinary-article": ({"crossref": {"type": "journal-article"}}, True),
    "openalex-excluded-type-without-crossref": ({"openalex": {"type": "paratext"}}, False),
    "openalex-excluded-type-crossref-without-type": (
        {"crossref": {"DOI": "10.5555/untyped"}, "openalex": {"type": "paratext"}},
        False,
    ),
    "openalex-ordinary-article": ({"openalex": {"type": "article"}}, True),
    "crossref-article-overrides-openalex-exclusion": (
        {"crossref": {"type": "journal-article"}, "openalex": {"type": "paratext"}},
        True,
    ),
    "crossref-exclusion-overrides-openalex-article": (
        {"crossref": {"type": "dataset"}, "openalex": {"type": "article"}},
        False,
    ),
    "no-type-evidence": ({"orcid": {"put-code": 1}}, True),
}


@pytest.mark.parametrize("case", sorted(TYPE_CASES))
def test_type_exclusion(case: str) -> None:
    raw_json, retained = TYPE_CASES[case]
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        conn.execute("BEGIN")
        try:
            pub_id = _insert(conn, raw_json)
            assert _present(conn, "biblio.publication_dedup_memberships", pub_id) is retained
            assert _present(conn, "biblio.publications_clean", pub_id) is retained
        finally:
            conn.rollback()


def test_person_key_type_values() -> None:
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT e.enumlabel
                FROM pg_enum e
                JOIN pg_type t ON t.oid = e.enumtypid
                JOIN pg_namespace n ON n.oid = t.typnamespace
                WHERE n.nspname = 'app' AND t.typname = 'person_key_type'
                ORDER BY e.enumsortorder
                """
            )
            labels = [row["enumlabel"] for row in cur.fetchall()]
        conn.rollback()
    assert labels == ["orcid", "email", "gs_profile", "crossref", "name_affil_key"]
