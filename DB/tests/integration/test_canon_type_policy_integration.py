"""Disposable-DB results of the canon type policy, app.canon_type_policy.

Pins what the views admit for synthetic records under each policy, not how the
SQL is written:

- the resolved type, biblio.publication_resolved_type: the first type Crossref,
  ORCID and OpenAlex state, in that order, trimmed and lower-cased; a blank
  first type leaves it unstated;
- biblio.publication_dedup_memberships, and so biblio.publications_clean,
  admit what the per-provider filters admit and the policy admits: deny admits
  every type except the listed ones and an unstated one, allow only the listed
  ones; the default denies 13 types, for every source;
- biblio.publication_type_admitted applies the policy alone, for queries of
  one's own;
- curators' inclusions and exclusions act on what the policy admits;
- without the policy row the canonical list is empty, and the table's column
  defaults put back the default policy; the table refuses a second row and an
  unknown mode;
- the ingestion role updates the policy with SQL and refreshes the serving
  snapshots.

The case tables set the policy with a plain UPDATE of its row and roll back,
so the views see each record as its own canonical publication.
"""
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Json, Jsonb


pytestmark = pytest.mark.integration

DEFAULT_TYPES = [
    "dataset", "data-set", "posted-content", "preprint", "peer-review", "reference-entry", "other",
    "paratext", "editorial", "erratum", "data paper", "software", "working-paper",
]
POLICY_DOCUMENT = Path(__file__).resolve().parents[2] / "CANON_POLICY.md"
RESTORE_ROW = "INSERT INTO app.canon_type_policy (note) VALUES ('…')"
ALLOW_ARTICLES = ("allow", ["journal-article", "proceedings-article"])
SOURCES = ("crossref", "orcid", "openalex")

MEMBERSHIP_COLUMNS = [
    "pub_id", "canonical_pub_id", "is_canonical", "candidate_count", "doi", "title", "year", "venue",
    "source_of_truth", "is_preprint", "dedup_key", "dedup_override_mode", "dedup_override_winner_pub_id",
    "durable_dedup_decision_id", "confirmed_pub_id", "canonical_locked", "confirm_winner_decision_id",
]


def _dsn() -> str:
    dsn = os.getenv("PEOPLE_PUBS_INTEGRATION_DSN") or os.getenv("PEOPLE_DB_TEST_DSN")
    if not dsn:
        pytest.skip("set PEOPLE_PUBS_INTEGRATION_DSN to run disposable-DB integration tests")
    return dsn


@contextmanager
def _rolled_back() -> Iterator[psycopg.Connection]:
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        # Opens the transaction, so that conn.transaction() inside is a
        # savepoint of it rather than a transaction of its own that commits.
        conn.execute("SELECT 1")
        try:
            yield conn
        finally:
            conn.rollback()


def _set_policy(conn: psycopg.Connection, mode: str, types: Sequence[str]) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE app.canon_type_policy SET mode = %s, types = %s, note = %s WHERE singleton",
            (mode, list(types), "integration test policy"),
        )
        assert cur.rowcount == 1


