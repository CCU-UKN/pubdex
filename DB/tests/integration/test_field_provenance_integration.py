"""Disposable-DB proof of field provenance (schema change 0007).

Each writer of title, year and venue runs through its real SQL, and the
source of each field is read back by the rule the serving side applies: the
recorded source holds only while the recorded value equals the stored one.

- The upsert: a new record, an update that changes a field, an update that
  leaves the others, the same value from another source, empty incoming
  values and values kept from the stored row, per-field sources.
- The Crossref backfill's DOI merge, in both directions: the row's own year,
  passed back where Crossref states none, keeps the loser's entry when the
  row loses and the winner's when it wins.
- merge_publication_duplicates, in both directions.
- The rollback case: a write that records nothing, as PubDex 0.3.0 makes
  after an image rollback or a statement typed by hand, leaves the field it
  changes unknown and the others known.

test_backfill_rerun_integration.py and test_repair_title_matched_integration.py
cover the DataCite, Semantic Scholar and DBLP backfills, the Crossref
backfill's title fallback and the repair. Everything runs in a transaction
that is rolled back; DOIs use the 10.5555 test prefix.
"""
from __future__ import annotations

import os
from typing import Any, Dict, Optional
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from people_pubs.db.publications import upsert_publication
from people_pubs.sync import crossref_backfill as cb
from people_pubs.sync import merge_publication_duplicates as dedup
from people_pubs.sync.scaffold import BackfillStats

pytestmark = pytest.mark.integration

FIELDS = ("title", "year", "venue")
SERVED = ", ".join(
    f"CASE WHEN field_provenance->'{f}'->'value' = to_jsonb({f}) "
    f"THEN field_provenance->'{f}'->>'source' END AS {f}"
    for f in FIELDS
)


def _dsn() -> str:
    dsn = os.getenv("PEOPLE_PUBS_INTEGRATION_DSN") or os.getenv("PEOPLE_DB_TEST_DSN")
    if not dsn:
        pytest.skip("set PEOPLE_PUBS_INTEGRATION_DSN to run disposable-DB integration tests")
    return dsn


@pytest.fixture
def conn():
    """A connection in a transaction that is rolled back afterwards."""
    with psycopg.connect(_dsn(), row_factory=dict_row) as connection:
        try:
            yield connection
        finally:
            connection.rollback()


def served(conn: psycopg.Connection, pub_id: int) -> Dict[str, Optional[str]]:
    return conn.execute(f"SELECT {SERVED} FROM biblio.publications WHERE pub_id = %s", (pub_id,)).fetchone()


def stored(conn: psycopg.Connection, pub_id: int) -> Dict[str, Any]:
    return conn.execute(
        "SELECT title, year, venue, field_provenance FROM biblio.publications WHERE pub_id = %s", (pub_id,)
    ).fetchone()


def _doi(label: str) -> str:
    return f"10.5555/provenance-{label}-{uuid4().hex[:12]}"


def test_the_upsert_records_supplied_values_and_keeps_entries_it_does_not_write(conn) -> None:
    doi = _doi("upsert")
    pub_id = upsert_publication(conn, {"doi": doi, "title": "First title", "year": 2023,
                                       "venue": "Journal of Synthetic Metadata", "field_source": "crossref"})
    assert served(conn, pub_id) == {"title": "crossref", "year": "crossref", "venue": "crossref"}
    assert stored(conn, pub_id)["field_provenance"]["year"] == {"source": "crossref", "value": 2023}

    # An update that changes the title and leaves year and venue.
    assert upsert_publication(conn, {"doi": doi, "title": "Second title", "field_source": "datacite"}) == pub_id
    assert served(conn, pub_id) == {"title": "datacite", "year": "crossref", "venue": "crossref"}

    # Empty incoming values: the stored values and their entries stay.
    before = stored(conn, pub_id)
    upsert_publication(conn, {"doi": doi, "title": "   ", "venue": "", "year": None, "field_source": "dblp"})
    assert stored(conn, pub_id) == before

    # The same value from another source: the source of that write.
    upsert_publication(conn, {"doi": doi, "year": 2023, "field_source": "orcid"})
    assert served(conn, pub_id) == {"title": "datacite", "year": "orcid", "venue": "crossref"}

    # Per-field sources, as the ORCID works import and the manual DOI import pass them.
    upsert_publication(conn, {"doi": doi, "title": "Third title", "year": 2024, "journal_name": "Other Journal",
                              "field_sources": {"title": "orcid", "year": "crossref", "venue": "crossref"}})
    assert served(conn, pub_id) == {"title": "orcid", "year": "crossref", "venue": "crossref"}

    # A call that names no source records nothing: the changed field is unknown.
    upsert_publication(conn, {"doi": doi, "title": "Fourth title"})
    assert served(conn, pub_id) == {"title": None, "year": "crossref", "venue": "crossref"}


def test_a_new_record_without_a_source_has_no_field_provenance(conn) -> None:
    pub_id = upsert_publication(conn, {"doi": _doi("none"), "title": "T", "year": 2020})
    assert stored(conn, pub_id)["field_provenance"] is None
    assert served(conn, pub_id) == {"title": None, "year": None, "venue": None}


def test_a_write_without_provenance_leaves_the_changed_field_unknown_and_the_others_known(conn) -> None:
    """The rollback case: PubDex 0.3.0's writers do not touch the column."""
    pub_id = upsert_publication(conn, {"doi": _doi("rollback"), "title": "Recorded title", "year": 2022,
                                       "venue": "Recorded venue", "field_source": "crossref"})
    conn.execute("UPDATE biblio.publications SET title = 'Changed without provenance', year = 2022 "
                 "WHERE pub_id = %s", (pub_id,))
    assert served(conn, pub_id) == {"title": None, "year": "crossref", "venue": "crossref"}
    # Written back to the recorded value, the source holds again: that source did supply it.
    conn.execute("UPDATE biblio.publications SET title = 'Recorded title' WHERE pub_id = %s", (pub_id,))
    assert served(conn, pub_id)["title"] == "crossref"


