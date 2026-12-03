"""Disposable-DB proof that the backfill queues move on.

A queue run of the Crossref backfill records every attempt in
activity.backfill_attempts (backfill 'crossref'); this runs the real selection
SQL against PostgreSQL to show that unmatched rows rest for the cooldown, that
errors do not rest, that never-tried rows are served first, and that a dry run
records nothing. The attribution backfill writes the same table under its own
name, with its evidence in details.

Crossref is an in-process stand-in; no network, no real data.
"""
from __future__ import annotations

import os
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

from people_pubs.db.publications import upsert_publication
from people_pubs.sync import backfill_all, crossref_backfill

pytestmark = pytest.mark.integration


def _dsn() -> str:
    dsn = os.getenv("PEOPLE_PUBS_INTEGRATION_DSN") or os.getenv("PEOPLE_DB_TEST_DSN")
    if not dsn:
        pytest.skip("set PEOPLE_PUBS_INTEGRATION_DSN to run disposable-DB integration tests")
    return dsn


def _connect() -> psycopg.Connection:
    return psycopg.connect(_dsn(), row_factory=dict_row, autocommit=True)


class _FakeCrossrefHTTP:
    """No record for anything; raises for DOIs listed in fail."""

    requested: list = []
    fail: set = set()

    def __init__(self, *args, **kwargs):
        pass

    def get_work(self, doi: str):
        type(self).requested.append(doi)
        if doi in type(self).fail:
            raise RuntimeError("synthetic Crossref failure")
        return None

    def search_best_by_title(self, title, year):
        raise AssertionError("the title search runs only with --title-fallback")

    def close(self) -> None:
        return None


def _run(dsn: str, *, cooldown: int, max_n: int = 10_000, dry_run: bool = False):
    _FakeCrossrefHTTP.requested = []
    return crossref_backfill.run_crossref_backfill(
        dsn=dsn, mailto=None, max_n=max_n, only_pub_ids=None, merge_mode="doi",
        sleep_s=0.0, dry_run=dry_run, force=False, refresh_authorships=False,
        source_token="crossref", include_department=False,
        attempt_cooldown_days=cooldown,
    )


def _attempts(pub_ids: list[int], backfill: str = "crossref") -> dict:
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT pub_id, attempt_count, last_outcome, details FROM activity.backfill_attempts "
            "WHERE backfill = %s AND pub_id = ANY(%s)",
            (backfill, pub_ids),
        )
        return {r["pub_id"]: (r["attempt_count"], r["last_outcome"]) for r in cur.fetchall()}


def _orcid_row(conn, doi: str, title: str) -> int:
    # An ORCID-only row: a DOI and no Crossref payload, so a backfill candidate.
    return int(upsert_publication(
        conn, {"doi": doi, "title": title, "year": 2026, "raw_orcid_json": {"put-code": 1}},
    ))


def test_unmatched_rows_rest_errors_retry_and_new_rows_go_first(monkeypatch: pytest.MonkeyPatch) -> None:
    slug = uuid4().hex[:12]
    dois = [f"10.5555/attempt-{slug}-{i}" for i in range(3)]
    dsn = _dsn()
    with _connect() as conn:
        pub_ids = [_orcid_row(conn, doi, f"attempt fixture {doi}") for doi in dois]
    monkeypatch.setattr(crossref_backfill, "CrossrefHTTP", _FakeCrossrefHTTP)
    _FakeCrossrefHTTP.fail = {dois[2]}
    new_doi = f"10.5555/attempt-{slug}-new"
    try:
        # Run 1: every candidate is tried once; two find nothing, one errors.
        stats = _run(dsn, cooldown=30)
        assert set(dois) <= set(_FakeCrossrefHTTP.requested)
        assert stats.errors >= 1
        assert _attempts(pub_ids) == {
            pub_ids[0]: (1, "no_match"),
            pub_ids[1]: (1, "no_match"),
            pub_ids[2]: (1, "error"),
        }

        # Run 2: the unmatched rows rest; the error is retried (and fails again).
        _run(dsn, cooldown=30)
        assert dois[0] not in _FakeCrossrefHTTP.requested
        assert dois[1] not in _FakeCrossrefHTTP.requested
        assert dois[2] in _FakeCrossrefHTTP.requested
        assert _attempts(pub_ids)[pub_ids[0]] == (1, "no_match")
        assert _attempts(pub_ids)[pub_ids[2]] == (2, "error")

        # A never-tried row is served before every tried one, even with no
        # cooldown and a batch of one -- it is also the newest row, so the
        # row-age order alone would put it last.
        _FakeCrossrefHTTP.fail = set()
        with _connect() as conn:
            pub_ids.append(_orcid_row(conn, new_doi, f"attempt fixture {new_doi}"))
        _run(dsn, cooldown=0, max_n=1)
        assert _FakeCrossrefHTTP.requested == [new_doi]

        # With the cooldown off, the rested rows are eligible again.
        _run(dsn, cooldown=0)
        assert {dois[0], dois[1]} <= set(_FakeCrossrefHTTP.requested)
        assert _attempts(pub_ids)[pub_ids[0]] == (2, "no_match")
    finally:
        with _connect() as conn, conn.cursor() as cur:
            # ON DELETE CASCADE removes the attempt rows with their publications.
            cur.execute("DELETE FROM biblio.publications WHERE doi = ANY(%s)", (dois + [new_doi],))
        assert _attempts(pub_ids) == {}