def _insert(conn: psycopg.Connection, raw_json: dict[str, Any], *, title: Optional[str] = None) -> int:
    slug = uuid4().hex[:12]
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO biblio.publications (doi, title, year, source_of_truth, raw_json, is_preprint)
            VALUES (%s, %s, 2024, %s, %s, false)
            RETURNING pub_id
            """,
            (f"10.5555/type-policy-{slug}", title or f"canon type policy integration {slug}",
             "+".join(sorted(raw_json)) or "manual", Json(raw_json)),
        )
        return int(cur.fetchone()["pub_id"])


def _present(conn: psycopg.Connection, relation: str, pub_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS n FROM {relation} WHERE pub_id = %s", (pub_id,))
        return int(cur.fetchone()["n"]) == 1


def _admitted(conn: psycopg.Connection, pub_id: int) -> bool:
    in_memberships = _present(conn, "biblio.publication_dedup_memberships", pub_id)
    assert _present(conn, "biblio.publications_clean", pub_id) is in_memberships
    return in_memberships


# The resolved type: (raw_json, expected)
RESOLVED_CASES = {
    "crossref-first": ({"crossref": {"type": "journal-article"}, "orcid": {"type": "data-set"},
                        "openalex": {"type": "dataset"}}, "journal-article"),
    "orcid-without-crossref": ({"orcid": {"type": "data-set"}, "openalex": {"type": "article"}}, "data-set"),
    "openalex-last": ({"openalex": {"type": "Article"}}, "article"),
    "trimmed-and-lower-cased": ({"crossref": {"type": " Dataset "}}, "dataset"),
    "blank-crossref-type-masks-orcid": ({"crossref": {"type": "  "}, "orcid": {"type": "software"}}, None),
    "crossref-without-type": ({"crossref": {"DOI": "10.5555/untyped"}, "openalex": {"type": "book"}}, "book"),
    "no-source-states-a-type": ({"orcid": {"put-code": 1}}, None),
    "nothing-at-all": ({}, None),
}


@pytest.mark.parametrize("case", sorted(RESOLVED_CASES))
def test_resolved_type(case: str) -> None:
    raw_json, expected = RESOLVED_CASES[case]
    with _rolled_back() as conn:
        row = conn.execute("SELECT biblio.publication_resolved_type(%s) AS t", (Jsonb(raw_json),)).fetchone()
        assert row["t"] == expected


# (policy or None for the seeded default, raw_json, admitted)
POLICY_CASES: dict[str, tuple] = {
    f"default-denies-{source}-{kind.replace(' ', '-')}": (None, {source: {"type": kind}}, False)
    for source in SOURCES
    for kind in DEFAULT_TYPES
}
POLICY_CASES.update({
    # The default admits what is not listed, from every source.
    "default-admits-crossref-journal-article": (None, {"crossref": {"type": "journal-article"}}, True),
    "default-admits-orcid-journal-article": (None, {"orcid": {"type": "journal-article"}}, True),
    "default-admits-openalex-article": (None, {"openalex": {"type": "article"}}, True),
    # Crossref outranks ORCID, which outranks OpenAlex.
    "crossref-article-outranks-orcid-data-set": (
        None, {"crossref": {"type": "journal-article"}, "orcid": {"type": "data-set"}}, True),
    "crossref-dataset-outranks-orcid-article": (
        None, {"crossref": {"type": "dataset"}, "orcid": {"type": "journal-article"}}, False),
    "orcid-data-set-outranks-openalex-article": (
        None, {"orcid": {"type": "data-set"}, "openalex": {"type": "article"}}, False),
    "orcid-article-outranks-openalex-reference-entry": (
        None, {"orcid": {"type": "journal-article"}, "openalex": {"type": "reference-entry"}}, True),
    # The OpenAlex filter of the view still applies when Crossref states no type.
    "openalex-preprint-filter-kept-under-orcid-article": (
        None, {"orcid": {"type": "journal-article"}, "openalex": {"type": "preprint"}}, False),
    "crossref-article-outranks-openalex-paratext": (
        None, {"crossref": {"type": "journal-article"}, "openalex": {"type": "paratext"}}, True),
    # Case and surrounding spaces do not matter.
    "default-denies-padded-capitalised-dataset": (None, {"crossref": {"type": " Dataset "}}, False),
    # A type no source states: deny admits it, allow refuses it.
    "deny-admits-an-unstated-type": (None, {"orcid": {"put-code": 1}}, True),
    "allow-refuses-an-unstated-type": (ALLOW_ARTICLES, {"orcid": {"put-code": 1}}, False),
    # An allow list admits only its types, from whichever source states them.
    "allow-admits-crossref-journal-article": (ALLOW_ARTICLES, {"crossref": {"type": "journal-article"}}, True),
    "allow-admits-orcid-journal-article": (ALLOW_ARTICLES, {"orcid": {"type": "journal-article"}}, True),
    "allow-admits-crossref-proceedings-article": (
        ALLOW_ARTICLES, {"crossref": {"type": "proceedings-article"}}, True),
    "allow-refuses-crossref-book-chapter": (ALLOW_ARTICLES, {"crossref": {"type": "book-chapter"}}, False),
    "allow-refuses-openalex-article": (ALLOW_ARTICLES, {"openalex": {"type": "article"}}, False),
    "allow-refuses-orcid-data-set": (ALLOW_ARTICLES, {"orcid": {"type": "data-set"}}, False),
    # The per-provider filters apply first, whatever the policy.
    "crossref-filter-kept-under-allow": (("allow", ["dataset"]), {"crossref": {"type": "dataset"}}, False),
    "openalex-filter-kept-under-empty-deny": (("deny", []), {"openalex": {"type": "paratext"}}, False),
    "empty-deny-admits-orcid-data-set": (("deny", []), {"orcid": {"type": "data-set"}}, True),
    # Stored policy types are trimmed and lower-cased as well.
    "policy-types-are-trimmed-and-lower-cased": (
        ("allow", [" Journal-Article "]), {"crossref": {"type": "journal-article"}}, True),
    "deny-of-own-list-admits-the-default-types": (
        ("deny", ["book"]), {"orcid": {"type": "data-set"}}, True),
    "deny-of-own-list-refuses-its-types": (("deny", ["book"]), {"orcid": {"type": "book"}}, False),
})


@pytest.mark.parametrize("case", sorted(POLICY_CASES))
def test_type_policy(case: str) -> None:
    policy, raw_json, admitted = POLICY_CASES[case]
    with _rolled_back() as conn:
        if policy is not None:
            _set_policy(conn, *policy)
        pub_id = _insert(conn, raw_json)
        assert _admitted(conn, pub_id) is admitted


#: Where the function's answer differs from the view's. It applies the policy
#: alone, so the cases the per-provider filters refuse are admitted; it
#: lower-cases the listed types without trimming them; and under allow it
#: gives NULL for a type no source states.
FUNCTION_ANSWERS: dict[str, Optional[bool]] = {
    "openalex-preprint-filter-kept-under-orcid-article": True,
    "crossref-filter-kept-under-allow": True,
    "openalex-filter-kept-under-empty-deny": True,
    "policy-types-are-trimmed-and-lower-cased": False,
    "allow-refuses-an-unstated-type": None,
}


@pytest.mark.parametrize("case", sorted(POLICY_CASES))
def test_the_admission_function_applies_the_policy(case: str) -> None:
    policy, raw_json, admitted = POLICY_CASES[case]
    with _rolled_back() as conn:
        if policy is not None:
            _set_policy(conn, *policy)
        row = conn.execute("SELECT biblio.publication_type_admitted(%s) AS ok", (Jsonb(raw_json),)).fetchone()
        assert row["ok"] is FUNCTION_ANSWERS.get(case, admitted)


@contextmanager
def _attribution(conn: psycopg.Connection) -> Iterator[str]:
    """An attribution rule only this test's records match, in the open transaction."""
    marker = f"Institute for Type Policy Studies {uuid4().hex[:8]}"
    conn.execute(
        "INSERT INTO app.institution_attribution_rules (rule_kind, pattern) VALUES ('affiliation', %s)", (marker,)
    )
    yield marker