class _Crossref:
    def __init__(self, msg: Dict[str, Any]) -> None:
        self.msg = msg

    def get_work(self, doi: str) -> Dict[str, Any]:
        return self.msg


def _pub_row(conn: psycopg.Connection, pub_id: int) -> cb.PubRow:
    row = conn.execute(
        "SELECT pub_id, doi, title, year, venue, source_of_truth, raw_json, is_preprint "
        "FROM biblio.publications WHERE pub_id = %s", (pub_id,)).fetchone()
    return cb.PubRow(**{**row, "is_preprint": bool(row["is_preprint"])})


@pytest.mark.parametrize("row_loses", [True, False], ids=["row-loses", "row-wins"])
def test_the_crossref_doi_merge_carries_the_losers_entry_for_its_passed_back_year(conn, row_loses) -> None:
    primary, alias = _doi("primary"), _doi("alias")
    # Crossref ranks above ORCID and below manual: the row loses to a
    # Crossref-backed record and wins over an OpenAlex-backed one.
    row_source = "orcid" if row_loses else "manual"
    row_id = upsert_publication(conn, {
        "doi": alias, "title": "Row title", "year": 2019, "venue": "Row venue",
        "source_of_truth": row_source, "field_source": row_source,
    })
    other_id = upsert_publication(conn, {
        "doi": primary, "title": "Other title", "year": 2021, "venue": "Other venue",
        "source_of_truth": "crossref" if row_loses else "openalex",
        "field_source": "crossref" if row_loses else "openalex",
    })
    msg = {"DOI": primary, "title": ["Crossref title"], "container-title": ["Crossref venue"]}  # no date
    outcome = cb.backfill_one(
        conn, _Crossref(msg), _pub_row(conn, row_id), source_token="crossref", merge_mode="doi",
        dry_run=False, refresh_authorships=False, include_department=False, stats=BackfillStats())
    assert outcome == "merged"
    winner, loser = (other_id, row_id) if row_loses else (row_id, other_id)
    assert conn.execute("SELECT count(*) AS n FROM biblio.publications WHERE pub_id = %s", (loser,)).fetchone()["n"] == 0
    result = stored(conn, winner)
    assert (result["title"], result["year"], result["venue"]) == ("Crossref title", 2019, "Crossref venue")
    # The year is the row's own: the loser's entry when the row lost, the
    # winner's own entry when it won. Title and venue are Crossref's.
    assert served(conn, winner) == {
        "title": "crossref", "year": "orcid" if row_loses else "manual", "venue": "crossref"}


def _dedup_pair(conn: psycopg.Connection, keep: Dict[str, Any], drop: Dict[str, Any]) -> tuple:
    keep_id = upsert_publication(conn, {"doi": _doi("keep"), "title": "Kept title", **keep})
    drop_id = upsert_publication(conn, {"doi": _doi("drop"), "title": "Dropped title", **drop})
    dedup.merge_publications(conn, keep_pub_id=keep_id, drop_pub_id=drop_id, dry_run=False)
    assert conn.execute("SELECT count(*) AS n FROM biblio.publications WHERE pub_id = %s",
                        (drop_id,)).fetchone()["n"] == 0
    return keep_id, drop_id


def test_the_duplicate_merge_keeps_the_kept_records_values_and_entries(conn) -> None:
    keep_id, _ = _dedup_pair(
        conn,
        {"year": 2020, "venue": "Kept venue", "field_source": "crossref"},
        {"year": 2019, "venue": "Dropped venue", "field_source": "dblp"},
    )
    assert (stored(conn, keep_id)["year"], stored(conn, keep_id)["venue"]) == (2020, "Kept venue")
    assert served(conn, keep_id) == {"title": "crossref", "year": "crossref", "venue": "crossref"}


def test_the_duplicate_merge_gives_values_taken_from_the_dropped_record_its_entries(conn) -> None:
    keep_id, _ = _dedup_pair(
        conn,
        {"field_source": "crossref"},
        {"year": 2019, "venue": "Dropped venue", "field_source": "dblp"},
    )
    assert (stored(conn, keep_id)["year"], stored(conn, keep_id)["venue"]) == (2019, "Dropped venue")
    assert served(conn, keep_id) == {"title": "crossref", "year": "dblp", "venue": "dblp"}


def test_the_duplicate_merge_takes_no_entry_that_no_longer_holds(conn) -> None:
    keep_id = upsert_publication(conn, {"doi": _doi("keep"), "title": "Kept title", "field_source": "crossref"})
    drop_id = upsert_publication(conn, {"doi": _doi("drop"), "title": "Dropped title", "year": 2019,
                                        "venue": "Dropped venue", "field_source": "dblp"})
    # The dropped record's venue was changed without provenance.
    conn.execute("UPDATE biblio.publications SET venue = 'Changed venue' WHERE pub_id = %s", (drop_id,))
    conn.execute("UPDATE biblio.publications SET field_provenance = field_provenance || %s WHERE pub_id = %s",
                 (Jsonb({"venue": {"source": "crossref", "value": "Changed venue earlier"}}), keep_id))
    dedup.merge_publications(conn, keep_pub_id=keep_id, drop_pub_id=drop_id, dry_run=False)
    assert served(conn, keep_id) == {"title": "crossref", "year": "dblp", "venue": None}
    assert "venue" not in stored(conn, keep_id)["field_provenance"]