def test_a_dry_run_records_no_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    slug = uuid4().hex[:12]
    doi = f"10.5555/attempt-dry-{slug}"
    dsn = _dsn()
    with _connect() as conn:
        pub_id = _orcid_row(conn, doi, f"dry fixture {slug}")
    monkeypatch.setattr(crossref_backfill, "CrossrefHTTP", _FakeCrossrefHTTP)
    _FakeCrossrefHTTP.fail = set()
    try:
        _run(dsn, cooldown=30, dry_run=True)
        assert doi in _FakeCrossrefHTTP.requested
        assert _attempts([pub_id]) == {}
    finally:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM biblio.publications WHERE doi = %s", (doi,))


def test_the_attribution_backfill_records_in_the_shared_table_and_rests_by_it() -> None:
    """Its rows are backfill 'attribution', its evidence in details; its
    selector reads them back and rests the row within the cooldown."""
    slug = uuid4().hex[:12]
    doi = f"10.5555/attempt-attribution-{slug}"
    dsn = _dsn()
    name = f"Attribution Example {slug}"
    with _connect() as conn:
        pub_id = _orcid_row(conn, doi, f"attribution fixture {slug}")
        person_id = conn.execute(
            "INSERT INTO app.people (person_kind, display_name) VALUES ('internal', %s) RETURNING person_id",
            (name,),
        ).fetchone()["person_id"]
        conn.execute(
            "INSERT INTO biblio.authorships (pub_id, person_id, author_position, author_name, is_internal_at_ingest) "
            "VALUES (%s, %s, 1, %s, TRUE)",
            (pub_id, person_id, name),
        )
    try:
        counts = backfill_all.record_attribution_attempts(
            dsn=dsn,
            before={pub_id: (["crossref"], False)},
            after={pub_id: (["crossref"], False)},
        )
        assert counts["no_new_payload"] == 1
        with _connect() as conn:
            row = conn.execute(
                "SELECT attempt_count, last_outcome, details FROM activity.backfill_attempts "
                "WHERE backfill = 'attribution' AND pub_id = %s",
                (pub_id,),
            ).fetchone()
        assert (row["attempt_count"], row["last_outcome"]) == (1, "no_new_payload")
        assert row["details"] == {"missing_before": ["crossref"], "missing_after": ["crossref"],
                                  "became_attributed": False}
        assert _attempts([pub_id], "crossref") == {}, "one row per backfill"
        resting = backfill_all.select_unattributed_missing_payload_pub_ids(
            dsn=dsn, max_n=None, cooldown_days=30)
        assert pub_id not in resting
        awake = backfill_all.select_unattributed_missing_payload_pub_ids(
            dsn=dsn, max_n=None, cooldown_days=0)
        assert pub_id in awake
    finally:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM biblio.publications WHERE doi = %s", (doi,))
            cur.execute("DELETE FROM app.people WHERE display_name = %s", (name,))