def _attributed_article(marker: str, kind: str = "journal-article") -> dict:
    return {"crossref": {"type": kind, "author": [{"affiliation": [{"name": marker}]}]}}


def _decide(conn: psycopg.Connection, pub_id: int, mode: str) -> None:
    doi = conn.execute("SELECT doi FROM biblio.publications WHERE pub_id = %s", (pub_id,)).fetchone()["doi"]
    conn.execute(
        """
        INSERT INTO biblio.canon_scope_decisions
          (scope_type, mode, subject_doi, subject_doi_key, note, created_by, active)
        VALUES ('global', %s, %s, lower(%s), 'type policy integration test', 'pytest', true)
        """,
        (mode, doi, doi),
    )


def test_curator_decisions_act_on_what_the_policy_admits() -> None:
    with _rolled_back() as conn, _attribution(conn) as marker:
        _set_policy(conn, *ALLOW_ARTICLES)
        attributed = _insert(conn, _attributed_article(marker))
        excluded = _insert(conn, _attributed_article(marker))
        included = _insert(conn, {"crossref": {"type": "journal-article"}})
        refused = _insert(conn, _attributed_article(marker, "book-chapter"))
        refused_included = _insert(conn, {"crossref": {"type": "book-chapter"}})
        _decide(conn, excluded, "exclude")
        _decide(conn, included, "include")
        _decide(conn, refused_included, "include")
        canon = "biblio.publications_canon"
        assert _present(conn, canon, attributed), "an attributed, admitted article is canonical"
        assert not _present(conn, canon, excluded), "a curator's exclusion wins over attribution"
        assert _present(conn, canon, included), "a curator's inclusion admits an unattributed, admitted type"
        assert not _present(conn, canon, refused), "attribution does not admit a refused type"
        assert not _present(conn, canon, refused_included), "the policy acts before a curator's inclusion"


def test_the_queries_of_the_policy_document_run() -> None:
    section = POLICY_DOCUMENT.read_text(encoding="utf-8").split("\n## The type policy\n", 1)[1].split("\n## ", 1)[0]
    blocks = re.findall(r"```sql\n(.*?)```", section, re.S)
    assert len(blocks) == 5, "DB/CANON_POLICY.md: resolved types, policy, two updates, canonical types"
    with _rolled_back() as conn, _attribution(conn) as marker:
        _insert(conn, _attributed_article(marker, " Journal-Article"))
        rows = conn.execute(blocks[0]).fetchall()
        assert rows and set(rows[0]) == {"pub_id", "type"}
        assert conn.execute(blocks[1]).fetchone()["mode"] == "deny"
        conn.execute("UPDATE app.canon_type_policy SET updated_at = '2000-01-01T00:00:00Z'")
        conn.execute(blocks[2])
        assert conn.execute("SELECT mode, types, updated_at = now() AS stamped FROM app.canon_type_policy").fetchone() == {
            "mode": "allow", "types": ["journal-article"], "stamped": True}
        conn.execute(blocks[3])
        assert conn.execute("SELECT mode, types FROM app.canon_type_policy").fetchone() == {
            "mode": "deny", "types": DEFAULT_TYPES}
        counts = {row["type"]: row["publications"] for row in conn.execute(blocks[4]).fetchall()}
        assert counts.get("journal-article", 0) >= 1, counts


def test_the_seed_is_deny_with_the_default_types() -> None:
    with _rolled_back() as conn:
        rows = conn.execute("SELECT mode, types, note FROM app.canon_type_policy").fetchall()
        assert len(rows) == 1
        assert rows[0]["mode"] == "deny" and rows[0]["types"] == DEFAULT_TYPES
        assert rows[0]["note"].startswith("default: ")


def test_a_deleted_row_empties_the_canonical_list() -> None:
    with _rolled_back() as conn, _attribution(conn) as marker:
        article = _insert(conn, _attributed_article(marker))
        assert _present(conn, "biblio.publications_canon", article)
        conn.execute("DELETE FROM app.canon_type_policy")
        assert conn.execute("SELECT count(*) AS n FROM biblio.publications_canon").fetchone()["n"] == 0
        # The function, by the policy alone, admits every publication then.
        assert conn.execute("SELECT biblio.publication_type_admitted(%s) AS ok",
                            (Jsonb({"orcid": {"type": "data-set"}}),)).fetchone()["ok"] is True
        # The policy document's way back: the column defaults are the default policy.
        assert RESTORE_ROW in POLICY_DOCUMENT.read_text(encoding="utf-8")
        conn.execute(RESTORE_ROW.replace("…", "restored in a test"))
        assert conn.execute("SELECT mode, types FROM app.canon_type_policy").fetchone() == {
            "mode": "deny", "types": DEFAULT_TYPES}
        assert _present(conn, "biblio.publications_canon", article)


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO app.canon_type_policy (singleton, mode, types, note) VALUES (false, 'deny', '{}', 'second')",
        "INSERT INTO app.canon_type_policy (mode, types, note) VALUES ('deny', '{}', 'second')",
        "UPDATE app.canon_type_policy SET mode = 'maybe'",
    ],
    ids=["second-row-false", "second-row", "unknown-mode"],
)
def test_the_table_refuses(statement: str) -> None:
    with _rolled_back() as conn:
        with pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.UniqueViolation)):
            conn.execute(statement)


def test_the_memberships_view_keeps_its_columns() -> None:
    with _rolled_back() as conn:
        rows = conn.execute(
            """
            SELECT attname FROM pg_attribute
            WHERE attrelid = 'biblio.publication_dedup_memberships'::regclass AND attnum > 0 AND NOT attisdropped
            ORDER BY attnum
            """
        ).fetchall()
        assert [r["attname"] for r in rows] == MEMBERSHIP_COLUMNS


def test_the_roles_read_the_policy_and_only_the_ingestion_role_sets_it() -> None:
    with _rolled_back() as conn:
        for role in ("app_readonly", "app_writer"):
            conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
            row = conn.execute("SELECT mode, note FROM app.canon_type_policy").fetchone()
            assert row["mode"] == "deny" and row["note"]
            assert conn.execute("SELECT biblio.publication_type_admitted('{}'::jsonb) AS ok").fetchone()["ok"]
            conn.execute("RESET ROLE")
        conn.execute("SET ROLE app_writer")
        conn.execute("UPDATE app.canon_type_policy SET note = 'set by the ingestion role in a test'")
        conn.execute("RESET ROLE")
        conn.execute("SET ROLE app_readonly")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE app.canon_type_policy SET note = 'set by the reading role in a test'")


def _in_snapshot(conn: psycopg.Connection, pub_id: int) -> bool:
    return _present(conn, "biblio.publications_canon_web", pub_id)


def test_the_ingestion_role_updates_the_policy_then_refreshes_the_snapshots() -> None:
    with _rolled_back() as conn, _attribution(conn) as marker:
        article = _insert(conn, _attributed_article(marker))
        chapter = _insert(conn, _attributed_article(marker, "book-chapter"))
        conn.execute("SET ROLE app_writer")
        conn.execute("SELECT biblio.refresh_serving_snapshots()")
        assert _in_snapshot(conn, article) and _in_snapshot(conn, chapter)
        _set_policy(conn, "allow", ["journal-article"])
        assert _in_snapshot(conn, chapter), "the snapshot waits for a refresh"
        conn.execute("SELECT biblio.refresh_serving_snapshots()")
        assert _in_snapshot(conn, article) and not _in_snapshot(conn, chapter)
